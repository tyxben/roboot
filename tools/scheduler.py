"""Scheduler / reminder tool — delayed and recurring notifications.

Turns the agent from request-response into something that can act on its own
clock: "15 分钟后提醒我喝水", "1 小时后提醒我看 build", "每天 9 点提醒我吃药".

Design
------
Reminders persist to a SQLite file (`.reminders.db`, gitignored) so they
survive a daemon restart — mirrors chat_store's sync-sqlite-via-to_thread
pattern (autocommit + WAL). The agent tools just read/write rows, so they
work from any process (web console, relay, Telegram).

Delivery is done by a *dispatcher loop* that each long-running process starts
for the surfaces it owns:
  - server.py starts one for origins {local, relay, ""} → fans the reminder
    out to local consoles + paired mobile clients.
  - the Telegram bot starts one for origin {telegram} → DMs the owning user.

Origins are disjoint, so the two dispatchers never deliver the same reminder
twice. As belt-and-suspenders, a reminder is *claimed* with an atomic
`UPDATE ... SET fired=1 WHERE id=? AND fired=0` before delivery; only the
dispatcher whose UPDATE affected a row delivers it.

A new reminder in the same process wakes its dispatcher immediately via an
asyncio.Event; cross-process, the dispatcher's poll (<= POLL_INTERVAL)
picks it up. So the common case ("set from console, fires on console") is
instant.
"""

import asyncio
import logging
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Awaitable, Callable

import arcana

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent.parent / ".reminders.db"
POLL_INTERVAL = 20.0  # seconds; cross-process latency ceiling
MAX_DELAY_SECONDS = 365 * 86400  # 1 year — guard against fat-finger/overflow
CLAIM_STALE_SECONDS = 120.0  # reclaim in-flight (fired=2) rows after crash/restart
_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()
# When a due reminder reaches no surface, retry on a backoff instead of
# consuming it — so "remind me in 1h" survives a closed tab and fires when a
# console/phone reconnects. RETRY_BACKOFF pushes due_at forward each miss
# (NO hot-loop: the dispatcher then sleeps until the new due_at), and
# MAX_RETRIES bounds how long a permanently-undeliverable reminder churns
# (~24h at a 20s backoff) before it's dropped.
RETRY_BACKOFF = 20.0
MAX_RETRIES = int(24 * 3600 / RETRY_BACKOFF)

_INIT_SQL = """
CREATE TABLE IF NOT EXISTS reminders (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  text           TEXT NOT NULL,
  due_at         REAL NOT NULL,
  repeat_seconds REAL NOT NULL DEFAULT 0,
  origin         TEXT NOT NULL DEFAULT '',
  target         TEXT,
  created_at     REAL NOT NULL,
  attempts       INTEGER NOT NULL DEFAULT 0,
  fired          INTEGER NOT NULL DEFAULT 0,
  claimed_at     REAL
);
CREATE INDEX IF NOT EXISTS idx_reminders_due
  ON reminders(fired, due_at);
"""


def _connect() -> sqlite3.Connection:
    db_path = Path(DB_PATH)
    key = str(db_path.resolve())
    existed = db_path.exists()
    conn = sqlite3.connect(db_path, isolation_level=None)  # autocommit
    conn.execute("PRAGMA busy_timeout=5000")
    if (not existed) or (key not in _INITIALIZED_DBS):
        with _INIT_LOCK:
            if (not existed) or (key not in _INITIALIZED_DBS):
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript(_INIT_SQL)
                # Lightweight migration for existing DBs predating `claimed_at`.
                cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(reminders)").fetchall()
                }
                if "claimed_at" not in cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN claimed_at REAL")
                _INITIALIZED_DBS.add(key)
    return conn


# ---------------------------------------------------------------------------
# Sync DB ops (run via asyncio.to_thread so the loop never blocks on sqlite)
# ---------------------------------------------------------------------------


def _add_sync(
    text: str, due_at: float, repeat_seconds: float, origin: str, target: str | None
) -> int:
    # closing() actually closes the sqlite connection on exit — a bare
    # `with sqlite3.connect(...) as conn` only manages the transaction and
    # leaks the fd until cyclic GC. Applies to every op below.
    with closing(_connect()) as conn:
        cur = conn.execute(
            "INSERT INTO reminders(text, due_at, repeat_seconds, origin, target,"
            " created_at, fired) VALUES (?, ?, ?, ?, ?, ?, 0)",
            (text, due_at, repeat_seconds, origin, target, time.time()),
        )
        return int(cur.lastrowid)


def _list_pending_sync(
    origins: list[str] | None, target: str | None = None, *, strict_null_target: bool = False
) -> list[dict]:
    where = ["fired=0"]
    args: list = []
    if origins is not None:
        if not origins:
            return []
        where.append(f"origin IN ({','.join('?' for _ in origins)})")
        args.extend(origins)
    if target is not None:
        # Per-user scope within a surface (Telegram): one user must not see
        # another's reminders even though they share origin='telegram'.
        where.append("target=?")
        args.append(target)
    elif strict_null_target:
        where.append("target IS NULL")
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT id, text, due_at, repeat_seconds, origin, target FROM reminders"
            " WHERE " + " AND ".join(where) + " ORDER BY due_at ASC",
            tuple(args),
        ).fetchall()
    return [
        {
            "id": r[0],
            "text": r[1],
            "due_at": r[2],
            "repeat_seconds": r[3],
            "origin": r[4],
            "target": r[5],
        }
        for r in rows
    ]


def _cancel_sync(
    reminder_id: int,
    origin: str | None,
    target: str | None = None,
    *,
    strict_null_target: bool = False,
) -> bool:
    """Cancel a pending reminder, scoped to (origin, target) so a Telegram user
    can't cancel a console reminder — nor ANOTHER Telegram user's — by guessing
    its id. target adds the per-user scope within the telegram surface."""
    where = ["id=?", "fired=0"]
    args: list = [reminder_id]
    if origin is not None:
        where.append("origin=?")
        args.append(origin)
    if target is not None:
        where.append("target=?")
        args.append(target)
    elif strict_null_target:
        where.append("target IS NULL")
    with closing(_connect()) as conn:
        cur = conn.execute(
            "DELETE FROM reminders WHERE " + " AND ".join(where), tuple(args)
        )
        return cur.rowcount > 0


def _claim_due_sync(origins: list[str], now: float) -> list[dict]:
    """Atomically claim due, unfired reminders for the given origins by setting
    fired=2 + claimed_at=now (in-flight). Stale fired=2 claims older than
    CLAIM_STALE_SECONDS are automatically reclaimed so a crash or self_upgrade
    re-exec mid-delivery never permanently loses a reminder."""
    claimed: list[dict] = []
    with closing(_connect()) as conn:
        qs = ",".join("?" for _ in origins)
        # Reclaim any orphaned in-flight claims from a prior crash/restart.
        conn.execute(
            f"UPDATE reminders SET fired=0, claimed_at=NULL"
            f" WHERE fired=2 AND claimed_at IS NOT NULL AND claimed_at<=? AND origin IN ({qs})",
            (now - CLAIM_STALE_SECONDS, *origins),
        )
        candidates = conn.execute(
            f"SELECT id, text, due_at, repeat_seconds, origin, target, attempts"
            f" FROM reminders WHERE fired=0 AND due_at<=? AND origin IN ({qs})",
            (now, *origins),
        ).fetchall()
        for r in candidates:
            rid, text, due_at, repeat, origin, target, attempts = r
            cur = conn.execute(
                "UPDATE reminders SET fired=2, claimed_at=? WHERE id=? AND fired=0",
                (now, rid),
            )
            if cur.rowcount != 1:
                continue  # someone else claimed it
            claimed.append(
                {
                    "id": rid,
                    "text": text,
                    "due_at": due_at,
                    "repeat_seconds": repeat,
                    "origin": origin,
                    "target": target,
                    "attempts": attempts,
                }
            )
    return claimed


def _finalize_sync(
    rid: int,
    repeat: float,
    due_at: float,
    delivered: bool,
    now: float,
    attempts: int = 0,
) -> None:
    """Decide a claimed reminder's fate AFTER delivery was attempted."""
    def _next_slot() -> float:
        nxt = due_at + repeat
        while nxt <= now:
            nxt += repeat
        return nxt

    recurring = bool(repeat and repeat > 0)
    with closing(_connect()) as conn:
        if delivered:
            if recurring:
                conn.execute(
                    "UPDATE reminders SET fired=0, due_at=?, attempts=0, claimed_at=NULL WHERE id=?",
                    (_next_slot(), rid),
                )
            else:
                conn.execute(
                    "UPDATE reminders SET fired=1, claimed_at=NULL WHERE id=?",
                    (rid,),
                )
        elif attempts + 1 < MAX_RETRIES:
            # retry later — back off so we don't spin on an overdue row
            conn.execute(
                "UPDATE reminders SET fired=0, due_at=?, attempts=?, claimed_at=NULL WHERE id=?",
                (now + RETRY_BACKOFF, attempts + 1, rid),
            )
        else:
            logger.warning("reminder #%s undeliverable after %d tries, dropping",
                           rid, attempts + 1)
            if recurring:
                conn.execute(
                    "UPDATE reminders SET fired=0, due_at=?, attempts=0, claimed_at=NULL WHERE id=?",
                    (_next_slot(), rid),
                )
            else:
                conn.execute(
                    "UPDATE reminders SET fired=1, claimed_at=NULL WHERE id=?",
                    (rid,),
                )


def _next_due_at_sync(origins: list[str]) -> float | None:
    with closing(_connect()) as conn:
        qs = ",".join("?" for _ in origins)
        row = conn.execute(
            f"SELECT MIN(due_at) FROM reminders WHERE fired=0 AND origin IN ({qs})",
            tuple(origins),
        ).fetchone()
    return row[0] if row and row[0] is not None else None


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

_wake: asyncio.Event | None = None
_dispatcher_task: asyncio.Task | None = None


def _get_wake() -> asyncio.Event:
    global _wake
    if _wake is None:
        _wake = asyncio.Event()
    return _wake


async def _dispatcher_loop(
    origins: list[str], deliver: Callable[[dict], Awaitable[None]]
) -> None:
    wake = _get_wake()
    while True:
        try:
            now = time.time()
            for r in await asyncio.to_thread(_claim_due_sync, origins, now):
                delivered = False
                try:
                    # deliver() returns True if the reminder reached >=1 surface.
                    delivered = bool(await deliver(r))
                except Exception as e:
                    logger.warning("reminder delivery failed (#%s): %s", r["id"], e)
                # Consume / reschedule / retry based on whether it landed.
                await asyncio.to_thread(
                    _finalize_sync,
                    r["id"],
                    r["repeat_seconds"],
                    r["due_at"],
                    delivered,
                    now,
                    r["attempts"],
                )
            nxt = await asyncio.to_thread(_next_due_at_sync, origins)
            if nxt is None:
                timeout = POLL_INTERVAL
            else:
                timeout = max(0.0, min(POLL_INTERVAL, nxt - time.time()))
            # Event-driven wait with clean cancellation (eliminates 4 Hz busy-polling).
            if timeout > 0 and not wake.is_set():
                waiter = asyncio.create_task(wake.wait())
                try:
                    await asyncio.wait({waiter}, timeout=timeout)
                finally:
                    if not waiter.done():
                        waiter.cancel()
                        try:
                            await waiter
                        except asyncio.CancelledError:
                            pass
            wake.clear()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scheduler dispatcher error; backing off")
            await asyncio.sleep(POLL_INTERVAL)


def start_dispatcher(
    origins: list[str], deliver: Callable[[dict], Awaitable[None]]
) -> asyncio.Task:
    """Start (idempotently) the reminder dispatcher for `origins` in the
    current event loop. `deliver(reminder_dict)` is awaited for each due
    reminder. Returns the dispatcher task."""
    global _dispatcher_task
    if _dispatcher_task is not None and not _dispatcher_task.done():
        return _dispatcher_task
    _dispatcher_task = asyncio.create_task(_dispatcher_loop(origins, deliver))
    return _dispatcher_task


async def stop_dispatcher() -> None:
    """Cancel the dispatcher and await its unwind. Mainly for tests / clean
    shutdown — without awaiting the cancelled task, the event loop can't
    finalize cleanly (a dangling task + in-flight to_thread executor)."""
    global _dispatcher_task, _wake
    t = _dispatcher_task
    _dispatcher_task = None
    _wake = None
    if t is not None and not t.done():
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("scheduler dispatcher raised during shutdown")


def _fmt_when(due_at: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(due_at))


# ---------------------------------------------------------------------------
# Agent tools
# ---------------------------------------------------------------------------


def _current_origin() -> str:
    # Reuse tool_guard's origin contextvar so a reminder remembers which
    # surface created it (and which dispatcher should deliver it).
    try:
        import tool_guard

        return tool_guard.current_origin.get()
    except Exception:
        return ""


def _current_target(origin: str) -> str | None:
    if origin == "telegram":
        try:
            from tools.voice_switch import current_tg_user

            uid = current_tg_user.get(None)
            return str(uid) if uid is not None else None
        except Exception:
            return None
    return None


def coerce_int(value, default: int = 0) -> int | None:
    """Best-effort int from an LLM-supplied arg. Returns None if it isn't a
    whole number. Defense-in-depth: the @arcana.tool int schema makes providers
    send real ints, but a provider that ignores the schema (e.g. sends '600')
    must not crash the tool on a '600' < 0 comparison."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return int(f)


@arcana.tool(
    when_to_use=(
        "当用户要你在未来某个时间提醒他做某事时，例如'15分钟后提醒我喝水'、"
        "'1小时后提醒我看build'、'每天提醒我吃药'。把时间换算成秒传给 delay_seconds，"
        "周期性提醒再传 repeat_seconds。"
    ),
    what_to_expect="确认信息，包含提醒编号和触发时间",
    failure_meaning="参数不合法（时间为负或过大）或写入失败",
    side_effect="write",
)
async def schedule_reminder(
    text: str, delay_seconds: int, repeat_seconds: int = 0
) -> str:
    """安排一个在 delay_seconds 秒后触发的提醒；repeat_seconds>0 则周期重复。"""
    text = (text or "").strip()
    if not text:
        return "提醒内容不能为空"
    delay_seconds = coerce_int(delay_seconds, default=0)
    repeat_seconds = coerce_int(repeat_seconds, default=0)
    if delay_seconds is None or repeat_seconds is None:
        return "时间参数必须是整数秒"
    if delay_seconds <= 0:
        return "delay_seconds 必须为正整数（从现在起多少秒后提醒）"
    if delay_seconds > MAX_DELAY_SECONDS:
        return "提醒时间太远了（超过一年）"
    if repeat_seconds < 0:
        return "repeat_seconds 不能为负"
    origin = _current_origin()
    target = _current_target(origin)
    due_at = time.time() + float(delay_seconds)
    rid = await asyncio.to_thread(
        _add_sync, text, due_at, float(repeat_seconds or 0), origin, target
    )
    _get_wake().set()  # wake this process's dispatcher if it's the owner
    when = _fmt_when(due_at)
    extra = f"，之后每 {repeat_seconds} 秒重复" if repeat_seconds else ""
    return f"已设置提醒 #{rid}：将在 {when} 提醒你「{text}」{extra}"


@arcana.tool(
    when_to_use="当用户想查看自己设置了哪些待触发的提醒时",
    what_to_expect="待触发提醒的列表（编号、时间、内容）",
    failure_meaning="读取失败",
    side_effect="read",
)
async def list_reminders() -> str:
    """列出当前所有未触发的提醒。"""
    origin = _current_origin()
    # A surface only sees its own reminders, and within Telegram only the
    # triggering user's (target), matching how they're delivered. Never drop
    # origin filtering when origin == "" (fail closed to origin="").
    origins = [origin]
    target = _current_target(origin)
    strict_null = origin == "telegram" and target is None
    rows = await asyncio.to_thread(
        _list_pending_sync, origins, target, strict_null_target=strict_null
    )
    if not rows:
        return "当前没有待触发的提醒"
    lines = []
    for r in rows:
        rep = f"（每 {int(r['repeat_seconds'])}s 重复）" if r["repeat_seconds"] else ""
        lines.append(f"#{r['id']} {_fmt_when(r['due_at'])} — {r['text']}{rep}")
    return "待触发提醒：\n" + "\n".join(lines)


@arcana.tool(
    when_to_use="当用户想取消之前设置的某个提醒时，传入提醒编号",
    what_to_expect="取消成功或失败的确认",
    failure_meaning="该编号不存在或不属于当前来源",
    side_effect="write",
)
async def cancel_reminder(reminder_id: int) -> str:
    """按编号取消一个未触发的提醒。"""
    reminder_id = coerce_int(reminder_id, default=-1)
    if reminder_id is None or reminder_id < 0:
        return "提醒编号必须是整数"
    origin = _current_origin()
    target = _current_target(origin)
    strict_null = origin == "telegram" and target is None
    ok = await asyncio.to_thread(
        _cancel_sync, reminder_id, origin, target, strict_null_target=strict_null
    )
    return f"已取消提醒 #{reminder_id}" if ok else f"未找到可取消的提醒 #{reminder_id}"
