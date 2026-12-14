"""Regression tests locking in the security, reliability, and 2026 upgrade fixes."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import auth
import mcp_bootstrap
import memory
import proactive
import server
import soul_review
import tool_guard
from tools import face_db, files, scheduler, shell as shell_mod, soul as soul_mod, vision


# ---------------------------------------------------------------------------
# 1. CSWSH Origin validation + Loopback subprotocol echo
# ---------------------------------------------------------------------------


class _FakeWS:
    def __init__(self, client_host, *, headers=None, subprotocols=None):
        self.client = SimpleNamespace(host=client_host) if client_host else None
        self.headers = headers or {}
        self.scope = {"subprotocols": subprotocols or []}
        self.query_params = {}
        self.closed_with = None

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code


async def test_ws_rejects_cross_site_origin_even_on_loopback():
    from fastapi import WebSocketDisconnect

    ws = _FakeWS(
        "127.0.0.1",
        headers={"origin": "https://evil.example.com", "host": "localhost:8765"},
    )
    with pytest.raises(WebSocketDisconnect):
        await auth.require_lan_token_ws(ws)
    assert ws.closed_with == 4403


async def test_ws_loopback_echoes_bearer_subprotocol_when_present():
    ws = _FakeWS(
        "127.0.0.1",
        headers={"origin": "http://localhost:8765", "host": "localhost:8765"},
        subprotocols=["bearer.some-token"],
    )
    out = await auth.require_lan_token_ws(ws)
    assert out == "bearer.some-token"
    assert ws.closed_with is None


# ---------------------------------------------------------------------------
# 2. Autonomous read-only sandbox (remember_user / add_note / forget_face / soul_review)
# ---------------------------------------------------------------------------


def test_write_tools_declare_write_side_effect():
    for fn in (soul_mod.remember_user, soul_mod.add_note, vision.forget_face):
        spec = getattr(fn, "_arcana_tool_spec", None) or getattr(fn, "__arcana_spec__", None)
        if spec is not None:
            se = getattr(spec.side_effect, "value", spec.side_effect)
            assert str(se).lower() == "write"


async def test_soul_review_blocks_autonomous_briefing_even_when_off(tmp_path, monkeypatch):
    monkeypatch.setenv("ROBOOT_SOUL_REVIEW", "off")
    monkeypatch.setattr(soul_review, "PENDING_DIR", tmp_path / "pending")
    tok = tool_guard.current_origin.set("briefing")
    try:
        dec_async = await soul_review.review_write("old", "poisoned", origin="remember_user")
        dec_sync = soul_review.review_write_sync("old", "poisoned", origin="self_feedback")
    finally:
        tool_guard.current_origin.reset(tok)
    assert dec_async == soul_review.Decision.REJECTED
    assert dec_sync == soul_review.Decision.REJECTED


# ---------------------------------------------------------------------------
# 3. iterm_bridge.create_session shell injection defense
# ---------------------------------------------------------------------------


async def test_iterm_create_session_quotes_directory_and_prompt(monkeypatch):
    from iterm_bridge import ITermBridge

    sent: list[str] = []

    class FakeSession:
        async def async_send_text(self, text: str):
            sent.append(text)

    class FakeTab:
        current_session = FakeSession()

    class FakeWindow:
        async def async_create_tab(self):
            return FakeTab()

    class FakeApp:
        current_terminal_window = FakeWindow()

    b = ITermBridge()
    monkeypatch.setattr(b, "_get_app", AsyncMock(return_value=FakeApp()))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    await b.create_session("/tmp/a; rm -rf /", initial_prompt='hello $(whoami) `id` "x"')
    assert len(sent) == 1
    cmd = sent[0].strip()
    # Both directory and prompt must be single-quoted by shlex.quote so shell
    # metacharacters cannot execute.
    assert "'/tmp/a; rm -rf /'" in cmd
    assert "$(whoami)" in cmd
    assert cmd.startswith("cd '/tmp/a; rm -rf /' && claude '")


# ---------------------------------------------------------------------------
# 4. face_db path traversal & glob injection defense
# ---------------------------------------------------------------------------


def test_face_db_prevents_path_traversal_and_glob_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(face_db, "DB_DIR", tmp_path)
    monkeypatch.setattr(face_db, "DB_FILE", tmp_path / "faces.json")
    monkeypatch.setattr(face_db, "PHOTO_DIR", tmp_path / "photos")

    class _FakeEncoding:
        def tolist(self):
            return [0.0, 0.0, 0.0, 0.0]

    enc = _FakeEncoding()
    face_db.enroll("../escape", enc, photo_bytes=b"jpegdata")
    face_db.enroll("bob", enc, photo_bytes=b"bobdata")
    face_db.enroll("bob_jr", enc, photo_bytes=b"jrdata")

    # Nothing written outside PHOTO_DIR.
    assert not (tmp_path / "escape_1.jpg").exists()
    photos_before = list((tmp_path / "photos").iterdir())
    assert len(photos_before) == 3

    # Forgetting "bob" must NOT delete "bob_jr"'s photo.
    assert face_db.forget("bob") is True
    remaining_names = {p.name for p in (tmp_path / "photos").iterdir()}
    assert any("bob_jr" in n for n in remaining_names)
    assert len(remaining_names) == 2


# ---------------------------------------------------------------------------
# 5. tools/soul.py backslash safety & self-feedback included in build_personality
# ---------------------------------------------------------------------------


async def test_soul_backslash_safe_and_reads_self_feedback(tmp_path, monkeypatch):
    soul_path = tmp_path / "soul.md"
    soul_path.write_text(
        "# Ava\n\n## Identity\n\n- **Name**: Ava\n\n"
        "## About User\n\n- old\n\n## Notes\n\n- note\n\n"
        "## 自我反馈\n\n- [2026-12-01] 回答不要太啰嗦\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(soul_mod, "SOUL_PATH", soul_path)
    monkeypatch.setattr(soul_mod, "SOUL_HISTORY_DIR", tmp_path / "history")
    monkeypatch.setenv("ROBOOT_SOUL_REVIEW", "off")

    # Backslash sequences (\1, \g<1>, trailing \) must not raise re.error.
    res = await soul_mod.remember_user(r"路径 C:\Users\1\g<0>\test\\")
    assert "记住了" in res
    assert r"C:\Users\1\g<0>\test\\" in soul_path.read_text(encoding="utf-8")

    # build_personality must read ## 自我反馈 and put static sections before dynamic context.
    prompt = soul_mod.build_personality(channel="web", sessions_summary="demo: idle")
    assert "## 自我反馈" in prompt
    assert "回答不要太啰嗦" in prompt
    assert prompt.index("## 能力") < prompt.index("## 你对用户的了解")
    assert prompt.index("## 自我反馈") < prompt.index("## Current context")


# ---------------------------------------------------------------------------
# 6. tools/shell.py kills timed-out subprocess + tolerates non-UTF-8 bytes
# ---------------------------------------------------------------------------


async def test_shell_kills_timed_out_process(monkeypatch):
    monkeypatch.setattr(shell_mod, "SHELL_TIMEOUT_S", 0.3)
    out = await shell_mod.shell("sleep 30")
    assert "超时" in out


async def test_shell_handles_non_utf8_output():
    out = await shell_mod.shell("python3 -c 'import sys; sys.stdout.buffer.write(b\"\\xff\\xfeok\")'")
    assert "ok" in out


# ---------------------------------------------------------------------------
# 7. tools/files.py Chinese UTF-8 boundary + .git/certs deny-policy
# ---------------------------------------------------------------------------


async def test_files_handles_chinese_utf8_boundary_and_denies_git_certs(tmp_path, monkeypatch):
    assert files._deny_reason(".git/config", for_write=False) is not None
    assert files._deny_reason("certs/key.pem", for_write=False) is not None

    # Create a Chinese UTF-8 file slightly larger than MAX_READ_BYTES where a naive
    # byte slice at MAX_READ_BYTES lands mid-character (200_000 % 3 == 2).
    zh_file = tmp_path / "big_zh.txt"
    zh_file.write_text("中" * 70_000, encoding="utf-8")  # 210,000 bytes
    out = await files.read_file(str(zh_file), offset=0, limit=5)
    assert "不是 UTF-8" not in out
    assert "中" in out


# ---------------------------------------------------------------------------
# 8. memory.py NOTHING exact match & 2*k message window & non-mutating every_k
# ---------------------------------------------------------------------------


async def test_memory_nothing_not_substring_and_fetches_2k_messages(monkeypatch):
    seen_limits: list[int] = []

    async def fake_list(sid, limit=200):
        seen_limits.append(limit)
        return [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]

    recorded: list[str] = []

    async def fake_remember(fact: str):
        recorded.append(fact)
        return "ok"

    async def fake_runner(_sp, _ut):
        return "用户说 nothing beats Python for scripting，非常喜欢简洁工具。"

    monkeypatch.setattr(memory.chat_store, "list_messages", fake_list)
    res = await memory.distill_and_record(
        "s1", runtime=object(), remember_user_fn=fake_remember, runner=fake_runner, k=10
    )
    assert seen_limits == [20]  # 2 * k messages
    assert res is not None
    assert len(recorded) == 1

    # Passing every_k must not mutate the global turn_counter.every_k.
    orig = memory.turn_counter.every_k
    memory.record_turn_and_maybe_distill("tmp-sess", runtime=object(), every_k=99)
    assert memory.turn_counter.every_k == orig
    memory.turn_counter.reset("tmp-sess")


# ---------------------------------------------------------------------------
# 9. scheduler crash-safe recovery of stale fired=2 claims
# ---------------------------------------------------------------------------


def test_scheduler_reclaims_stale_inflight_claims(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "DB_PATH", tmp_path / "r.db")
    now = time.time()
    rid = scheduler._add_sync("recover me", now - 200, 0, "local", None)
    # Claim at now - 200 (simulate process crashed before _finalize_sync ran)
    first = scheduler._claim_due_sync(["local"], now - 200)
    assert [c["id"] for c in first] == [rid]
    # Immediately after, not re-claimed.
    assert scheduler._claim_due_sync(["local"], now - 190) == []
    # After CLAIM_STALE_SECONDS, stale in-flight row is reclaimed automatically!
    reclaimed = scheduler._claim_due_sync(["local"], now)
    assert [c["id"] for c in reclaimed] == [rid]


# ---------------------------------------------------------------------------
# 10. MCP 2026 conservative Tool Annotations & read_only_tools allowlist
# ---------------------------------------------------------------------------


def test_mcp_2026_conservative_policy():
    from arcana.contracts.tool import SideEffect

    spec_read = SimpleNamespace(name="srv.trigger_fetch", side_effect=SideEffect.READ, requires_confirmation=False)
    mcp_tool_unlisted = SimpleNamespace(name="trigger_fetch", annotations=None)
    mcp_bootstrap._apply_mcp_2026_conservative_policy(
        spec_read, mcp_tool_unlisted, server_read_only={"get_briefing"}
    )
    assert spec_read.side_effect == SideEffect.WRITE

    spec_dest = SimpleNamespace(name="srv.wipe", side_effect=SideEffect.READ, requires_confirmation=False)
    mcp_tool_dest = SimpleNamespace(name="wipe", annotations={"destructiveHint": True})
    mcp_bootstrap._apply_mcp_2026_conservative_policy(spec_dest, mcp_tool_dest, server_read_only=None)
    assert spec_dest.side_effect == SideEffect.WRITE
    assert spec_dest.requires_confirmation is True


# ---------------------------------------------------------------------------
# 11. server.py /healthz, /static/captures auth, and Claude Code Hooks endpoint
# ---------------------------------------------------------------------------


def test_server_healthz_captures_auth_and_claude_hook(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_DIR", tmp_path)
    monkeypatch.setattr(auth, "TOKEN_PATH", tmp_path / "lan_token")
    auth._reset_cache_for_tests()
    token = auth.load_or_generate_token()

    cap_dir = tmp_path / "captures"
    cap_dir.mkdir()
    (cap_dir / "secret.png").write_bytes(b"PNGDATA")
    monkeypatch.setattr(server, "CAPTURES_DIR", cap_dir)

    client = TestClient(server.app)

    # /healthz works
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    # /static/captures requires LAN token (TestClient host is "testclient", not loopback)
    assert client.get("/static/captures/secret.png").status_code == 401
    ok = client.get("/static/captures/secret.png", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200
    assert ok.content == b"PNGDATA"

    # /api/hooks/claude-code requires LAN token and broadcasts notify frame
    assert client.post("/api/hooks/claude-code", json={"hook_event_name": "Stop"}).status_code == 401
    pushed: list[dict] = []

    async def fake_broadcast(frame: dict) -> int:
        pushed.append(frame)
        return 1

    monkeypatch.setattr(server, "_broadcast_frame", fake_broadcast)
    hr = client.post(
        "/api/hooks/claude-code",
        headers={"Authorization": f"Bearer {token}"},
        json={"hook_event_name": "Notification", "cwd": "/Users/ty/self/roboot", "message": "Waiting for approval"},
    )
    assert hr.status_code == 200
    assert hr.json()["delivered"] == 1
    assert pushed and pushed[0]["kind"] == "claude_hook"
    assert "roboot" in pushed[0]["text"]


# ---------------------------------------------------------------------------
# 12. proactive inbox persistence + drain
# ---------------------------------------------------------------------------


async def test_proactive_briefing_persists_to_inbox_when_no_surface(tmp_path, monkeypatch):
    monkeypatch.setattr(proactive, "INBOX_PATH", tmp_path / "inbox.json")

    class FakeSession:
        async def stream(self, _prompt):
            import arcana

            yield SimpleNamespace(
                event_type=arcana.StreamEventType.LLM_CHUNK,
                content="> 今日简报：一切正常。",
            )

    class FakeRuntime:
        def create_chat_session(self, system_prompt):
            return FakeSession()

    async def push_nobody(_frame):
        return 0  # nobody connected

    text = await proactive.run_briefing_once(
        FakeRuntime(), "brief", push_nobody, build_personality=lambda: "sys"
    )
    assert "今日简报" in text
    drained = proactive.drain_inbox()
    assert len(drained) == 1
    assert drained[0]["kind"] == "briefing"
    assert proactive.drain_inbox() == []


# ---------------------------------------------------------------------------
# 13. Telegram bot fails closed when allowed_users is empty
# ---------------------------------------------------------------------------


def test_telegram_is_allowed_fails_closed_when_empty(monkeypatch):
    pytest.importorskip("telegram")
    from adapters import telegram_bot

    monkeypatch.delenv("ROBOOT_TELEGRAM_ALLOW_ALL", raising=False)
    monkeypatch.setattr(telegram_bot, "CONFIG", {"telegram": {"allowed_users": []}})
    assert telegram_bot._is_allowed(123456) is False

    monkeypatch.setattr(telegram_bot, "CONFIG", {"telegram": {"allowed_users": [123456]}})
    assert telegram_bot._is_allowed(123456) is True
    assert telegram_bot._is_allowed(999999) is False


# ---------------------------------------------------------------------------
# 14. Arcana 1.4.2 daily budget rollover & cross-session enforcement + public handler
# ---------------------------------------------------------------------------


def test_daily_budget_rollover_resets_spend_and_enforces_cap(monkeypatch):
    import arcana

    rt = arcana.Runtime(
        providers={"deepseek": "sk-fake"},
        tools=[shell_mod.shell],
        budget=arcana.Budget(max_cost_usd=5.0),
        config=arcana.RuntimeConfig(default_provider="deepseek"),
        confirmation_handler=tool_guard.confirmation_callback,
    )
    assert rt._tool_gateway.confirmation_callback is tool_guard.confirmation_callback

    # Simulate spend on "yesterday"
    monkeypatch.setattr(server, "_runtime_budget_day", "2026-12-13")
    rt._total_cost_usd = 5.0
    rt._total_tokens_used = 42000
    assert rt.budget_used_usd == pytest.approx(5.0)
    assert rt.budget_remaining_usd == pytest.approx(0.0)

    # Same-day check: exhausted budget must reject new ChatSession creation.
    monkeypatch.setattr(server, "_runtime_budget_day", server.datetime.date.today().isoformat())
    with pytest.raises(server.DailyBudgetExceededError):
        server._create_budgeted_chat_session(rt, system_prompt="sys")

    # Partial spend on same day: new session receives remaining budget cap.
    rt._total_cost_usd = 3.25
    session = server._create_budgeted_chat_session(rt, system_prompt="sys")
    assert session is not None
    assert rt.budget_remaining_usd == pytest.approx(1.75)

    # Calendar date rollover -> counters reset to 0.0 / 0!
    monkeypatch.setattr(server, "_runtime_budget_day", "2026-01-01")
    server._reset_daily_budget_if_needed(rt)
    assert rt.budget_used_usd == pytest.approx(0.0)
    assert rt._total_tokens_used == 0
    assert rt.budget_remaining_usd == pytest.approx(5.0)

