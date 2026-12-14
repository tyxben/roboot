"""Relay client -- connects Roboot to the central relay for remote access.

End-to-end encryption
---------------------
Every daemon<->client pair performs an ECDH P-256 handshake over the relay
immediately after the client identifies itself. From that moment on, all
application messages travel as `encrypted` envelopes — the relay sees only
random-looking ciphertext plus a per-message IV.

Protocol summary:
  1. Client opens WebSocket to relay and sends
       {"type": "e2ee_handshake", "client_id": "<uuid>", "pubkey": "<b64>"}
  2. Daemon generates its own ephemeral P-256 keypair for that client_id,
     derives a shared secret via HKDF-SHA256, and replies with
       {"type": "e2ee_handshake", "client_id": "<uuid>", "pubkey": "<b64>"}
  3. Both sides now share a 256-bit AES-GCM key. Further traffic is
       {"type": "encrypted", "client_id": "<uuid>", "iv": "<b64>", "ct": "<b64>"}
     The plaintext is the original JSON message object, serialized with UTF-8.

Handshake messages stay unencrypted so the relay can still route them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import time
import uuid

import hashlib

import websockets
import chat_store
import identity
import memory
import soul_review
import tool_guard
from chat_handler import handle_chat
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# Relay protocol:
# 1. Daemon connects to wss://relay.coordbound.com/ws/daemon/{session_id}
# 2. Sends {"type": "daemon_hello", "version": "1.0"}
# 3. Receives messages from clients, forwards to local Arcana session
# 4. Sends Arcana responses back through relay to clients

OFFICIAL_RELAY = "wss://relay.coordbound.com"

# Heartbeat: ping interval and pong timeout (seconds).
# Detects zombie connections (NAT timeout, laptop sleep) within ~60s.
HEARTBEAT_INTERVAL = 30
HEARTBEAT_TIMEOUT = 60

# Flip with DEBUG_E2EE=1 to log handshake + per-message ciphertext metadata.
# Never logs plaintext or key material even when enabled.
_DEBUG_E2EE = os.environ.get("DEBUG_E2EE") == "1"


def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(data: str) -> bytes:
    return base64.b64decode(data.encode("ascii"))


def _derive_session_key(private_key: ec.EllipticCurvePrivateKey, peer_pubkey_bytes: bytes) -> bytes:
    """Do ECDH + HKDF-SHA256 to produce a 32-byte AES-GCM key."""
    peer_public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_pubkey_bytes)
    shared = private_key.exchange(ec.ECDH(), peer_public)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"roboot-relay-e2ee-v1",
    ).derive(shared)


def _pubkey_bytes(private_key: ec.EllipticCurvePrivateKey) -> bytes:
    """Export the public key as a raw uncompressed SEC1 point (65 bytes)."""
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )


class RelayClient:
    """Maintains a WebSocket connection to a relay server, forwarding
    messages between remote mobile clients and the local Arcana runtime."""

    def __init__(self, relay_url: str, runtime, build_personality, get_name, token_ttl: int = 1800):
        self.relay_url = relay_url.rstrip("/")
        self.runtime = runtime
        self.build_personality = build_personality
        self.get_name = get_name
        self.session_id = str(uuid.uuid4())
        # 32-byte (256-bit) cryptographically random token, hex-encoded = 64 chars
        self.token = secrets.token_hex(32)
        self.token_created_at: float = time.time()
        self.token_ttl: int = token_ttl  # seconds, default 30 minutes
        # Long-term ed25519 identity: signs handshake replies so browsers can
        # detect a compromised relay from swapping daemon pubkeys. Fingerprint
        # ships in the pairing URL fragment (browser-only, never sent to relay).
        self._id_key, self._id_pub_bytes, self.fingerprint = identity.load_or_create()
        self.ws = None
        self._loop = None  # Set when start() runs; used for cross-thread close
        self.running = False
        # Map of client_id -> Arcana ChatSession
        self.chat_sessions: dict = {}
        # Per-client lock so overlapping chat turns from the same client
        # serialize cleanly instead of racing on the same ChatSession.
        self._client_locks: dict[str, asyncio.Lock] = {}
        # Map of client_id -> chat_store session_id (transcript persistence).
        # Survives daemon restarts indirectly via the on-disk .chat_history.db;
        # the in-memory mapping resets every (re)connect because the Arcana
        # session resets too, so a fresh transcript row is the right default.
        self._history_ids: dict[str, str] = {}
        # Heartbeat tracking (per-connection; reset on each _connect())
        self._last_pong_at: float = 0.0
        self._heartbeat_task: asyncio.Task | None = None
        # Map of client_id -> AESGCM cipher (one per daemon<->client pair)
        self._ciphers: dict[str, AESGCM] = {}
        # Clients that have asked for the session list at least once during
        # this WS connection. Only these get the `sessions` piggyback on `done`.
        self._sessions_subscribed: set[str] = set()
        # Strong refs to in-flight handler tasks. asyncio.create_task only
        # returns a weak ref via the event loop, so a task with no other
        # owner can be GC'd mid-await — silently cancelled. Hold refs here
        # and discard on completion.
        self._handler_tasks: set[asyncio.Task] = set()
        # soul.md review gate: fan review frames out to every paired client.
        # register_broadcaster dedupes, so reconnects can't double-register.
        soul_review.register_broadcaster(self._broadcast_soul_review)
        tool_guard.register_broadcaster(self._broadcast_tool_approval)

    @property
    def pairing_url(self) -> str:
        """URL a mobile client should open to pair with this daemon.

        Contains session_id, token, and an identity fingerprint. The fragment
        (`#fp=…`) is intentional: URL fragments are never sent to servers by
        any browser, so this side-channel lets the browser verify the daemon's
        long-term identity without trusting the relay to deliver it honestly.
        """
        base = self.relay_url.replace("wss://", "https://").replace(
            "ws://", "http://"
        )
        return f"{base}/pair/{self.session_id}?token={self.token}#fp={self.fingerprint}"

    @property
    def token_expired(self) -> bool:
        """Check if the current token has exceeded its TTL."""
        return time.time() > self.token_created_at + self.token_ttl

    def _schedule_coro(self, coro) -> None:
        """Schedule a coroutine on the relay's loop safely whether called from
        the same event loop (single-loop Gateway mode) or another thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            coro.close()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            task = asyncio.create_task(coro)
            self._handler_tasks.add(task)
            task.add_done_callback(self._handler_tasks.discard)
        else:
            asyncio.run_coroutine_threadsafe(coro, loop)

    def rotate_token(self):
        """Generate new session_id and token, forcing a reconnect.

        Safe to call from either the shared event loop or another thread. The
        existing auto-reconnect loop in start() picks up the new credentials
        after the old WebSocket closes.
        """
        self.session_id = str(uuid.uuid4())
        self.token = secrets.token_hex(32)
        self.token_created_at = time.time()
        # Clear chat sessions + crypto state: every client must re-handshake.
        self.chat_sessions.clear()
        self._client_locks.clear()
        self._ciphers.clear()
        self._sessions_subscribed.clear()
        self._history_ids.clear()
        # Close existing WebSocket so the reconnect loop picks up new creds.
        ws = self.ws
        if ws is not None:
            self.ws = None
            self._schedule_coro(ws.close())
        print("[relay] Token rotated — new pairing URL generated")

    def revoke_all(self):
        """Instantly disconnect all remote clients and invalidate current pairing.

        Sends `revoke_all` and closes the old socket sequentially in a single
        coroutine so `ws.close()` never races ahead of flushing the revoke frame.
        """
        old_ws = self.ws
        self.ws = None
        # Rotate credentials immediately so pairing_url reflects the fresh link.
        self.session_id = str(uuid.uuid4())
        self.token = secrets.token_hex(32)
        self.token_created_at = time.time()
        self.chat_sessions.clear()
        self._client_locks.clear()
        self._ciphers.clear()
        self._sessions_subscribed.clear()
        self._history_ids.clear()

        if old_ws is not None:
            async def _revoke_and_close():
                try:
                    await old_ws.send(json.dumps({"type": "revoke_all"}))
                except Exception as e:
                    print(f"[relay] Failed to send revoke_all: {e}")
                finally:
                    try:
                        await old_ws.close()
                    except Exception:
                        pass

            self._schedule_coro(_revoke_and_close())
        print("[relay] All remote access revoked")

    async def start(self):
        """Start relay connection with auto-reconnect and exponential backoff."""
        self._loop = asyncio.get_running_loop()
        self.running = True
        backoff = 1
        while self.running:
            try:
                await self._connect()
                backoff = 1  # Reset on successful connection
            except asyncio.CancelledError:
                self.running = False
                raise
            except Exception as e:
                print(f"[relay] Connection error: {e}")
                if self.running:
                    print(f"[relay] Reconnecting in {backoff}s...")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)

    async def _connect(self):
        """Establish WebSocket connection to relay and handle messages."""
        # Token rotation is explicit-only (refresh/revoke API, or daemon
        # restart). Previously we auto-rotated on every reconnect after TTL,
        # but that invalidated the phone's pairing URL every time the
        # daemon's WS dropped — even though the drop was unrelated to any
        # compromise. Short-term protection against leaked QRs still holds:
        # daemon restart invalidates, and the revoke button in the local
        # console kicks everyone and rotates on demand.
        url = f"{self.relay_url}/ws/daemon/{self.session_id}?token={self.token}"
        # ping_interval=None disables the library's protocol-level ping; we
        # run our own app-level {"type":"ping"} heartbeat (see _heartbeat_loop)
        # which the relay DO handles without waking from hibernation.
        async with websockets.connect(url, ping_interval=None) as ws:
            self.ws = ws
            self._last_pong_at = time.time()
            # Fresh connection -> drop any leftover per-client crypto state.
            self._ciphers.clear()
            self.chat_sessions.clear()
            self._client_locks.clear()
            self._sessions_subscribed.clear()
            self._history_ids.clear()
            # Register with relay (plaintext -- daemon_hello isn't whitelisted
            # by the relay DO, so it's dropped; kept for backwards log clarity).
            await ws.send(
                json.dumps(
                    {
                        "type": "daemon_hello",
                        "version": "1.0",
                        "name": self.get_name(),
                    }
                )
            )
            print("[relay] Connected to relay")

            # Start heartbeat task -- pings the relay every 30s; if no pong
            # within HEARTBEAT_TIMEOUT seconds, close the socket so the outer
            # reconnect loop reconnects.
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
            try:
                # Process incoming messages. Spawn each handler as its own
                # task so slow work (LLM streaming, iTerm2 reads) doesn't
                # block the reader — otherwise the pong frames pile up in
                # the ws buffer and our heartbeat falsely times out.
                async for raw_message in ws:
                    task = asyncio.create_task(self._handle_raw(raw_message))
                    self._handler_tasks.add(task)
                    task.add_done_callback(self._handler_tasks.discard)
            finally:
                if self._heartbeat_task is not None:
                    self._heartbeat_task.cancel()
                    self._heartbeat_task = None
                for t in list(self._handler_tasks):
                    if not t.done():
                        t.cancel()
                self._handler_tasks.clear()
                if self.ws is ws:
                    self.ws = None

    async def _heartbeat_loop(self, ws):
        """Send periodic pings; close socket if pong not received in time."""
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                # Bail out if the socket was swapped (rotate_token / revoke)
                if ws is not self.ws:
                    return
                # Detect zombie: no pong received for > HEARTBEAT_TIMEOUT s
                if time.time() - self._last_pong_at > HEARTBEAT_TIMEOUT:
                    print("[relay] Heartbeat timeout — closing connection")
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    return
                try:
                    await ws.send(
                        json.dumps({"type": "ping", "ts": int(time.time() * 1000)})
                    )
                except Exception:
                    return
        except asyncio.CancelledError:
            return

    # -------------------------------------------------------------------------
    # Message dispatch (E2EE-aware)
    # -------------------------------------------------------------------------

    async def _handle_raw(self, raw: str):
        """Top-level dispatch: handshake + encrypted envelopes are unwrapped
        here, then the decrypted payload is dispatched to _handle_message.
        """
        try:
            msg = json.loads(raw)
            msg_type = msg.get("type")

            # Heartbeat pong from relay -- not client-scoped, plaintext.
            if msg_type == "pong":
                self._last_pong_at = time.time()
                return

            client_id = msg.get("client_id")

            if msg_type == "e2ee_handshake":
                await self._on_handshake(client_id, msg)
                return

            if msg_type == "encrypted":
                if not client_id or client_id not in self._ciphers:
                    # No key established — either the client skipped the
                    # handshake (protocol violation) or the daemon restarted
                    # and lost state. Ask the client to re-handshake.
                    await self._send_plain(
                        {
                            "type": "error",
                            "client_id": client_id,
                            "content": "handshake_required",
                        }
                    )
                    return
                try:
                    plaintext = self._decrypt(client_id, msg)
                except Exception as e:
                    if _DEBUG_E2EE:
                        print(f"[relay][e2ee] decrypt failed for {client_id}: {e}")
                    await self._send_plain(
                        {
                            "type": "error",
                            "client_id": client_id,
                            "content": "decrypt_failed",
                        }
                    )
                    return
                inner = json.loads(plaintext)
                await self._handle_message(client_id, inner)
                return

            # Unknown / unencrypted app message -> ignored. The relay DO
            # already filters out anything that isn't handshake/encrypted/
            # ping/pong/error so we only reach here for protocol oddities.
            if _DEBUG_E2EE:
                print(f"[relay][e2ee] dropping unencrypted msg type={msg_type}")

        except Exception as e:
            print(f"[relay] Error handling message: {e}")

    async def _on_handshake(self, client_id: str | None, msg: dict):
        """Complete the ECDH handshake for a new client.

        Generates a fresh ephemeral keypair per client so compromise of one
        session cannot decrypt another. Also:
        - Rejects if the client's self-declared client_id doesn't match
          SHA256(client_pub)[:16].hex(). Binds the id to the ephemeral key
          so a token-holder can't impersonate another client's routing slot.
        - Signs the reply with the daemon's long-term ed25519 key over
          (daemon_pub ‖ client_pub ‖ client_id). Browser verifies against
          the fingerprint embedded in the pairing URL fragment, catching
          MITM at the relay even if the relay code is compromised.
        """
        if not client_id:
            if _DEBUG_E2EE:
                print("[relay][e2ee] handshake missing client_id")
            return
        client_pub_b64 = msg.get("pubkey")
        if not client_pub_b64:
            return

        try:
            client_pub_bytes = _b64d(client_pub_b64)
            # Bind client_id ↔ pubkey. Attacker can still pair with their
            # own key, but can't steal a specific client_id slot.
            expected_id = hashlib.sha256(client_pub_bytes).digest()[:16].hex()
            if client_id != expected_id:
                if _DEBUG_E2EE:
                    print(
                        f"[relay][e2ee] client_id mismatch: got {client_id}, "
                        f"expected {expected_id}"
                    )
                await self._send_plain(
                    {
                        "type": "error",
                        "client_id": client_id,
                        "content": "client_id_mismatch",
                    }
                )
                return

            private_key = ec.generate_private_key(ec.SECP256R1())
            key_bytes = _derive_session_key(private_key, client_pub_bytes)
            self._ciphers[client_id] = AESGCM(key_bytes)
            # Fresh crypto state means any previous chat session for this
            # client_id should also be reset.
            self.chat_sessions.pop(client_id, None)

            daemon_pub_bytes = _pubkey_bytes(private_key)
            daemon_pub_b64 = _b64e(daemon_pub_bytes)
            # Signature domain: concatenation with no separators is fine
            # because all three components are fixed length (65 + 65 + 32).
            sig_payload = daemon_pub_bytes + client_pub_bytes + client_id.encode("ascii")
            sig_b64 = _b64e(self._id_key.sign(sig_payload))

            await self._send_plain(
                {
                    "type": "e2ee_handshake",
                    "client_id": client_id,
                    "pubkey": daemon_pub_b64,
                    "id_pubkey": _b64e(self._id_pub_bytes),
                    "sig": sig_b64,
                }
            )
            if _DEBUG_E2EE:
                print(f"[relay][e2ee] handshake complete for {client_id}")
        except Exception as e:
            print(f"[relay] handshake failed for {client_id}: {e}")
            await self._send_plain(
                {
                    "type": "error",
                    "client_id": client_id,
                    "content": "handshake_failed",
                }
            )

    def _encrypt(self, client_id: str, payload: dict) -> dict:
        """Wrap a plaintext message in an `encrypted` envelope."""
        cipher = self._ciphers[client_id]
        iv = os.urandom(12)
        plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ct = cipher.encrypt(iv, plaintext, None)
        return {
            "type": "encrypted",
            "client_id": client_id,
            "iv": _b64e(iv),
            "ct": _b64e(ct),
        }

    def _decrypt(self, client_id: str, envelope: dict) -> str:
        """Return the JSON-string plaintext inside an encrypted envelope."""
        cipher = self._ciphers[client_id]
        iv = _b64d(envelope["iv"])
        ct = _b64d(envelope["ct"])
        plaintext = cipher.decrypt(iv, ct, None)
        return plaintext.decode("utf-8")

    async def _handle_message(self, client_id: str, msg: dict):
        """Handle a *decrypted* message from a mobile client."""
        try:
            msg_type = msg.get("type")

            if msg_type == "client_hello":
                await self._on_client_hello(client_id, msg)
            elif msg_type == "chat":
                await self._on_chat(client_id, msg)
            elif msg_type == "get_sessions":
                await self._on_get_sessions(client_id)
            elif msg_type == "read_session":
                await self._on_read_session(client_id, msg)
            elif msg_type == "send_session":
                await self._on_send_session(client_id, msg)
            elif msg_type == "tts_request":
                await self._on_tts_request(client_id, msg)
            elif msg_type == "soul_review_decision":
                # Stale req_ids (post-timeout clicks) return False; ignore.
                soul_review.resolve_decision(
                    msg.get("req_id", ""), bool(msg.get("approved"))
                )
            elif msg_type == "tool_approval_decision":
                tool_guard.resolve_decision(
                    msg.get("req_id", ""), bool(msg.get("approved"))
                )
            elif msg_type == "client_disconnect":
                self.chat_sessions.pop(client_id, None)
                self._client_locks.pop(client_id, None)
                self._ciphers.pop(client_id, None)
                self._sessions_subscribed.discard(client_id)
                self._history_ids.pop(client_id, None)

        except Exception as e:
            print(f"[relay] Error handling message: {e}")

    async def _on_client_hello(self, client_id: str, msg: dict | None = None):
        """A new client connected -- create a chat session and send welcome.

        If the client passes `resume_session_id` in its hello payload (kept
        in browser localStorage across refreshes), seed the new Arcana
        session with the last few turns from that prior chat_store session
        so the agent doesn't feel amnesic after a browser refresh / Wi-Fi
        drop / relay reconnect.
        """
        personality = self.build_personality()
        session = self.runtime.create_chat_session(system_prompt=personality)
        self.chat_sessions[client_id] = session

        resume_id = (msg or {}).get("resume_session_id")
        if resume_id:
            try:
                await memory.replay_history(session, resume_id)
            except Exception as e:
                print(f"[relay] replay_history failed: {e}")

        history_id = await chat_store.create_session(
            source="remote", label=client_id
        )
        self._history_ids[client_id] = history_id

        name = self.get_name()
        await self._send_to_client(
            client_id,
            {
                "type": "response",
                "content": f"Hey, I'm {name}. Remote relay connection established!",
                "history_session_id": history_id,
            },
        )

    async def _on_chat(self, client_id: str, msg: dict):
        """Process a chat message from a remote client, stream the response back."""
        user_text = msg.get("content", "").strip()
        if not user_text:
            return

        lock = self._client_locks.setdefault(client_id, asyncio.Lock())
        async with lock:
            session = self.chat_sessions.get(client_id)
            if not session:
                personality = self.build_personality()
                session = self.runtime.create_chat_session(system_prompt=personality)
                self.chat_sessions[client_id] = session
            # Lazy-init history id: chat can arrive before client_hello if the
            # client rushes straight to sending, and rotate_token clears the map.
            history_id = self._history_ids.get(client_id)
            if not history_id:
                history_id = await chat_store.create_session(source="remote", label=client_id)
                self._history_ids[client_id] = history_id

            async def send(frame: dict):
                await self._send_to_client(client_id, frame)

            # Tag this turn's origin so any tool approval audit record reflects
            # that the tool call came in over the relay (vs `local` LAN console).
            origin_token = tool_guard.current_origin.set("relay")
            try:
                await handle_chat(
                    session,
                    user_text,
                    send,
                    include_sessions_on_done=client_id in self._sessions_subscribed,
                    history_session_id=history_id,
                )
            finally:
                tool_guard.current_origin.reset(origin_token)
            # Layer B: every K turns, fire a background distillation pass.
            memory.record_turn_and_maybe_distill(history_id, runtime=self.runtime)

    async def _on_get_sessions(self, client_id: str):
        """Return the list of iTerm2 Claude Code sessions."""
        self._sessions_subscribed.add(client_id)
        try:
            from iterm_bridge import bridge

            sessions = await bridge.list_sessions()
            await self._send_to_client(
                client_id,
                {
                    "type": "sessions_list",
                    "sessions": [
                        {
                            "id": s.session_id,
                            "project": s.project,
                            "name": s.name,
                        }
                        for s in sessions
                    ],
                },
            )
        except Exception as e:
            await self._send_to_client(
                client_id, {"type": "sessions_list", "sessions": [], "error": str(e)}
            )

    async def _on_read_session(self, client_id: str, msg: dict):
        """Read content from a specific iTerm2 session.

        Supports incremental fetch: if `after_line` is present the daemon
        only returns lines newer than that cursor. The response carries
        `last_line` (cursor for next poll) and `dropped_prefix` (iTerm2
        scrollback rolled over — client must do a full refresh).
        """
        session_id = msg.get("session_id", "")
        after_line = msg.get("after_line")
        try:
            from iterm_bridge import bridge

            result = await bridge.read_session_incremental(
                session_id=session_id,
                after_line=after_line,
                num_lines_initial=1000,
                color=False,
            )
            if isinstance(result, dict) and result.get("error"):
                await self._send_to_client(
                    client_id,
                    {
                        "type": "session_content",
                        "session_id": session_id,
                        "content": f"Error: {result['error']}",
                        "last_line": -1,
                        "dropped_prefix": False,
                    },
                )
                return
            await self._send_to_client(
                client_id,
                {
                    "type": "session_content",
                    "session_id": session_id,
                    "content": result.get("content", ""),
                    "last_line": result.get("last_line", -1),
                    "dropped_prefix": bool(result.get("dropped_prefix", False)),
                },
            )
        except Exception as e:
            await self._send_to_client(
                client_id,
                {
                    "type": "session_content",
                    "session_id": session_id,
                    "content": f"Error: {e}",
                    "last_line": -1,
                    "dropped_prefix": False,
                },
            )

    async def _on_send_session(self, client_id: str, msg: dict):
        """Send text to a specific iTerm2 session."""
        session_id = msg.get("session_id", "")
        text = msg.get("text", "")
        try:
            from iterm_bridge import bridge

            await bridge.send_text(session_id, text)
            await self._send_to_client(
                client_id, {"type": "session_sent", "session_id": session_id, "ok": True}
            )
        except Exception as e:
            await self._send_to_client(
                client_id, {"type": "session_sent", "session_id": session_id, "ok": False, "error": str(e)}
            )

    async def _on_tts_request(self, client_id: str, msg: dict):
        """Synthesize spoken text via Edge TTS and return base64 MP3.

        Mobile pair-page uses this when JARVIS mode is on so the voice
        matches the local console (server-side Edge TTS, same
        zh-CN-YunxiNeural default) instead of browser `speechSynthesis`
        whose quality varies wildly across devices. The browser falls
        back to speechSynthesis on timeout or explicit error so the user
        still hears SOMETHING even if Edge TTS is unreachable.
        """
        req_id = msg.get("req_id")
        raw_text = msg.get("text", "")
        try:
            from tts_synth import synthesize_spoken

            audio = await synthesize_spoken(raw_text)
            if not audio:
                await self._send_to_client(
                    client_id,
                    {"type": "tts_audio", "req_id": req_id, "error": "no_spoken_text"},
                )
                return
            await self._send_to_client(
                client_id,
                {
                    "type": "tts_audio",
                    "req_id": req_id,
                    "mp3_b64": base64.b64encode(audio).decode("ascii"),
                },
            )
        except Exception as e:
            await self._send_to_client(
                client_id,
                {"type": "tts_audio", "req_id": req_id, "error": str(e)[:200]},
            )

    # -------------------------------------------------------------------------
    # Send helpers
    # -------------------------------------------------------------------------

    async def _send_to_client(self, client_id: str, data: dict):
        """Send an *encrypted* application message to a specific client."""
        if not self.ws:
            return
        cipher = self._ciphers.get(client_id)
        if cipher is None:
            # No session key yet — drop. Happens if a tool completes after
            # the client has disconnected.
            if _DEBUG_E2EE:
                print(f"[relay][e2ee] no key for {client_id}, dropping {data.get('type')}")
            return
        envelope = self._encrypt(client_id, data)
        await self.ws.send(json.dumps(envelope))

    async def _send_plain(self, data: dict):
        """Send a control/handshake message that MUST bypass encryption."""
        if self.ws:
            await self.ws.send(json.dumps(data))

    async def _broadcast_soul_review(self, frame: dict) -> None:
        """Fan a `soul_review` frame to every paired client. `_send_to_client`
        already encrypts; clients without a cipher (handshake not finished)
        are silently skipped there."""
        for cid in list(self._ciphers.keys()):
            try:
                await self._send_to_client(cid, frame)
            except Exception:
                pass

    async def _broadcast_tool_approval(self, frame: dict) -> None:
        """Fan a `tool_approval` frame to every paired client. Same shape as
        `_broadcast_soul_review` — pre-handshake clients are skipped silently
        inside `_send_to_client`."""
        for cid in list(self._ciphers.keys()):
            try:
                await self._send_to_client(cid, frame)
            except Exception:
                pass

    async def _broadcast_sessions_changed(self, frame: dict) -> None:
        """Fan a `sessions_changed` frame to every paired client that has
        opted in via `get_sessions`. Skipping clients that never asked for
        sessions data avoids waking idle phones in the background."""
        for cid in list(self._sessions_subscribed):
            try:
                await self._send_to_client(cid, frame)
            except Exception:
                pass

    def stop(self):
        """Stop the relay connection gracefully."""
        self.running = False
        soul_review.unregister_broadcaster(self._broadcast_soul_review)
        tool_guard.unregister_broadcaster(self._broadcast_tool_approval)
        ws = self.ws
        if ws is not None:
            self.ws = None
            self._schedule_coro(ws.close())
