"""Shell command execution tool.

Dangerous-command gating lives in `tool_guard.py` (registered as Arcana's
`ToolGateway.confirmation_callback` at server startup). The decorator's
`requires_confirmation=True` flag is what triggers that callback before
each invocation; this function body does no danger detection of its own.

If the gate rejects the call, Arcana surfaces a CONFIRMATION_REJECTED
ToolError to the agent and this function never runs.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess

import arcana

SHELL_TIMEOUT_S = 30.0
MAX_CAPTURE_BYTES = 256 * 1024  # Cap RAM per stream before draining


async def _read_bounded(stream: asyncio.StreamReader | None, cap: int) -> bytes:
    """Read up to `cap` bytes from a subprocess stream while draining any tail."""
    if stream is None:
        return b""
    buf = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        remaining = cap - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
    return bytes(buf)


async def _terminate_proc_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the timed-out subprocess (and its process group if started in a new session)."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except Exception:
        pass


@arcana.tool(
    when_to_use="当用户让你在电脑上做任何事情：查文件、开应用、跑命令、查系统信息、操作 git 等",
    what_to_expect="命令的 stdout/stderr 输出，最多 4000 字符",
    failure_meaning="命令执行失败或超时，检查命令是否正确",
    # write, not read: this executes arbitrary commands. side_effect="read"
    # let Arcana schedule it concurrently with genuine read tools; "write"
    # serializes it like claude_code send/create and soul writes. The
    # approval gate fires either way (requires_confirmation), but the
    # metadata must not claim this is side-effect-free.
    side_effect="write",
    requires_confirmation=True,
)
async def shell(command: str) -> str:
    """在用户的 Mac 终端执行 shell 命令。"""
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        async def _collect() -> tuple[bytes, bytes]:
            out, err = await asyncio.gather(
                _read_bounded(proc.stdout, MAX_CAPTURE_BYTES),
                _read_bounded(proc.stderr, MAX_CAPTURE_BYTES),
            )
            await proc.wait()
            return out, err

        stdout, stderr = await asyncio.wait_for(_collect(), timeout=SHELL_TIMEOUT_S)
        output = stdout.decode("utf-8", errors="replace") + stderr.decode(
            "utf-8", errors="replace"
        )
        return output[:4000] or "(无输出)"
    except asyncio.TimeoutError:
        if proc is not None:
            await _terminate_proc_group(proc)
        return f"命令执行超时（{int(SHELL_TIMEOUT_S)}秒）"
    except asyncio.CancelledError:
        if proc is not None:
            await _terminate_proc_group(proc)
        raise
    except Exception as e:
        if proc is not None and proc.returncode is None:
            await _terminate_proc_group(proc)
        return f"执行失败: {e}"
