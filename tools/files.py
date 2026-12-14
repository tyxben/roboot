"""Generic file read / write / edit tools.

Lets the agent work with files directly instead of routing everything through
`shell` (where `cat` truncates at 4000 chars and `echo > file` trips the
danger gate). read_file paginates by line; write_file / edit_file are
declared side_effect="write" and gated in confirm mode (tool_guard lists them
in its always-confirm set).

Security — these tools bypass `shell`, so they enforce their OWN path policy:
  * Roboot's at-rest secrets are NEVER readable or writable here (config.yaml,
    .identity, .auth, the chat/reminder DBs, .faces, .voice_prefs, the
    allowlist). Reading config.yaml would leak API keys into the transcript;
    writing the identity key would brick pairing.
  * soul.md is readable but NOT writable here — self-modification must keep
    going through the soul_review gate (tools/soul.py), not this raw writer.
  * Common OS credential/system paths (~/.ssh, ~/.aws, ~/.gnupg, /etc, ...)
    are refused for both read and write.
The deny check runs on the *resolved* absolute path, so `../` games and
symlink-free relative paths can't dodge it. This is defense-in-depth that
holds even when ROBOOT_TOOL_APPROVAL=off.
"""

import asyncio
import os
import tempfile
from pathlib import Path

import arcana

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOME = Path.home()

MAX_READ_BYTES = 200_000  # hard cap on bytes pulled off disk per read
MAX_RETURN_CHARS = 20_000  # cap on what we hand back to the model
DEFAULT_LINE_LIMIT = 400


# Repo-relative paths that are secret at rest — never read or write.
_SECRET_REPO_PATHS = {
    "config.yaml",
    ".env",
    ".env.local",
    ".git",
    "certs",
    ".identity",
    ".auth",
    ".faces",
    ".voice_prefs",
    ".chat_history.db",
    ".reminders.db",
    ".todos.db",
    ".tool_audit",
    ".soul",
    ".upgrade_pending",
}
# Repo-relative paths writable=NO, readable=YES (self-mod must use soul tools).
_READONLY_REPO_PATHS = {"soul.md"}

# Absolute path fragments refused for both read and write (OS secrets/system).
_DENY_FRAGMENTS = (
    "/.ssh/",
    "/.aws/",
    "/.gnupg/",
    "/.kube/",
    "/.config/gcloud/",
    "/.config/gh/",
    "/.claude/",
    "/.netrc/",
    "/.npmrc/",
    "/library/launchagents/",
    "/library/launchdaemons/",
)
# Both symlink forms of each — macOS resolves /var -> /private/var, /etc ->
# /private/etc — so list both to avoid the policy silently no-op'ing.
_DENY_PREFIXES = (
    "/etc/",
    "/private/etc/",
    "/var/db/",
    "/private/var/db/",
)
# ~/.roboot/tool_allowlist.json — editing the allowlist must not be agent-driven.
_DENY_ABS = {str((_HOME / ".roboot").resolve())}

# Casefolded forms — the default macOS boot volume is case-INSENSITIVE but
# Path.resolve() is case-PRESERVING, so a bare string compare would let
# `Config.yaml` / `Soul.md` / `.Identity/` slip past the policy and hit the
# real (lower-case) files. Every comparison below is done casefolded.
_SECRET_REPO_PATHS_CF = {x.casefold() for x in _SECRET_REPO_PATHS}
_READONLY_REPO_PATHS_CF = {x.casefold() for x in _READONLY_REPO_PATHS}
# Stems whose -wal/-shm/-journal sidecars must also be denied (sqlite DBs).
_SECRET_DB_STEMS = (".chat_history.db", ".reminders.db", ".todos.db")


def _resolved(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = (_REPO_ROOT / p)
    # resolve() collapses .. and symlinks; strict=False so missing write
    # targets still resolve to an absolute path we can vet.
    return p.resolve()


def _repo_top(p: Path) -> str | None:
    """First path component of `p` relative to the repo root, matched
    case-insensitively (so `/Users/.../Roboot/Config.yaml` still maps in).
    Returns the component in its original case, or None if `p` isn't under
    the repo. Every entry in the repo deny/read-only sets is a top-level
    name, so the first component is all we need to compare."""
    root_parts = [x.casefold() for x in _REPO_ROOT.parts]
    p_parts = list(p.parts)
    if len(p_parts) <= len(root_parts):
        return None
    if [x.casefold() for x in p_parts[: len(root_parts)]] != root_parts:
        return None
    return p_parts[len(root_parts)]


def _deny_reason(path: str, *, for_write: bool) -> str | None:
    """Return a refusal reason if the path is off-limits, else None.

    All matching is casefolded so a case-variant path on a case-insensitive
    volume (the macOS default) can't reach a protected lower-case file.
    """
    p = _resolved(path)
    s_cf = (str(p) + "/").casefold()

    for frag in _DENY_FRAGMENTS:
        if frag.casefold() in s_cf:
            return f"拒绝访问凭据目录：{path}"
    for pre in _DENY_PREFIXES:
        if s_cf.startswith(pre.casefold()):
            return f"拒绝访问系统目录：{path}"
    for deny in _DENY_ABS:
        d = (deny + os.sep).casefold()
        if s_cf == d or s_cf.startswith(d):
            return f"拒绝访问受保护路径：{path}"

    top = _repo_top(p)
    if top is not None:
        top_cf = top.casefold()
        if top_cf in _SECRET_REPO_PATHS_CF:
            return f"拒绝访问 Roboot 机密文件：{top}"
        # Also catch the WAL/SHM/journal sidecars of the secret DBs
        # (.chat_history.db-wal, .todos.db-shm, …) — write_file to one of those
        # would corrupt the live DB; the .db entry alone wouldn't match them.
        if any(top_cf.startswith(stem) for stem in _SECRET_DB_STEMS):
            return f"拒绝访问 Roboot 机密文件：{top}"
        if for_write and top_cf in _READONLY_REPO_PATHS_CF:
            return "soul.md 不能直接写入——请用 update_self / remember_user / add_note（会走审核门）"
    return None


def _read_bounded_utf8(p: Path) -> tuple[str | None, int, bool]:
    """Stream at most MAX_READ_BYTES (+1 sentinel) without loading huge files
    into RAM, and trim any partial UTF-8 sequence split at the byte boundary."""
    with open(p, "rb") as f:
        chunk = f.read(MAX_READ_BYTES + 1)
    truncated = len(chunk) > MAX_READ_BYTES
    raw = chunk[:MAX_READ_BYTES]
    if truncated:
        # Back off at most 3 bytes if the cut bisected a multi-byte UTF-8 char.
        for trim in range(4):
            candidate = raw[:-trim] if trim else raw
            try:
                return candidate.decode("utf-8"), len(candidate), True
            except UnicodeDecodeError:
                continue
        return None, len(raw), True
    try:
        return raw.decode("utf-8"), len(raw), False
    except UnicodeDecodeError:
        return None, len(raw), False


def _atomic_write_text(p: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".roboot_tmp_", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_name, p)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@arcana.tool(
    when_to_use=(
        "当用户要你查看某个文件的内容时（比单纯用 shell 的 cat 更好：可分页、"
        "不会在 4000 字处被截断）。大文件用 offset/limit 翻页。"
    ),
    what_to_expect="文件指定行范围的文本，带行号和范围信息",
    failure_meaning="文件不存在、无权限、是机密文件、或不是文本文件",
    side_effect="read",
)
async def read_file(path: str, offset: int = 0, limit: int = DEFAULT_LINE_LIMIT) -> str:
    """读取一个文本文件（按行分页）。offset 从 0 起，limit 为最多读取的行数。"""
    deny = _deny_reason(path, for_write=False)
    if deny:
        return deny
    p = _resolved(path)
    if not p.exists():
        return f"文件不存在：{path}"
    if not p.is_file():
        return f"不是文件：{path}"
    try:
        text, nbytes, _truncated = await asyncio.to_thread(_read_bounded_utf8, p)
    except Exception as e:
        return f"读取失败：{e}"
    if text is None:
        return f"不是 UTF-8 文本文件（{nbytes} 字节），无法显示：{path}"
    lines = text.splitlines()
    total = len(lines)
    if offset < 0:
        offset = 0
    if limit <= 0:
        limit = DEFAULT_LINE_LIMIT
    window = lines[offset : offset + limit]
    numbered = "\n".join(f"{offset + i + 1}\t{ln}" for i, ln in enumerate(window))
    if len(numbered) > MAX_RETURN_CHARS:
        numbered = numbered[:MAX_RETURN_CHARS] + "\n…(本次输出已截断，请用 offset 继续)"
    end = offset + len(window)
    header = f"[{path}] 第 {offset + 1}-{end} 行 / 共 {total} 行"
    more = f"\n（还有 {total - end} 行，用 offset={end} 继续）" if end < total else ""
    return f"{header}\n{numbered}{more}"


@arcana.tool(
    when_to_use="当用户要你新建文件或完全覆盖一个文件的内容时",
    what_to_expect="写入成功的确认（路径和字节数）",
    failure_meaning="路径受保护、目录不存在或无权限",
    side_effect="write",
)
async def write_file(path: str, content: str) -> str:
    """写入（覆盖）一个文本文件。父目录必须已存在。"""
    deny = _deny_reason(path, for_write=True)
    if deny:
        return deny
    p = _resolved(path)
    if not p.parent.exists():
        return f"父目录不存在：{p.parent}"
    try:
        await asyncio.to_thread(_atomic_write_text, p, content)
    except Exception as e:
        return f"写入失败：{e}"
    return f"已写入 {path}（{len(content.encode('utf-8'))} 字节）"


@arcana.tool(
    when_to_use=(
        "当用户要你修改文件里的某段文本时（把 old_string 替换成 new_string）。"
        "old_string 必须在文件中唯一出现，否则会拒绝以防误改。"
    ),
    what_to_expect="替换成功的确认",
    failure_meaning="路径受保护、old_string 未找到或不唯一",
    side_effect="write",
)
async def edit_file(path: str, old_string: str, new_string: str) -> str:
    """把文件中唯一出现的 old_string 替换为 new_string。"""
    deny = _deny_reason(path, for_write=True)
    if deny:
        return deny
    p = _resolved(path)
    if not p.exists() or not p.is_file():
        return f"文件不存在：{path}"
    if not old_string:
        return "old_string 不能为空"
    try:
        text = await asyncio.to_thread(p.read_text, encoding="utf-8")
    except Exception as e:
        return f"读取失败：{e}"
    count = text.count(old_string)
    if count == 0:
        return "未找到 old_string，未修改"
    if count > 1:
        return f"old_string 出现了 {count} 次（必须唯一），未修改——请加上更多上下文"
    try:
        await asyncio.to_thread(
            _atomic_write_text, p, text.replace(old_string, new_string, 1)
        )
    except Exception as e:
        return f"写入失败：{e}"
    return f"已修改 {path}（替换 1 处）"
