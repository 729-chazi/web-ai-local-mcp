"""Isolated local secrets injection and automatic output redaction.

Inspired by Claude Code's Network Secrets model:
- Users can place API keys / CLI tokens in `.env.secrets` (ignored by Git, 0600 recommended)
  or specify a custom path via `LOCAL_MCP_SECRETS_FILE`.
- Secrets are injected ONLY into local command subprocess environments (`run_command`,
  `start_background_command`) while blocking dangerous system/loader variables.
- Direct reads, searches, or writes of `.env.secrets` / `.mcp_secret` (including case
  variants and hard links) are blocked across all file and skill tools.
- Configured secret values (plus `.mcp_secret`) appearing in tool outputs or activity logs
  are replaced in a single pass with `[REDACTED:<KEY>]`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import sys
import threading
import urllib.parse
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_SECRETS_FILE = _BASE_DIR / ".env.secrets"
_MCP_SECRET_FILE = _BASE_DIR / ".mcp_secret"
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MIN_REDACT_LEN = 6

_BLOCKED_SECRET_ENV_KEYS = {
    "PATH",
    "HOME",
    "SHELL",
    "USER",
    "IFS",
    "ZDOTDIR",
    "ENV",
    "BASH_ENV",
    "PROMPT_COMMAND",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "NODE_OPTIONS",
    "RUBYOPT",
    "PERL5OPT",
    "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    "MCP_SECRET",
    "LOCAL_MCP_SECRETS_FILE",
}
_BLOCKED_SECRET_ENV_PREFIXES = ("DYLD_", "LD_")

_LOCK = threading.Lock()
_CACHED_PATH: Path | None = None
_CACHED_SIG: tuple[int, int, int] | None = None
_CACHED_MCP_SIG: tuple[int, int, int, str, str] | None = None
_CACHED_SECRETS: dict[str, str] = {}
_CACHED_REGEX: re.Pattern[str] | None = None
_CACHED_LOOKUP: dict[str, str] = {}
_RUNTIME_MCP_SECRET: str = ""

_REDACTED_MARKER_RE = re.compile(r"\[REDACTED(?::[A-Za-z0-9_]+)?\]?")
REDACTED_WRITE_ERROR = (
    "安全拦截：拒绝写入新增的 [REDACTED 脱敏占位符，防止将脱敏输出回写覆盖真实密钥或配置。"
)


def register_runtime_mcp_secret(secret: str) -> None:
    """Register the active runtime /mcp/<secret> value so redact_secrets() always masks it."""
    global _RUNTIME_MCP_SECRET
    cleaned = str(secret or "").strip()
    with _LOCK:
        _RUNTIME_MCP_SECRET = cleaned


def has_new_redacted_placeholder(new_text: str, old_text: str = "") -> bool:
    """Return True if new_text introduces more `[REDACTED` placeholder tokens than old_text."""
    if not new_text:
        return False
    new_cnt = len(_REDACTED_MARKER_RE.findall(new_text))
    if new_cnt == 0:
        return False
    old_cnt = len(_REDACTED_MARKER_RE.findall(old_text)) if old_text else 0
    return new_cnt > old_cnt


def get_secrets_file_path() -> Path:
    raw = os.environ.get("LOCAL_MCP_SECRETS_FILE", "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return _DEFAULT_SECRETS_FILE


def _norm_compare_path(p: Path) -> str:
    s = os.path.normcase(os.path.normpath(str(p)))
    if sys.platform == "darwin":
        return s.lower()
    return s


def get_extra_protected_dirs() -> list[str]:
    """Parse optional colon-separated LOCAL_MCP_EXTRA_PROTECTED_DIRS into deduplicated real paths.

    Shared by both Python file tools (`is_protected_secret_file`) and macOS Seatbelt (`sandbox_mac`).
    Logs a stderr warning when an entry is skipped or looks misconfigured (e.g., comma-separated or relative).
    """
    raw = os.environ.get("LOCAL_MCP_EXTRA_PROTECTED_DIRS", "").strip()
    if not raw:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for seg in raw.split(os.pathsep):
        cleaned = seg.strip()
        if not cleaned:
            continue
        if "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
            print("[secrets_guard] 警告：LOCAL_MCP_EXTRA_PROTECTED_DIRS 包含控制字符，已跳过该项。", file=sys.stderr)
            continue
        if "," in cleaned or (os.pathsep != ";" and ";" in cleaned):
            print(
                f"[secrets_guard] 警告：LOCAL_MCP_EXTRA_PROTECTED_DIRS 项包含逗号/分号（请使用 `{os.pathsep}` 分隔）：{cleaned}",
                file=sys.stderr,
            )
        expanded = os.path.expanduser(cleaned)
        if not os.path.isabs(expanded):
            print(
                f"[secrets_guard] 警告：LOCAL_MCP_EXTRA_PROTECTED_DIRS 仅接受绝对路径，已跳过相对路径：{cleaned}",
                file=sys.stderr,
            )
            continue
        for cand in (os.path.normpath(expanded), os.path.realpath(expanded)):
            if cand and cand != "/" and cand not in seen:
                seen.add(cand)
                result.append(cand)
    return result


def _is_within_dir(target_norm: str, dir_norm: str) -> bool:
    if not dir_norm:
        return False
    if target_norm == dir_norm:
        return True
    prefix = dir_norm if dir_norm.endswith(os.sep) else (dir_norm + os.sep)
    return target_norm.startswith(prefix)


def is_protected_secret_file(target: Path) -> bool:
    """Block direct reads/searches/writes of `.env.secrets`, `.mcp_secret`, `web_fallback_cookies.json`, and `LOCAL_MCP_EXTRA_PROTECTED_DIRS`."""
    _PROTECTED_NAMES = {".env.secrets", ".mcp_secret", "web_fallback_cookies.json"}
    if target.name.lower() in _PROTECTED_NAMES:
        return True
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    if resolved.name.lower() in _PROTECTED_NAMES:
        return True

    target_norms = {_norm_compare_path(target), _norm_compare_path(resolved)}
    for extra_dir in get_extra_protected_dirs():
        extra_norm = _norm_compare_path(Path(extra_dir))
        if any(_is_within_dir(tn, extra_norm) for tn in target_norms):
            return True

    protected_paths = [
        _MCP_SECRET_FILE,
        _DEFAULT_SECRETS_FILE,
        get_secrets_file_path(),
        Path.home() / ".gemini-local-mcp" / "web_fallback_cookies.json",
    ]
    target_norm = _norm_compare_path(resolved)
    for p in protected_paths:
        try:
            if resolved.exists() and p.exists() and os.path.samefile(resolved, p):
                return True
        except OSError:
            pass
        try:
            p_res = p.resolve()
        except OSError:
            p_res = p
        if target_norm == _norm_compare_path(p_res):
            return True
    return False


def _read_regular_file_nofollow(path: Path, max_bytes: int = 256 * 1024) -> tuple[str | None, tuple[int, int, int] | None]:
    """Read a regular non-symlink file in one open() call; returns (text, (mtime_ns, size, ino))."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, None
    except OSError:
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            fd = -1
            return None, None
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        f = os.fdopen(fd, "rb")
        fd = -1
        with f:
            raw = f.read(max_bytes)
        return raw.decode("utf-8", errors="replace"), sig
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _parse_env_secrets_text(text: str) -> dict[str, str]:
    secrets_map: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.match(key):
            continue
        upper_key = key.upper()
        if upper_key in _BLOCKED_SECRET_ENV_KEYS or any(
            upper_key.startswith(pref) for pref in _BLOCKED_SECRET_ENV_PREFIXES
        ):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        if val:
            secrets_map[key] = val
    return secrets_map


def _build_redactor(
    secrets_map: dict[str, str],
    mcp_secrets: str | list[str],
) -> tuple[re.Pattern[str] | None, dict[str, str]]:
    lookup: dict[str, str] = {}
    all_items: list[tuple[str, str]] = list(secrets_map.items())
    mcp_list = [mcp_secrets] if isinstance(mcp_secrets, str) else list(mcp_secrets)
    seen_mcp: set[str] = set()
    for ms in mcp_list:
        ms_clean = str(ms or "").strip()
        if ms_clean and len(ms_clean) >= _MIN_REDACT_LEN and ms_clean not in seen_mcp:
            seen_mcp.add(ms_clean)
            all_items.append(("MCP_SECRET", ms_clean))

    for key, val in sorted(all_items, key=lambda kv: len(kv[1]), reverse=True):
        if len(val) < _MIN_REDACT_LEN:
            continue
        tag = f"[REDACTED:{key}]"
        variants = [val]
        quoted = urllib.parse.quote(val, safe="")
        if quoted != val:
            variants.append(quoted)
        quoted_plus = urllib.parse.quote_plus(val)
        if quoted_plus not in variants:
            variants.append(quoted_plus)
        b64 = base64.b64encode(val.encode("utf-8")).decode("ascii")
        if b64 not in variants:
            variants.append(b64)
        js_esc = json.dumps(val, ensure_ascii=False)[1:-1]
        if js_esc not in variants:
            variants.append(js_esc)

        for v in variants:
            if len(v) >= _MIN_REDACT_LEN and v not in lookup:
                lookup[v] = tag

    if not lookup:
        return None, {}
    ordered = sorted(lookup.keys(), key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(k) for k in ordered))
    return pattern, lookup


def _stat_sig_nofollow(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _refresh_cache_locked() -> None:
    global _CACHED_PATH, _CACHED_SIG, _CACHED_MCP_SIG, _CACHED_SECRETS, _CACHED_REGEX, _CACHED_LOOKUP
    path = get_secrets_file_path()
    sig = _stat_sig_nofollow(path)
    env_mcp = os.environ.get("MCP_SECRET", "").strip()
    mcp_file_sig = _stat_sig_nofollow(_MCP_SECRET_FILE)
    runtime_mcp = _RUNTIME_MCP_SECRET
    mcp_sig = (*(mcp_file_sig or (-1, -1, -1)), env_mcp, runtime_mcp)

    if _CACHED_PATH == path and _CACHED_SIG == sig and _CACHED_MCP_SIG == mcp_sig:
        return

    new_secrets: dict[str, str] = {}
    if sig is not None:
        try:
            text, real_sig = _read_regular_file_nofollow(path)
            if text is not None:
                new_secrets = _parse_env_secrets_text(text)
                sig = real_sig
        except OSError:
            # Preserve existing cache on transient read error
            return

    mcp_secret_vals: list[str] = []
    if env_mcp:
        mcp_secret_vals.append(env_mcp)
    if runtime_mcp and runtime_mcp not in mcp_secret_vals:
        mcp_secret_vals.append(runtime_mcp)
    if mcp_file_sig is not None:
        try:
            mtxt, _ = _read_regular_file_nofollow(_MCP_SECRET_FILE, max_bytes=4096)
            if mtxt:
                f_secret = mtxt.strip()
                if f_secret and f_secret not in mcp_secret_vals:
                    mcp_secret_vals.append(f_secret)
        except OSError:
            pass

    regex, lookup = _build_redactor(new_secrets, mcp_secret_vals)
    _CACHED_PATH = path
    _CACHED_SIG = sig
    _CACHED_MCP_SIG = mcp_sig
    _CACHED_SECRETS = new_secrets
    _CACHED_REGEX = regex
    _CACHED_LOOKUP = lookup


def get_secret_env() -> dict[str, str]:
    """Return a copy of isolated secrets to inject into command subprocesses."""
    with _LOCK:
        _refresh_cache_locked()
        return dict(_CACHED_SECRETS)


def redact_secrets(text: str) -> str:
    """Replace any configured secret values (plus MCP_SECRET) in a single regex pass."""
    if not text:
        return text
    with _LOCK:
        _refresh_cache_locked()
        pattern = _CACHED_REGEX
        lookup = _CACHED_LOOKUP
    if pattern is None:
        return text
    return pattern.sub(lambda m: lookup[m.group(0)], text)
