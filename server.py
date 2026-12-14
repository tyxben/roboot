"""Roboot Web Server — FastAPI + WebSocket chat interface."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import os
from pathlib import Path

import yaml
from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from auth import (
    attach_token_to_url,
    load_or_generate_token,
    require_lan_token,
    require_lan_token_ws,
)
from network_utils import get_primary_ip, get_local_ip_addresses, generate_qr_code, generate_qr_ascii
from tts_synth import synthesize_spoken

import arcana

from tools.shell import shell
from tools.claude_code import (
    list_sessions,
    read_session,
    send_to_session,
    create_claude_session,
)
from tools.vision import look, screenshot, enroll_face, list_faces, forget_face
from tools.soul import (
    update_self,
    remember_user,
    add_note,
    build_personality,
    get_name,
    summarize_sessions,
)
from tools import scheduler as _scheduler
from tools.scheduler import schedule_reminder, list_reminders, cancel_reminder
from tools.files import read_file, write_file, edit_file
from tools.web import web_fetch, web_search
from tools.chat_search import search_chat
from tools.todos import add_todo, list_todos, complete_todo, cancel_todo

ALL_TOOLS = [
    shell,
    list_sessions,
    read_session,
    send_to_session,
    create_claude_session,
    look,
    screenshot,
    enroll_face,
    list_faces,
    forget_face,
    update_self,
    remember_user,
    add_note,
    schedule_reminder,
    list_reminders,
    cancel_reminder,
    read_file,
    write_file,
    edit_file,
    web_fetch,
    web_search,
    search_chat,
    add_todo,
    list_todos,
    complete_todo,
    cancel_todo,
]

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
CAPTURES_DIR = STATIC_DIR / "captures"

# --- Config & Runtime (created once) ---

_runtime: arcana.Runtime | None = None
_runtime_budget_day: str | None = None
_relay_client = None  # Set when relay is enabled
_relay_task: asyncio.Task | None = None
_mcp_client = None  # arcana MCPClient, published BEFORE connecting (keep alive)
_mcp_bootstrap_task: asyncio.Task | None = None  # retained so loop can't GC it
_briefing_task: asyncio.Task | None = None  # proactive daily-briefing loop
_self_upgrade_task: asyncio.Task | None = None  # retained + cancelled on shutdown


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    await _start_session_watcher()
    await _start_self_upgrade_loop()
    await _start_relay_if_enabled()
    try:
        yield
    finally:
        await shutdown()


app = FastAPI(title="Roboot", lifespan=_lifespan)


@app.get("/static/captures/{filename:path}", dependencies=[Depends(require_lan_token)])
async def serve_capture(filename: str):
    """Serve webcam/screenshot captures behind LAN token auth (must be
    registered BEFORE the public `/static` mount so unauthenticated LAN peers
    cannot fetch private captures)."""
    root = CAPTURES_DIR.resolve()
    target = (CAPTURES_DIR / filename).resolve()
    if not str(target).startswith(str(root) + os.sep) or not target.is_file():
        raise HTTPException(status_code=404, detail="Capture not found")
    return FileResponse(target)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _load_config() -> dict:
    config_path = Path(__file__).parent / "config.yaml"
    if config_path.exists():
        return yaml.safe_load(config_path.read_text()) or {}
    return {
        "providers": {
            "deepseek": os.environ.get("DEEPSEEK_API_KEY", ""),
        },
        "default_provider": "deepseek",
        "personality": "你是 Roboot，一个简洁友好的 AI 助手。",
    }


class DailyBudgetExceededError(RuntimeError):
    """Raised when the daemon's cumulative daily_budget_usd has been exhausted."""


def _reset_daily_budget_if_needed(rt: arcana.Runtime) -> None:
    """Reset Arcana's cumulative spend counters when the local calendar date
    rolls over, so `daily_budget_usd` is a genuine daily cap rather than a
    daemon-lifetime cap.

    Arcana 1.4.2 stores cumulative spend on `rt._total_cost_usd` and
    `rt._total_tokens_used` (exposed via read-only `rt.budget_used_usd` /
    `rt.budget_remaining_usd`). Switch to `rt.reset_budget()` once Arcana
    v1.5.0 exposes the public method.
    """
    global _runtime_budget_day
    today = datetime.date.today().isoformat()
    if _runtime_budget_day is None:
        _runtime_budget_day = today
        return
    if _runtime_budget_day == today:
        return
    _runtime_budget_day = today
    reset_fn = getattr(rt, "reset_budget", None)
    if callable(reset_fn):
        reset_fn()
    else:
        if hasattr(rt, "_total_cost_usd"):
            rt._total_cost_usd = 0.0
        if hasattr(rt, "_total_tokens_used"):
            rt._total_tokens_used = 0
    logger.info("daily budget rollover for %s", today)


def _create_budgeted_chat_session(rt: arcana.Runtime, *, system_prompt: str):
    """Create a ChatSession bounded by the remaining daily budget across
    sessions. Raises DailyBudgetExceededError if today's budget is exhausted."""
    _reset_daily_budget_if_needed(rt)
    rem = getattr(rt, "budget_remaining_usd", None)
    if rem is not None:
        if rem <= 0:
            raise DailyBudgetExceededError(
                "今日预算已用完，请明日再试或调高 config.yaml 中的 daily_budget_usd。"
            )
        return rt.create_chat_session(
            system_prompt=system_prompt,
            budget=arcana.Budget(max_cost_usd=rem),
        )
    return rt.create_chat_session(system_prompt=system_prompt)


def _get_runtime() -> arcana.Runtime:
    global _runtime, _runtime_budget_day
    if _runtime is None:
        config = _load_config()
        providers = {
            k: v
            for k, v in (config.get("providers") or {}).items()
            if isinstance(v, str) and v and not v.startswith("sk-...")
        }
        _runtime = arcana.Runtime(
            providers=providers,
            tools=ALL_TOOLS,
            budget=arcana.Budget(max_cost_usd=config.get("daily_budget_usd", 5.0)),
            config=arcana.RuntimeConfig(
                default_provider=config.get("default_provider", "deepseek"),
                default_model=config.get("default_model"),
            ),
            confirmation_handler=tool_guard.confirmation_callback,
        )
        _runtime_budget_day = datetime.date.today().isoformat()
        # Snapshot native tool names so tool_guard's side-effect-first
        # gating treats only UNKNOWN/external (e.g. MCP) writes as
        # gate-by-default — native low-risk writes (reminders/todos/notes/
        # voice) stay AUTO. Must run BEFORE any connect_mcp() so MCP tools
        # are not captured as native.
        if _runtime._tool_gateway is not None:
            try:
                tool_guard.set_native_tools(
                    set(_runtime._tool_gateway.registry.list_tools())
                )
            except Exception:
                logger.warning(
                    "tool_guard: native-tool snapshot failed", exc_info=True
                )
    else:
        _reset_daily_budget_if_needed(_runtime)
    return _runtime


# --- Routes ---


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "console.html")


@app.get("/chat-only")
async def chat_only():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/dashboard")
async def dashboard():
    return FileResponse(STATIC_DIR / "dashboard.html")


@app.get("/session")
async def session_page():
    return FileResponse(STATIC_DIR / "session.html")


# --- Dashboard API (iTerm2 Python API) ---

from iterm_bridge import bridge
from chat_handler import handle_chat
from session_watcher import watcher as _session_watcher
import chat_store
import memory
import soul_review
import tool_guard

# Active web-console WebSockets. The session watcher, self-upgrade loop,
# and any future broadcaster push `notify` frames through here.
_active_ws_clients: set[WebSocket] = set()

# Number of chat turns currently mid-stream. Incremented just before
# handle_chat() is awaited, decremented in finally. The self-upgrade loop
# reads this via get_in_flight_count() and defers restarts while > 0 so it
# never kills a user's in-progress response. Single-threaded in the event
# loop, so plain int mutation is fine.
_chat_in_flight: int = 0


def get_in_flight_count() -> int:
    """Number of chat turns currently executing in the /ws endpoint."""
    return _chat_in_flight


@contextlib.asynccontextmanager
async def _chat_in_flight_cm():
    """Mark an agent turn in-flight for the duration of the `with`. Used by the
    proactive briefing so self_upgrade defers a re-exec until the brief finishes
    (the same 'never re-exec mid-turn' protection the WS path gives user turns)."""
    global _chat_in_flight
    _chat_in_flight += 1
    try:
        yield
    finally:
        _chat_in_flight -= 1


# NOTE: _relay_broadcast is defined once, below near the broadcast helpers
# (it needs no early definition — nothing above this point calls it).


@app.get("/api/sessions", dependencies=[Depends(require_lan_token)])
async def api_list_sessions():
    """List all iTerm2 sessions."""
    sessions = await bridge.list_sessions()
    return {
        "sessions": [
            {
                "id": s.session_id,
                "project": s.project,
                "name": s.name,
                "pid": s.pid,
                "tty": s.tty,
                "cwd": s.cwd,
            }
            for s in sessions
        ]
    }


@app.get("/api/sessions/{session_id}/read", dependencies=[Depends(require_lan_token)])
async def api_read_session(session_id: str, color: bool = False, after: int | None = None):
    """Read lines from a session via iTerm2 Python API.

    color=true returns ANSI-escaped content for frontend colorization
    (via ansi_up or similar). Default stays plain for backwards compat
    with existing consumers.

    after=<int> switches to incremental mode: returns only lines with
    absolute line number greater than `after`, plus bookkeeping fields
    (`last_line`, `overflow`, `dropped_prefix`). When `after` is omitted,
    behavior matches the prior API but the JSON body now also always
    includes `last_line` so clients can seamlessly pivot to incremental
    polling. Unknown-field-tolerant consumers are unaffected.
    """
    if after is not None:
        result = await bridge.read_session_incremental(
            session_id, after_line=after, color=color
        )
        return result

    # Non-incremental path — use the incremental reader internally so we
    # can report last_line back to the frontend for its first poll.
    initial = await bridge.read_session_incremental(
        session_id, after_line=None, num_lines_initial=1000, color=color
    )
    if "error" in initial and "content" not in initial:
        return {"content": initial["error"], "last_line": -1}
    return {
        "content": initial.get("content", ""),
        "last_line": initial.get("last_line", -1),
    }


@app.get("/api/network-info", dependencies=[Depends(require_lan_token)])
async def api_network_info():
    """Get network information including local IPs and QR code for mobile access."""
    primary_ip = get_primary_ip()
    all_ips = get_local_ip_addresses()

    # Detect if SSL is enabled
    cert_file = Path(__file__).parent / "certs" / "cert.pem"
    protocol = "https" if cert_file.exists() else "http"

    result = {
        "primary_ip": primary_ip,
        "all_ips": all_ips,
        "urls": [],
        "ssl_enabled": cert_file.exists(),
    }

    if primary_ip:
        url = attach_token_to_url(f"{protocol}://{primary_ip}:8765")
        result["urls"].append(url)
        result["qr_url"] = url

    return result


@app.get("/api/relay-info", dependencies=[Depends(require_lan_token)])
async def api_relay_info():
    """Get relay pairing URL if relay is enabled."""
    global _relay_client
    if _relay_client:
        return {
            "enabled": True,
            "pairing_url": _relay_client.pairing_url,
            "expires_at": _relay_client.token_created_at + _relay_client.token_ttl,
        }
    return {"enabled": False, "pairing_url": None}


@app.post("/api/relay-refresh", dependencies=[Depends(require_lan_token)])
async def api_relay_refresh():
    """Rotate relay pairing token and return new pairing URL."""
    global _relay_client
    if _relay_client:
        _relay_client.rotate_token()
        return {
            "enabled": True,
            "pairing_url": _relay_client.pairing_url,
            "expires_at": _relay_client.token_created_at + _relay_client.token_ttl,
        }
    return {"enabled": False}


@app.post("/api/relay-revoke", dependencies=[Depends(require_lan_token)])
async def api_relay_revoke():
    """Revoke all remote access: broadcast to clients, close their sockets,
    invalidate the current pairing token, and rotate to a fresh link."""
    global _relay_client
    if _relay_client:
        _relay_client.revoke_all()
        return {
            "enabled": True,
            "revoked": True,
            "pairing_url": _relay_client.pairing_url,
            "expires_at": _relay_client.token_created_at + _relay_client.token_ttl,
        }
    return {"enabled": False, "revoked": False}


@app.get("/api/qr-code", dependencies=[Depends(require_lan_token)])
async def api_qr_code():
    """Generate QR code PNG for the primary network URL.

    The QR encodes the URL WITH the LAN bearer token so a fresh phone
    scan can complete pairing in one tap. Because the token is embedded,
    this endpoint itself is gated — callers must already possess the
    token (e.g. the console loaded from the startup URL).
    """
    primary_ip = get_primary_ip()
    if not primary_ip:
        return Response(content=b"", media_type="image/png")

    cert_file = Path(__file__).parent / "certs" / "cert.pem"
    protocol = "https" if cert_file.exists() else "http"
    url = attach_token_to_url(f"{protocol}://{primary_ip}:8765")
    qr_bytes = generate_qr_code(url, size=8)
    return Response(content=qr_bytes, media_type="image/png")


@app.get("/api/relay-qr", dependencies=[Depends(require_lan_token)])
async def api_relay_qr():
    """Generate QR code PNG for the relay pairing URL."""
    global _relay_client
    if not _relay_client:
        return Response(content=b"", media_type="image/png")
    qr_bytes = generate_qr_code(_relay_client.pairing_url, size=6)
    return Response(content=qr_bytes, media_type="image/png")


@app.post("/api/sessions/{session_id}/send", dependencies=[Depends(require_lan_token)])
async def api_send_to_session(session_id: str, body: dict):
    """Send text to a session via iTerm2 Python API."""
    text = body.get("text", "")
    if not text:
        return {"result": "内容为空"}
    result = await bridge.send_text(session_id, text)
    if result == "sent":
        return {"result": "已发送"}
    return {"result": result}


@app.get("/static/cert.pem")
async def download_cert():
    """Download SSL certificate for manual trust (optional)."""
    cert_path = Path(__file__).parent / "certs" / "cert.pem"
    if cert_path.exists():
        return FileResponse(
            cert_path,
            media_type="application/x-pem-file",
            filename="roboot-cert.pem"
        )
    return {"error": "Certificate not found"}


@app.post("/api/tts", dependencies=[Depends(require_lan_token)])
async def api_tts(body: dict):
    """Convert text to speech. Extracts spoken part automatically."""
    audio = await synthesize_spoken(body.get("text", ""))
    return Response(content=audio, media_type="audio/mpeg")


@app.get("/api/filevault-status", dependencies=[Depends(require_lan_token)])
async def api_filevault_status():
    """Report macOS FileVault status so the console can warn the user
    if disk encryption is off. See `filevault_status.py` for why this
    matters to Roboot's at-rest security model."""
    import filevault_status as fv
    return await fv.check()


@app.get("/healthz")
async def healthz():
    """Lightweight liveness/readiness endpoint for desktop wrapper & monitors."""
    return {
        "status": "ok",
        "in_flight": _chat_in_flight,
        "relay_connected": bool(_relay_client and getattr(_relay_client, "ws", None)),
    }


@app.post("/api/hooks/claude-code", dependencies=[Depends(require_lan_token)])
async def api_claude_code_hook(payload: dict):
    """Receive Claude Code native Hook events (Notification / Stop /
    PermissionRequest / PreToolUse) and push instant real-time notifications
    to all connected consoles + paired mobile clients — eliminating 5s iTerm2
    polling lag when hooks are configured in ~/.claude/settings.json."""
    event = str(payload.get("hook_event_name") or payload.get("event") or "Notification")
    cwd = str(payload.get("cwd") or "")
    project = Path(cwd).name if cwd else str(payload.get("project") or "Claude Code")
    tool_name = str(payload.get("tool_name") or "")
    message = str(
        payload.get("message")
        or payload.get("title")
        or payload.get("notification")
        or (f"请求执行 {tool_name}" if tool_name else event)
    ).strip()[:200]
    session_id = str(payload.get("session_id") or "")

    icon = "🛑" if event == "Stop" else "🔔"
    frame = {
        "type": "notify",
        "kind": "claude_hook",
        "event": event,
        "session_id": session_id,
        "project": project,
        "prompt_line": message,
        "text": f"{icon} {project} ({event}): {message}",
    }
    sent = await _broadcast_frame(frame)
    return {"ok": True, "delivered": sent}


@app.post("/api/chat-history-wipe", dependencies=[Depends(require_lan_token)])
async def api_chat_history_wipe():
    """Drop every chat session + message from `.chat_history.db` and VACUUM
    the file so deleted pages are reclaimed. One-shot hygiene button for the
    console; mirrors the intent of the relay-revoke control but for local data."""
    deleted = await chat_store.wipe_all()
    return {"deleted_messages": deleted}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # Auth happens before accept() so unauthenticated connections are
    # rejected at handshake time without the server ever echoing a
    # subprotocol. A valid token produces a "bearer.<token>"
    # subprotocol that we must echo back, or browsers will close with
    # "failed to execute 'WebSocket'".
    try:
        subprotocol = await require_lan_token_ws(ws)
    except WebSocketDisconnect:
        return
    if subprotocol:
        await ws.accept(subprotocol=subprotocol)
    else:
        await ws.accept()
    _active_ws_clients.add(ws)
    runtime = _get_runtime()
    # Build personality fresh from soul.md each session
    sessions_summary = await summarize_sessions()
    personality = build_personality(channel="web", sessions_summary=sessions_summary)
    try:
        session = _create_budgeted_chat_session(runtime, system_prompt=personality)
    except DailyBudgetExceededError as e:
        await ws.send_json({"type": "error", "content": str(e)})
        await ws.close(code=1008)
        _active_ws_clients.discard(ws)
        return
    # Layer A: if this is a reconnect carrying a prior history_session_id,
    # replay the last few turns so the agent doesn't greet the user as if
    # they never met. New connections (no prior id) get a fresh row.
    prior_history_id: str | None = None
    history_session_id = await chat_store.create_session(source="local")

    name = get_name()
    await ws.send_json(
        {
            "type": "response",
            "content": f"Hey，我是 {name}。有什么事？",
            "history_session_id": history_session_id,
        }
    )

    # Flush any proactive briefings saved while no console was connected.
    try:
        import proactive

        for missed in await asyncio.to_thread(proactive.drain_inbox):
            await ws.send_json(missed)
    except Exception:
        logger.debug("proactive inbox drain failed", exc_info=True)

    # Reader/runner split: the WS receive loop must keep pumping while a
    # chat turn is in-flight, otherwise tool_approval/soul_review decision
    # frames sit unread and the gate always times out. User-input frames go
    # onto a queue so chat turns still serialize one-at-a-time per session.
    chat_queue: asyncio.Queue = asyncio.Queue()

    async def chat_runner() -> None:
        global _chat_in_flight
        while True:
            user_text = await chat_queue.get()
            if user_text is None:  # shutdown sentinel
                return
            _chat_in_flight += 1
            origin_token = tool_guard.current_origin.set("local")
            try:
                _reset_daily_budget_if_needed(runtime)
                rem = getattr(runtime, "budget_remaining_usd", None)
                if rem is not None and rem <= 0:
                    await ws.send_json(
                        {
                            "type": "error",
                            "content": "今日预算已用完，请明日再试或调高 config.yaml 中的 daily_budget_usd。",
                        }
                    )
                    continue
                await handle_chat(
                    session,
                    user_text,
                    ws.send_json,
                    history_session_id=history_session_id,
                )
            except Exception as e:
                try:
                    await ws.send_json({"type": "error", "content": str(e)})
                except Exception:
                    pass
            finally:
                tool_guard.current_origin.reset(origin_token)
                _chat_in_flight -= 1
            memory.record_turn_and_maybe_distill(history_session_id, runtime=runtime)

    runner_task = asyncio.create_task(chat_runner())

    try:
        while True:
            data = await ws.receive_text()
            try:
                msg = json.loads(data)
            except json.JSONDecodeError:
                await ws.send_json({"type": "error", "content": "无效的 JSON 消息"})
                continue
            if not isinstance(msg, dict):
                continue
            # soul_review decisions arrive out-of-band from chat turns;
            # resolve the pending future and move on (stale req_ids are
            # fine — user may have clicked after the timeout fired).
            if msg.get("type") == "soul_review_decision":
                soul_review.resolve_decision(
                    msg.get("req_id", ""), bool(msg.get("approved"))
                )
                continue
            if msg.get("type") == "tool_approval_decision":
                tool_guard.resolve_decision(
                    msg.get("req_id", ""), bool(msg.get("approved"))
                )
                continue
            # A client that wants to resume sends `resume_session_id` on
            # its first payload. We replay once, then stick to the new
            # history_session_id going forward so we don't double-record.
            if prior_history_id is None:
                rid = msg.get("resume_session_id")
                if rid:
                    prior_history_id = rid
                    try:
                        await memory.replay_history(session, rid)
                    except Exception as e:
                        print(f"[memory] replay_history failed: {e}")
            user_text = msg.get("content", "").strip()
            if not user_text:
                continue
            await chat_queue.put(user_text)
    except WebSocketDisconnect:
        pass
    finally:
        await chat_queue.put(None)
        try:
            await asyncio.wait_for(runner_task, timeout=2.0)
        except asyncio.TimeoutError:
            runner_task.cancel()
        _active_ws_clients.discard(ws)


async def _broadcast_local_ws(frame: dict) -> int:
    """Fan `frame` out to every active local web-console WebSocket."""
    sent = 0
    dead: list[WebSocket] = []
    for client_ws in list(_active_ws_clients):
        try:
            await client_ws.send_json(frame)
            sent += 1
        except Exception:
            dead.append(client_ws)
    for client_ws in dead:
        _active_ws_clients.discard(client_ws)
    return sent


async def _relay_broadcast(relay, frame: dict) -> None:
    """Encrypt and push `frame` to every paired relay client."""
    for cid in list(getattr(relay, "_ciphers", {}).keys()):
        try:
            await relay._send_to_client(cid, frame)
        except Exception:
            pass


async def _forward_to_relay(frame: dict, *, sessions_only: bool = False) -> int:
    """Best-effort push to paired mobile clients via the relay.

    In single-loop Gateway mode (default), `_relay_client` runs on the same
    event loop as FastAPI so we await directly; if a test or custom host runs
    it on another loop, we fall back to `run_coroutine_threadsafe`.
    """
    relay = _relay_client
    if relay is None:
        return 0
    if sessions_only:
        if not getattr(relay, "_sessions_subscribed", None):
            return 0
        coro = relay._broadcast_sessions_changed(frame)
    else:
        if not getattr(relay, "_ciphers", None):
            return 0
        coro = _relay_broadcast(relay, frame)

    relay_loop = getattr(relay, "_loop", None)
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None

    try:
        if relay_loop is None or relay_loop is running:
            await coro
        else:
            asyncio.run_coroutine_threadsafe(coro, relay_loop)
        return 1
    except Exception:
        coro.close()
        return 0


async def _broadcast_frame(frame: dict) -> int:
    """Fan a single frame out to every connected daemon surface (local WS +
    paired relay); returns how many surfaces it reached."""
    sent = await _broadcast_local_ws(frame)
    sent += await _forward_to_relay(frame)
    return sent


async def _broadcast_waiting_notification(payload: dict) -> None:
    """Session-watcher subscriber: push a notify frame to every active console
    and paired relay client."""
    text = f"🔔 Session {payload.get('project', '?')}: {payload.get('prompt_line', '')}"
    frame = {
        "type": "notify",
        "text": text,
        "session_id": payload.get("session_id"),
        "project": payload.get("project"),
        "prompt_line": payload.get("prompt_line"),
    }
    await _broadcast_frame(frame)


async def _broadcast_soul_review(frame: dict) -> None:
    """soul_review broadcaster for local LAN consoles. (RelayClient registers
    its own broadcaster on the shared event loop — no duplicate forwarding.)"""
    await _broadcast_local_ws(frame)


async def _broadcast_tool_approval(frame: dict) -> None:
    """tool_guard broadcaster for local LAN consoles. (RelayClient registers
    its own broadcaster on the shared event loop — no duplicate modals.)"""
    await _broadcast_local_ws(frame)


async def _broadcast_sessions_changed() -> None:
    """Push a content-free `sessions_changed` frame to active consoles and
    subscribed relay clients."""
    frame = {"type": "sessions_changed"}
    await _broadcast_local_ws(frame)
    await _forward_to_relay(frame, sessions_only=True)


def _register_soul_review_broadcaster() -> None:
    """Idempotent registration (startup hooks can fire repeatedly under
    some reload scenarios; soul_review.register_broadcaster dedupes)."""
    soul_review.register_broadcaster(_broadcast_soul_review)


def _register_tool_guard_broadcaster() -> None:
    """Idempotent registration; tool_guard.register_broadcaster dedupes."""
    tool_guard.register_broadcaster(_broadcast_tool_approval)


async def _deliver_reminder(reminder: dict) -> bool:
    """Scheduler delivery for the daemon's surfaces (local consoles + relay).

    Returns True if the reminder reached at least one surface."""
    frame = {
        "type": "notify",
        "kind": "reminder",
        "reminder_id": reminder.get("id"),
        "text": f"⏰ 提醒: {reminder.get('text', '')}",
    }
    return (await _broadcast_frame(frame)) > 0


async def _start_session_watcher():
    _session_watcher.subscribe(_broadcast_waiting_notification)
    _session_watcher.subscribe_sessions_changed(_broadcast_sessions_changed)
    _session_watcher.start()
    _register_soul_review_broadcaster()
    _register_tool_guard_broadcaster()
    # Reminder dispatcher for the daemon-owned surfaces. Origin "" covers
    # reminders created by in-process callers that never set the contextvar.
    _scheduler.start_dispatcher(["local", "relay", ""], _deliver_reminder)
    # Connect configured MCP servers in the BACKGROUND so a slow/missing server
    # can't delay readiness. Their tools register as `server.tool` (dotted),
    # landing outside tool_guard's native snapshot → gated as external writes.
    global _mcp_bootstrap_task, _briefing_task
    import mcp_bootstrap

    config = _load_config()
    mcp_configs = mcp_bootstrap.parse_mcp_configs(config)
    mcp_ro_map = mcp_bootstrap.parse_mcp_read_only_map(config)
    if mcp_configs:
        # Retain the task handle: an unreferenced task can be GC-cancelled on
        # 3.11, and shutdown needs something to cancel/await.
        _mcp_bootstrap_task = asyncio.create_task(
            _bootstrap_mcp(mcp_configs, read_only_map=mcp_ro_map)
        )

    # Proactive daily briefing (opt-in). Runs a read-only autonomous agent turn
    # at a set local time and pushes the result to connected surfaces. Off
    # unless config enables it. `enabled` is parsed STRICTLY so a quoted
    # "false" (truthy string) can't silently enable an autonomous turn.
    brief_cfg = (config.get("proactive") or {}).get("briefing") or {}
    enabled = brief_cfg.get("enabled")
    if enabled is True or str(enabled).strip().lower() in {"true", "1", "yes", "on"}:
        import proactive

        hhmm = str(brief_cfg.get("time", "08:00"))
        prompt = brief_cfg.get("prompt") or proactive.DEFAULT_BRIEFING_PROMPT
        _briefing_task = asyncio.create_task(
            proactive.briefing_loop(
                _get_runtime(),
                hhmm=hhmm,
                prompt=prompt,
                push=_broadcast_frame,
                build_personality=lambda: build_personality(channel="web"),
                in_flight=_chat_in_flight_cm,
            )
        )
        logger.info("proactive briefing scheduled daily at %s", hhmm)


async def _bootstrap_mcp(configs, read_only_map=None) -> None:
    """Connect MCP servers into the (already-built) runtime registry.

    Runs after `_get_runtime()` so the native-tool snapshot is taken BEFORE any
    MCP tool is registered — MCP tools must NOT be captured as native. The
    MCPClient is created and published to `_mcp_client` BEFORE connecting, so a
    shutdown that races this can still `disconnect_all()` whatever connected.
    """
    global _mcp_client
    import mcp_bootstrap
    from arcana.mcp.client import MCPClient

    rt = _get_runtime()
    if rt._tool_gateway is None:
        return
    _mcp_client = MCPClient()
    try:
        _, connected = await mcp_bootstrap.connect_mcp_servers(
            rt._tool_gateway.registry,
            configs,
            client=_mcp_client,
            read_only_map=read_only_map,
        )
    except Exception:
        logger.warning("MCP bootstrap failed", exc_info=True)
        return
    if connected:
        logger.info("MCP servers connected: %s", ", ".join(connected))


def _ensure_relay_client():
    """Instantiate `_relay_client` once if relay is enabled in config.yaml."""
    global _relay_client
    if _relay_client is not None:
        return _relay_client
    config = _load_config()
    relay_config = config.get("remote_access") or {}
    relay_method = relay_config.get("method", "none")
    relay_enabled = (
        relay_method in ("official_relay", "custom_relay")
        or (relay_config.get("relay") or {}).get("enabled", False)
    )
    if not relay_enabled:
        return None
    relay_url = (relay_config.get("relay") or {}).get(
        "endpoint", "wss://relay.coordbound.com"
    )
    from relay_client import RelayClient

    _relay_client = RelayClient(
        relay_url=relay_url,
        runtime=_get_runtime(),
        build_personality=lambda: build_personality(channel="web"),
        get_name=get_name,
    )
    return _relay_client


async def _start_relay_if_enabled() -> None:
    """Run RelayClient on FastAPI's MAIN event loop (single-loop Gateway).

    Eliminates cross-thread event-loop corruption on tool_guard, soul_review,
    iterm_bridge, scheduler, and MCP stdio transports — and works identically
    whether started via `python server.py` or `uvicorn server:app`.
    """
    global _relay_task
    relay = _ensure_relay_client()
    if relay is None:
        return
    if _relay_task is not None and not _relay_task.done():
        return
    _relay_task = asyncio.create_task(relay.start())
    logger.info("RelayClient started on main event loop")


async def _start_self_upgrade_loop():
    """Opt-in code self-upgrade loop.

    Gated on ``ROBOOT_AUTO_UPGRADE=1`` so dev checkouts and CI never
    auto-pull. See ``self_upgrade.py`` for the full rationale and
    failure-handling contract.
    """
    global _self_upgrade_task
    if os.environ.get("ROBOOT_AUTO_UPGRADE") == "1":
        from self_upgrade import run_upgrade_loop

        _self_upgrade_task = asyncio.create_task(run_upgrade_loop(app))


async def shutdown():
    global _runtime, _mcp_client, _mcp_bootstrap_task, _briefing_task, _self_upgrade_task, _relay_task, _relay_client
    for task_name in ("_briefing_task", "_self_upgrade_task", "_mcp_bootstrap_task"):
        t = globals().get(task_name)
        if t is not None:
            t.cancel()
            try:
                await t
            except BaseException:
                pass
            globals()[task_name] = None
    if _relay_client is not None:
        try:
            _relay_client.stop()
        except Exception:
            logger.warning("relay stop failed", exc_info=True)
    if _relay_task is not None:
        _relay_task.cancel()
        try:
            await _relay_task
        except BaseException:
            pass
        _relay_task = None
    try:
        await _session_watcher.stop()
    except Exception:
        logger.warning("session_watcher stop failed", exc_info=True)
    try:
        await _scheduler.stop_dispatcher()
    except Exception:
        logger.warning("scheduler stop_dispatcher failed", exc_info=True)
    if _mcp_client is not None:
        try:
            await _mcp_client.disconnect_all()
        except Exception:
            logger.warning("MCP disconnect_all failed", exc_info=True)
        _mcp_client = None
    try:
        await bridge.close()
    except Exception:
        logger.warning("iterm_bridge close failed", exc_info=True)
    if _runtime:
        await _runtime.close()
        _runtime = None


if __name__ == "__main__":
    import uvicorn

    # Check for SSL certificates
    cert_file = Path(__file__).parent / "certs" / "cert.pem"
    key_file = Path(__file__).parent / "certs" / "key.pem"
    use_ssl = cert_file.exists() and key_file.exists()
    protocol = "https" if use_ssl else "http"

    # Display startup banner with network information
    print("\n" + "=" * 60)
    print("🤖 Roboot - Personal AI Agent Hub")
    print("=" * 60)

    if use_ssl:
        print("\n🔒 SSL/TLS: ENABLED (HTTPS + WSS)")
        print("   ✅ Encrypted communication")
        print("   ✅ Camera & voice enabled")
    else:
        print("\n⚠️  SSL/TLS: DISABLED (HTTP only)")
        print("   ❌ Camera & voice require HTTPS")
        print("   💡 Run: python -m tools.generate_cert to enable SSL")

    # Local access
    print(f"\n📍 Local access:")
    print(f"   {attach_token_to_url(f'{protocol}://localhost:8765')}")

    # Pre-warm the LAN token so the banner URL + QR carry it.
    load_or_generate_token()

    # Network access with QR code
    primary_ip = get_primary_ip()
    if primary_ip:
        network_url = attach_token_to_url(f"{protocol}://{primary_ip}:8765")
        print(f"\n📱 Mobile access (scan QR code):")
        print(f"   {network_url}")

        if use_ssl:
            print("\n   ⚠️  First time: Trust the certificate on your phone")
            print("   📖 See docs/ssl-trust-guide.md for instructions")
        print()

        # Generate and display QR code in terminal
        try:
            qr_ascii = generate_qr_ascii(network_url)
            print(qr_ascii)
            print()
        except Exception as e:
            print(f"   (QR code generation failed: {e})")

        all_ips = get_local_ip_addresses()
        if len(all_ips) > 1:
            print("\n🌐 Other network interfaces:")
            for ip in all_ips:
                if ip != primary_ip:
                    print(f"   {attach_token_to_url(f'{protocol}://{ip}:8765')}")
    else:
        print("\n⚠️  No network interface detected (localhost only)")

    # Optional: Pre-create relay client so we can print the pairing QR in the
    # startup banner. The actual WebSocket task starts inside FastAPI's lifespan
    # on the MAIN event loop (no separate relay thread!).
    relay = _ensure_relay_client()
    if relay is not None:
        pairing_url = relay.pairing_url
        print(f"\n\U0001F30D Remote access (relay):")
        print(f"   {pairing_url}")
        print()
        try:
            qr_ascii = generate_qr_ascii(pairing_url)
            print(qr_ascii)
        except Exception:
            pass
        print("\n\u2705 Relay configured -- will connect on main event loop")

    print("\n" + "=" * 60 + "\n")

    # Start server - bind to 0.0.0.0 to accept connections from network
    if use_ssl:
        uvicorn.run(
            app,
            host="0.0.0.0",
            port=8765,
            log_level="warning",
            ssl_keyfile=str(key_file),
            ssl_certfile=str(cert_file),
        )
    else:
        uvicorn.run(app, host="0.0.0.0", port=8765, log_level="warning")
