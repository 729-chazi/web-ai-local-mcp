"""macOS native Seatbelt (sandbox-exec) wrapper for run_command / start_background_command.

Supports two opt-in Seatbelt profiles (selected via MCP_MAC_SANDBOX_MODE):
- ``denylist`` (default): allows standard developer tools while kernel-blocking writes and
  hardlinks to sensitive locations (~/.ssh, ~/.gnupg, ~/.aws, ~/.kube, ~/.docker,
  ~/.web-ai-local-mcp, shell RC files, system dirs, any .git/hooks and .git/config, and
  LOCAL_MCP_EXTRA_PROTECTED_DIRS).
- ``workspace``: default-deny ALL filesystem writes/hardlinks, allowing writes ONLY inside the
  target workspace directory, standard temp/device paths, and optional
  MCP_MAC_SANDBOX_EXTRA_WRITE_DIRS — while still kernel-blocking sensitive targets and
  .git/hooks + .git/config even inside the workspace.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import stat
import sys
import threading
from typing import Any

_SANDBOX_EXEC_BIN = "/usr/bin/sandbox-exec"
_CONFIG_DIR = Path.home() / ".web-ai-local-mcp"
_CONFIG_FILE = _CONFIG_DIR / "sandbox_config.json"
_MAX_CONFIG_BYTES = 16 * 1024

_LOCK = threading.Lock()
_ENABLED: bool = False
_LOADED: bool = False


def is_sandbox_supported() -> bool:
    return sys.platform == "darwin" and os.path.isfile(_SANDBOX_EXEC_BIN) and os.access(_SANDBOX_EXEC_BIN, os.X_OK)


def get_sandbox_mode() -> str:
    raw = os.environ.get("MCP_MAC_SANDBOX_MODE", "").strip().lower()
    if raw == "workspace":
        return "workspace"
    return "denylist"


def _escape_sbpl_literal(path_str: str) -> str:
    """Escape a filesystem path for a Seatbelt Scheme double-quoted string literal."""
    if "\x00" in path_str or "\n" in path_str or "\r" in path_str:
        raise ValueError(f"Unsafe control character in sandbox path: {path_str!r}")
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def _parse_extra_protected_dirs() -> list[str]:
    """Delegate to shared secrets_guard.get_extra_protected_dirs() so Seatbelt & file tools stay in sync."""
    from secrets_guard import get_extra_protected_dirs

    return get_extra_protected_dirs()


def _parse_extra_write_dirs() -> list[str]:
    raw = os.environ.get("MCP_MAC_SANDBOX_EXTRA_WRITE_DIRS", "").strip()
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in raw.split(":"):
        p = part.strip()
        if not p:
            continue
        expanded = os.path.expanduser(p)
        for cand in (expanded, os.path.realpath(expanded)):
            if cand and cand != "/" and cand not in seen:
                seen.add(cand)
                out.append(cand)
    return out


def _collect_sensitive_deny_clauses() -> list[str]:
    home = Path.home()
    try:
        home_real = home.resolve()
    except OSError:
        home_real = home

    subpath_denies: list[str] = [
        "/System",
        "/Library",
        "/usr",
        "/bin",
        "/sbin",
        "/etc",
        "/private/etc",
    ]
    home_subpaths = [
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".docker",
        ".web-ai-local-mcp",
    ]
    home_literals = [
        ".zshrc",
        ".zprofile",
        ".zshenv",
        ".bashrc",
        ".bash_profile",
        ".profile",
    ]

    homes = [str(home)]
    if str(home_real) != str(home):
        homes.append(str(home_real))

    for h in homes:
        for rel in home_subpaths:
            subpath_denies.append(os.path.join(h, rel))

    for extra in _parse_extra_protected_dirs():
        subpath_denies.append(extra)

    literal_denies: list[str] = []
    for h in homes:
        for rel in home_literals:
            literal_denies.append(os.path.join(h, rel))

    # Case-insensitive POSIX ERE for APFS: block .git/hooks and .git/config
    git_regex = r'/\.[gG][iI][tT]/([hH][oO][oO][kK][sS]|[cC][oO][nN][fF][iI][gG])(/|$)'

    target_clauses: list[str] = []
    for sp in subpath_denies:
        target_clauses.append(f'  (subpath "{_escape_sbpl_literal(sp)}")')
    for lit in literal_denies:
        target_clauses.append(f'  (literal "{_escape_sbpl_literal(lit)}")')
    target_clauses.append(f'  (regex #"{git_regex}")')
    return target_clauses


def build_seatbelt_profile(*, mode: str | None = None, workspace_dir: str | None = None) -> str:
    """Build a deterministic macOS Seatbelt profile protecting sensitive paths from writes & hardlinks."""
    eff_mode = (mode or get_sandbox_mode()).strip().lower()
    deny_clauses = _collect_sensitive_deny_clauses()

    if eff_mode != "workspace":
        lines = [
            "(version 1)",
            "(allow default)",
            "(deny file-write* file-link",
            *deny_clauses,
            ")",
        ]
        return "\n".join(lines)

    raw_ws = str(workspace_dir or "").strip()
    if not raw_ws:
        raise ValueError("workspace_dir is required in workspace sandbox mode")
    ws_expanded = os.path.abspath(os.path.expanduser(raw_ws))
    ws_real = os.path.realpath(ws_expanded)
    if ws_expanded == "/" or ws_real == "/":
        raise ValueError("Refusing to allow writes to filesystem root '/' in workspace sandbox mode")

    allow_subpaths: list[str] = []
    seen_sp: set[str] = set()
    candidates = [
        ws_expanded,
        ws_real,
        "/tmp",
        "/private/tmp",
        "/var/folders",
        "/private/var/folders",
    ]
    tmpdir = os.environ.get("TMPDIR", "").strip()
    if tmpdir:
        td_abs = os.path.abspath(tmpdir)
        candidates.extend([td_abs, os.path.realpath(td_abs)])
    candidates.extend(_parse_extra_write_dirs())

    for cand in candidates:
        if cand and cand != "/" and cand not in seen_sp:
            seen_sp.add(cand)
            allow_subpaths.append(cand)

    allow_literals = [
        "/dev/null",
        "/dev/tty",
        "/dev/ptmx",
        "/dev/dtracehelper",
        "/dev/stdout",
        "/dev/stderr",
    ]

    allow_clauses = [f'  (subpath "{_escape_sbpl_literal(sp)}")' for sp in allow_subpaths]
    allow_clauses.extend(f'  (literal "{_escape_sbpl_literal(lit)}")' for lit in allow_literals)

    # Seatbelt applies last-match-wins: default-deny writes -> allow workspace/temp -> deny sensitive targets last.
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write* file-link)",
        "(allow file-write* file-link",
        *allow_clauses,
        ")",
        "(deny file-write* file-link",
        *deny_clauses,
        ")",
    ]
    return "\n".join(lines)


def _read_config_safe() -> dict[str, Any] | None:
    """Read sandbox_config.json safely via dir_fd + O_NOFOLLOW + O_NONBLOCK + S_ISREG + size cap."""
    try:
        dir_fd = os.open(str(_CONFIG_DIR), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(_CONFIG_FILE.name, flags, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_CONFIG_BYTES:
                    return None
                f = os.fdopen(fd, "rb")
                fd = -1
                with f:
                    raw = f.read(_MAX_CONFIG_BYTES + 1)
                if len(raw) > _MAX_CONFIG_BYTES:
                    return None
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(dir_fd)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _load_config_locked() -> None:
    global _ENABLED, _LOADED
    if _LOADED:
        return
    _LOADED = True
    env_val = os.environ.get("MCP_MAC_SANDBOX", "").strip().lower()
    if env_val in ("1", "true", "yes", "on"):
        _ENABLED = True
        return
    if env_val in ("0", "false", "no", "off"):
        _ENABLED = False
        return
    data = _read_config_safe()
    if data is not None and isinstance(data.get("enabled"), bool):
        _ENABLED = data["enabled"]


def _save_config_locked(enabled: bool) -> None:
    try:
        _CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = _CONFIG_DIR / f".sandbox_config.tmp.{secrets.token_hex(4)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            f = os.fdopen(fd, "w", encoding="utf-8")
            fd = -1
            with f:
                json.dump({"enabled": bool(enabled)}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, _CONFIG_FILE)
        except Exception:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError:
        pass


def is_sandbox_enabled() -> bool:
    if not is_sandbox_supported():
        return False
    with _LOCK:
        _load_config_locked()
        return _ENABLED


def set_sandbox_enabled(enabled: bool) -> dict[str, Any]:
    global _ENABLED, _LOADED
    supported = is_sandbox_supported()
    want = bool(enabled) and supported
    with _LOCK:
        _LOADED = True
        _ENABLED = want
        _save_config_locked(want)
    return get_sandbox_status()


def get_sandbox_status() -> dict[str, Any]:
    supported = is_sandbox_supported()
    with _LOCK:
        _load_config_locked()
        active = bool(_ENABLED and supported)
    mode = get_sandbox_mode()
    extra_dirs = _parse_extra_protected_dirs()
    targets = [
        "~/.ssh / ~/.gnupg / ~/.aws / ~/.kube / ~/.docker",
        "~/.zshrc / ~/.zprofile / ~/.zshenv / ~/.bashrc / ~/.profile",
        "任意仓库的 .git/hooks 与 .git/config（含大小写变体与硬链接防护）",
        "/System / /Library / /usr / /bin / /sbin / /etc",
        "~/.web-ai-local-mcp",
    ]
    if mode == "workspace":
        targets.insert(0, "工作区白名单模式（仅允许写入当前工作区与系统临时目录，其余路径内核拒绝）")
    if extra_dirs:
        targets.append("自定义保护目录（LOCAL_MCP_EXTRA_PROTECTED_DIRS）")
    return {
        "supported": supported,
        "enabled": active,
        "mode": mode,
        "protected_targets": targets,
    }


def wrap_command_argv(argv: list[str], *, workspace_dir: str | None = None) -> list[str]:
    """Wrap command argv with macOS sandbox-exec when Seatbelt sandbox is enabled (fail-closed)."""
    if not argv or not is_sandbox_enabled():
        return argv
    # Fail-closed: never silently fall back to unsandboxed execution if profile construction fails
    mode = get_sandbox_mode()
    ws = workspace_dir or (os.getcwd() if mode == "workspace" else None)
    profile = build_seatbelt_profile(mode=mode, workspace_dir=ws)
    return [_SANDBOX_EXEC_BIN, "-p", profile, "--", *argv]
