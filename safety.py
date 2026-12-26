"""Command safety validation and workspace configuration for web-ai-local-mcp."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
from pathlib import Path

try:
    from secrets_guard import redact_secrets as _redact_secrets
except Exception:  # pragma: no cover - 仅在独立单测缺失依赖模块时兜底
    def _redact_secrets(text: str) -> str:
        return text

HOME_DIR = Path.home().resolve()
_WORKSPACE_LOCK = threading.RLock()


@dataclass(frozen=True)
class WorkspaceProtectionSnapshot:
    workspace: Path
    protected_roots: frozenset[str]
    sensitive_rm_cwd: frozenset[Path]
    protected_roots_lower: frozenset[str]


def _resolve_default_workspace() -> Path:
    env_ws = (
        os.environ.get("LOCAL_MCP_WORKSPACE", "").strip()
        or os.environ.get("GEMINI_MCP_WORKSPACE", "").strip()
    )
    if env_ws:
        return Path(os.path.expanduser(env_ws)).resolve()
    return Path.cwd().resolve()


DEFAULT_WORKSPACE = _resolve_default_workspace()
if not os.environ.get("LOCAL_MCP_WORKSPACE", "").strip():
    os.environ["LOCAL_MCP_WORKSPACE"] = str(DEFAULT_WORKSPACE)


def _build_protected_roots(workspace: Path | None = None) -> tuple[set[str], set[Path]]:
    ws = workspace if workspace is not None else DEFAULT_WORKSPACE
    roots: set[str] = {
        "/",
        "/*",
        "~",
        "~/*",
        "$HOME",
        "$HOME/*",
        "${HOME}",
        "${HOME}/*",
        str(HOME_DIR),
        f"{HOME_DIR}/*",
        "/Users",
        "/Users/*",
        "/Volumes",
        "/Volumes/*",
        str(ws),
        f"{ws}/*",
        "/System",
        "/Applications",
        "/Library",
        "/usr",
        "/bin",
        "/sbin",
        "/etc",
        "/private/etc",
        "/var",
        "/private/var",
        "/private",
    }
    sensitive_cwd: set[Path] = {
        Path("/"),
        HOME_DIR,
        Path("/Users"),
        Path("/Volumes"),
        ws,
    }
    parts = ws.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        vol_root = Path("/Volumes") / parts[2]
        roots.add(str(vol_root))
        roots.add(f"{vol_root}/*")
        sensitive_cwd.add(vol_root)
    return roots, sensitive_cwd


def _build_workspace_snapshot(workspace: Path) -> WorkspaceProtectionSnapshot:
    roots, sensitive = _build_protected_roots(workspace)
    return WorkspaceProtectionSnapshot(
        workspace=workspace,
        protected_roots=frozenset(roots),
        sensitive_rm_cwd=frozenset(sensitive),
        protected_roots_lower=frozenset(r.lower() for r in roots),
    )


_WORKSPACE_SNAPSHOT = _build_workspace_snapshot(DEFAULT_WORKSPACE)
PROTECTED_ROOTS: set[str] = set(_WORKSPACE_SNAPSHOT.protected_roots)
SENSITIVE_RM_CWD: set[Path] = set(_WORKSPACE_SNAPSHOT.sensitive_rm_cwd)
_PROTECTED_ROOTS_LOWER: set[str] = set(_WORKSPACE_SNAPSHOT.protected_roots_lower)


def get_workspace_protection_snapshot() -> WorkspaceProtectionSnapshot:
    """Return an immutable snapshot of the active workspace and its protected roots."""
    return _WORKSPACE_SNAPSHOT


def get_default_workspace() -> Path:
    """Return the active default workspace directory (thread-safe across hot switches)."""
    return _WORKSPACE_SNAPSHOT.workspace


def set_default_workspace(new_workspace: Path | str) -> tuple[Path, Path]:
    """Hot-switch the active default workspace and atomically publish a new protection snapshot."""
    global DEFAULT_WORKSPACE, PROTECTED_ROOTS, SENSITIVE_RM_CWD, _PROTECTED_ROOTS_LOWER, _WORKSPACE_SNAPSHOT
    raw_str = str(new_workspace)
    if not raw_str.strip():
        raise ValueError("Workspace path must not be empty.")
    if "\x00" in raw_str:
        raise ValueError("Workspace path must not contain NUL bytes.")
    resolved = Path(os.path.expanduser(raw_str)).resolve()
    if resolved == Path(resolved.anchor) or str(resolved) == "/":
        raise ValueError("Refusing to set filesystem root as default workspace.")
    if not resolved.is_dir():
        raise ValueError(f"Workspace directory does not exist or is not a directory: {resolved}")
    new_snap = _build_workspace_snapshot(resolved)
    with _WORKSPACE_LOCK:
        old_ws = _WORKSPACE_SNAPSHOT.workspace
        _WORKSPACE_SNAPSHOT = new_snap
        DEFAULT_WORKSPACE = resolved
        PROTECTED_ROOTS = set(new_snap.protected_roots)
        SENSITIVE_RM_CWD = set(new_snap.sensitive_rm_cwd)
        _PROTECTED_ROOTS_LOWER = set(new_snap.protected_roots_lower)
        os.environ["LOCAL_MCP_WORKSPACE"] = str(resolved)
        return old_ws, resolved

BLOCKED_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?:^|[;&|(\n`]\s*)(?:(?:command|env|nohup)\s+)*(?:/[\w./-]*/)?\\?(?:sudo|doas)\b"),
        "不允许使用 sudo / doas 提权命令。",
    ),
    (
        re.compile(r"(?:^|[;&|(\n`]\s*)(?:(?:command|env|nohup)\s+)*(?:/[\w./-]*/)?\\?su(?:\s|$)"),
        "不允许使用 su 切换用户。",
    ),
    (
        re.compile(
            r"\bdiskutil\s+(?:erase\w*|partition\w*|apfs\s+delete\w*|zeroDisk|randomDisk)\b",
            re.IGNORECASE,
        ),
        "不允许执行磁盘抹除或分区破坏命令 (diskutil)。",
    ),
    (
        re.compile(r"\b(?:newfs_\w+|mkfs(?:\.\w+)?|fdisk|gpt)\b", re.IGNORECASE),
        "不允许执行文件系统格式化或分区表命令。",
    ),
    (
        re.compile(r"\bdd\b[^\n]*\bof=/dev/(?:r?disk\w*|sd\w*|nvme\w*)", re.IGNORECASE),
        "不允许向设备节点执行 dd 写入。",
    ),
    (
        re.compile(
            r"(?:^|[;&|(\n`]\s*)(?:(?:[a-z]:[/\\][^\s;&|]*)?(?:format(?:\.com)?\s+[^\n;&|]*[a-z]:|diskpart(?:\.exe)?\b|bcdedit(?:\.exe)?\b|cipher(?:\.exe)?\s+/w)|\b(?:Format-Volume|Clear-Disk)\b)",
            re.IGNORECASE,
        ),
        "不允许执行 Windows 磁盘格式化、分区或引导破坏命令。",
    ),
    (
        re.compile(r"\b(?:Stop-Computer|Restart-Computer)\b|\bshutdown(?:\.exe)?\s+/[srph]\b", re.IGNORECASE),
        "不允许执行 Windows 关机或重启命令。",
    ),
    (
        re.compile(
            r"\b(?:iwr|irm|curl|wget|Invoke-WebRequest|Invoke-RestMethod)\b[^\n;&|]*\|\s*(?:iex|Invoke-Expression)\b"
            r"|\b(?:iex|Invoke-Expression)\s*\([^\n;&|]*(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod|DownloadString)",
            re.IGNORECASE,
        ),
        "不允许从网络直接下载脚本并通过 PowerShell Invoke-Expression 执行。",
    ),
    (
        re.compile(r"\b(?:csrutil|nvram)\b"),
        "不允许修改系统安全策略或 NVRAM。",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;?\s*:"),
        "检测到 Fork 炸弹模式，已拦截。",
    ),
    (
        re.compile(
            r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:env\s+)?(?:sh|bash|zsh)\b",
            re.IGNORECASE,
        ),
        "不允许直接将远程下载脚本通过管道交给 shell 执行。",
    ),
    (
        re.compile(r"--no-preserve-root"),
        "不允许使用 --no-preserve-root。",
    ),
    (
        re.compile(
            r"\b(?:chmod|chown)\b[^\n]*\s-(?:[a-zA-Z]*R[a-zA-Z]*)\s+[^\n]*\s(?:/|/\*|~|\$HOME|/Users|/System|/Applications|/Library)\s*(?:$|[;&|])",
            re.IGNORECASE,
        ),
        "不允许对系统或用户根目录递归修改权限或所有权。",
    ),
    (
        re.compile(
            r"\bfind\b[^\n]*\s(?:/|/\*|~|\$HOME|\$\{HOME\}|/Users|/Volumes|/System|/Applications|/Library)(?=\s|$)[^\n]*\s-delete\b",
            re.IGNORECASE,
        ),
        "不允许对关键根目录使用 find -delete。",
    ),
    (
        re.compile(r"\bxargs\b[^\n]*\b(?:rm|srm|unlink)\b[^\n]*\s-(?:[a-zA-Z]*[rf][a-zA-Z]*)", re.IGNORECASE),
        "不允许通过 xargs 批量强制/递归删除。",
    ),
]


def _is_protected_root(candidate: str, snap: WorkspaceProtectionSnapshot | None = None) -> bool:
    active = snap if snap is not None else get_workspace_protection_snapshot()
    if sys.platform == "darwin":
        return candidate.lower() in active.protected_roots_lower
    return candidate in active.protected_roots


def _normalize_target_token(token: str, cwd: Path, snap: WorkspaceProtectionSnapshot | None = None) -> str:
    active = snap if snap is not None else get_workspace_protection_snapshot()
    cleaned = token.strip().strip("'\"")
    if _is_protected_root(cleaned, active):
        return cleaned
    # Strip trailing wildcard suffix (e.g. /Library/*, /etc/*) before checking protected roots
    stripped_glob = re.sub(r"/\*+$", "", cleaned)
    if stripped_glob and _is_protected_root(stripped_glob, active):
        return stripped_glob
    expanded = cleaned.replace("$HOME", str(HOME_DIR)).replace("${HOME}", str(HOME_DIR))
    if expanded.startswith("~"):
        expanded = str(HOME_DIR) + expanded[1:]
    if _is_protected_root(expanded, active):
        return expanded
    expanded_no_glob = re.sub(r"/\*+$", "", expanded)
    if expanded_no_glob and _is_protected_root(expanded_no_glob, active):
        return expanded_no_glob
    try:
        resolved = Path(expanded_no_glob or expanded)
        if not resolved.is_absolute():
            resolved = cwd / resolved
        resolved_str = str(resolved.resolve())
        if _is_protected_root(resolved_str, active):
            return resolved_str
    except Exception:
        pass
    return ""


def _split_top_level_segments(command: str) -> list[str]:
    """Split shell command on &&, ||, ;, |, newline outside quotes, also extracting $(...) / `...`."""
    segments: list[str] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    i = 0
    n = len(command)

    def _flush() -> None:
        if buf:
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()

    def _scan_cmd_sub(start_idx: int) -> tuple[str, int]:
        """Scan $(...) starting at '$', tracking single/double quotes and escapes inside."""
        depth = 1
        j = start_idx + 2
        sub_sq = False
        sub_dq = False
        while j < n and depth > 0:
            c = command[j]
            if sub_sq:
                if c == "'":
                    sub_sq = False
                j += 1
                continue
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if sub_dq:
                if c == '"':
                    sub_dq = False
                elif c == "$" and j + 1 < n and command[j + 1] == "(":
                    _, next_j = _scan_cmd_sub(j)
                    j = next_j
                    continue
                j += 1
                continue
            if c == "'":
                sub_sq = True
                j += 1
                continue
            if c == '"':
                sub_dq = True
                j += 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            j += 1
        inner = command[start_idx + 2 : j - 1] if depth == 0 else command[start_idx + 2 :]
        return inner, j

    while i < n:
        ch = command[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if in_dq:
            if ch == '"':
                in_dq = False
                buf.append(ch)
                i += 1
                continue
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                inner, j = _scan_cmd_sub(i)
                segments.extend(_split_top_level_segments(inner))
                buf.append(command[i:j])
                i = j
                continue
            if ch == "`":
                j = i + 1
                while j < n and command[j] != "`":
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    j += 1
                inner = command[i + 1 : j]
                segments.extend(_split_top_level_segments(inner))
                end_j = j + 1 if j < n else j
                buf.append(command[i:end_j])
                i = end_j
                continue
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_sq = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            inner, j = _scan_cmd_sub(i)
            segments.extend(_split_top_level_segments(inner))
            buf.append(command[i:j])
            i = j
            continue
        if ch in {"<", ">"} and i + 1 < n and command[i + 1] == "(":
            inner, j = _scan_cmd_sub(i)
            segments.extend(_split_top_level_segments(inner))
            buf.append(command[i:j])
            i = j
            continue
        if ch == "`":
            j = i + 1
            while j < n and command[j] != "`":
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                j += 1
            inner = command[i + 1 : j]
            segments.extend(_split_top_level_segments(inner))
            end_j = j + 1 if j < n else j
            buf.append(command[i:end_j])
            i = end_j
            continue
        if ch in {";", "\n"}:
            _flush()
            i += 1
            continue
        if ch == "|" and i + 1 < n and command[i + 1] == "|":
            _flush()
            i += 2
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            _flush()
            i += 2
            continue
        if ch == "|":
            _flush()
            i += 1
            continue
        buf.append(ch)
        i += 1
    _flush()
    return segments


_POWER_CMDS = {"shutdown", "reboot", "halt", "poweroff"}
_SYSTEMCTL_POWER_ACTIONS = {"poweroff", "reboot", "halt", "kexec"}
_SYSTEMCTL_VALUE_FLAGS = {"-H", "--host", "-M", "--machine", "--root", "-t", "--type", "--state", "-n", "--lines", "-o", "--output"}
_SHELL_INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh"}
_SHELL_LONG_VALUE_FLAGS = {"--rcfile", "--init-file"}
_REDIR_OP_ONLY_RE = re.compile(r"^(?:\d*)(?:>>?|<<?<?|<>|>&|<&|&>>?)$")
_REDIR_WITH_TARGET_RE = re.compile(r"^(?:\d*)(?:>>?|<<?<?|<>|>&|<&|&>>?)\S+$")
_WRAPPER_VALUE_FLAGS: dict[str, set[str]] = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "sudo": {"-u", "--user", "-g", "--group", "-C", "-h", "-p", "-r", "-t", "-T"},
    "doas": {"-u"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "xargs": {
        "-I",
        "-J",
        "-L",
        "-n",
        "-P",
        "-R",
        "-S",
        "-s",
        "-E",
        "-d",
        "-a",
        "--max-args",
        "--max-procs",
        "--max-chars",
        "--delimiter",
        "--arg-file",
        "--process-slot-var",
    },
    "exec": {"-a"},
}


def _split_standalone_amp(seg: str) -> list[str]:
    """Split a top-level segment on unquoted standalone '&' background operators (preserving '>&', '<&', '&>', '&&')."""
    out: list[str] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(seg[i + 1])
            i += 2
            continue
        if in_dq:
            if ch == '"':
                in_dq = False
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_sq = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            buf.append(ch)
            i += 1
            continue
        if ch == "&":
            prev_ch = seg[i - 1] if i > 0 else ""
            next_ch = seg[i + 1] if i + 1 < n else ""
            if prev_ch not in {">", "<", "&"} and next_ch not in {">", "&"}:
                part = "".join(buf).strip()
                if part:
                    out.append(part)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    part = "".join(buf).strip()
    if part:
        out.append(part)
    return out


def _check_power_segments(command: str, _depth: int = 0) -> str | None:
    """Command-position check for host shutdown/reboot/halt/poweroff (allows e.g. `xcrun simctl shutdown`)."""
    if _depth > 6:
        return "安全拦截：命令嵌套层数过深，无法确认是否包含关机或重启命令。"
    segments: list[str] = []
    for raw_seg in _split_top_level_segments(command):
        segments.extend(_split_standalone_amp(raw_seg))
    for seg in segments:
        seg = seg.strip().lstrip("({$`! ").rstrip(")}` ")
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        if not tokens:
            continue

        idx = 0
        n = len(tokens)
        while idx < n:
            tok = tokens[idx]
            if tok in {"{", "(", "!", "then", "do", "else", "elif", "if", "while", "until"}:
                idx += 1
                continue
            if _REDIR_OP_ONLY_RE.match(tok):
                idx += 2 if idx + 1 < n else 1
                continue
            if _REDIR_WITH_TARGET_RE.match(tok):
                idx += 1
                continue
            if "=" in tok and not tok.startswith("-") and not tok.startswith("/"):
                idx += 1
                continue
            base = Path(tok.strip("'\"").lstrip("\\")).name.lower()
            if base in {"command", "builtin", "nohup", "time"}:
                idx += 1
                while idx < n and tokens[idx].startswith("-") and tokens[idx] != "-":
                    is_dd = tokens[idx] == "--"
                    idx += 1
                    if is_dd:
                        break
                continue
            if base in _WRAPPER_VALUE_FLAGS:
                val_flags = _WRAPPER_VALUE_FLAGS[base]
                idx += 1
                while idx < n:
                    t = tokens[idx]
                    if t == "--":
                        idx += 1
                        break
                    if base == "env":
                        if t in {"-S", "--split-string"} and idx + 1 < n:
                            nested = _check_power_segments(tokens[idx + 1], _depth + 1)
                            if nested:
                                return nested
                            idx += 2
                            continue
                        if t.startswith("--split-string="):
                            nested = _check_power_segments(t.split("=", 1)[1], _depth + 1)
                            if nested:
                                return nested
                            idx += 1
                            continue
                        if t.startswith("-S") and len(t) > 2:
                            nested = _check_power_segments(t[2:], _depth + 1)
                            if nested:
                                return nested
                            idx += 1
                            continue
                        if t.startswith("-") and not t.startswith("--") and "S" in t[1:]:
                            s_pos = t.find("S", 1)
                            if s_pos + 1 < len(t):
                                nested = _check_power_segments(t[s_pos + 1 :], _depth + 1)
                                if nested:
                                    return nested
                                idx += 1
                                continue
                            if idx + 1 < n:
                                nested = _check_power_segments(tokens[idx + 1], _depth + 1)
                                if nested:
                                    return nested
                                idx += 2
                                continue
                        if "=" in t and not t.startswith("-") and not t.startswith("/"):
                            idx += 1
                            continue
                    if t.startswith("-") and t != "-":
                        idx += 2 if (t in val_flags and idx + 1 < n) else 1
                        continue
                    break
                if base == "timeout" and idx < n:
                    idx += 1  # skip duration positional argument
                continue
            break

        if idx >= n:
            continue
        cmd_name = Path(tokens[idx].strip("'\"").lstrip("\\")).name.lower()
        if cmd_name.endswith(".exe"):
            cmd_name = cmd_name[:-4]
        if cmd_name in _POWER_CMDS:
            return "安全拦截：不允许执行关机或重启命令。"
        args = tokens[idx + 1 :]
        if cmd_name == "systemctl":
            si = 0
            first_pos = ""
            while si < len(args):
                a = args[si]
                if a == "--":
                    if si + 1 < len(args):
                        first_pos = args[si + 1].lower()
                    break
                if a in _SYSTEMCTL_VALUE_FLAGS:
                    si += 2
                    continue
                if a.startswith("-"):
                    si += 1
                    continue
                first_pos = a.lower()
                break
            if first_pos in _SYSTEMCTL_POWER_ACTIONS:
                return "安全拦截：不允许执行关机或重启命令。"
        elif cmd_name in {"init", "telinit"}:
            first_pos = next((a for a in args if a and not a.startswith("-")), "")
            if first_pos in {"0", "6"}:
                return "安全拦截：不允许执行关机或重启命令。"
        elif cmd_name == "eval" and args:
            eval_args = args[1:] if args[0] == "--" else args
            if eval_args:
                nested = _check_power_segments(" ".join(eval_args), _depth + 1)
                if nested:
                    return nested
        elif cmd_name in _SHELL_INTERPRETERS:
            ai = 0
            saw_c = False
            while ai < len(args):
                a = args[ai]
                if a in {"--", "-"}:
                    ai += 1
                    break
                if a in _SHELL_LONG_VALUE_FLAGS:
                    ai += 2
                    continue
                if a.startswith("--"):
                    ai += 1
                    continue
                if a.startswith("-") and len(a) > 1:
                    flags = a[1:]
                    if "c" in flags:
                        saw_c = True
                    ai += 1 + sum(1 for ch in flags if ch in {"o", "O"})
                    continue
                if a.startswith("+") and len(a) > 1:
                    flags = a[1:]
                    ai += 1 + sum(1 for ch in flags if ch in {"o", "O"})
                    continue
                break
            if saw_c and ai < len(args):
                nested = _check_power_segments(args[ai], _depth + 1)
                if nested:
                    return nested
    return None


def _check_rm_segments(command: str, cwd: Path, _depth: int = 0) -> str | None:
    segments = _split_top_level_segments(command)
    for seg in segments:
        seg = seg.strip().lstrip("($` ").rstrip(")` ")
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        if not tokens:
            continue

        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if "=" in tok and not tok.startswith("-") and not tok.startswith("/"):
                idx += 1
                continue
            wrapper = Path(tok.lstrip("\\")).name
            if wrapper == "command":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "--":
                        break
                continue
            if wrapper in {"nohup", "time"}:
                idx += 1
                if idx < len(tokens) and tokens[idx] == "--":
                    idx += 1
                continue
            if wrapper == "exec":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "--":
                        break
                    if flag == "-a" and idx < len(tokens):
                        idx += 1
                continue
            if wrapper == "env":
                idx += 1
                while idx < len(tokens):
                    etok = tokens[idx]
                    if etok == "--":
                        idx += 1
                        break
                    if etok in {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}:
                        idx += 2
                        continue
                    if etok.startswith("-") or ("=" in etok and not etok.startswith("/")):
                        idx += 1
                        continue
                    break
                continue
            if wrapper == "nice":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "--":
                        break
                    if flag in {"-n", "--adjustment"} and idx < len(tokens):
                        idx += 1
                continue
            if wrapper == "timeout":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "--":
                        break
                    if flag in {"-k", "-s", "--kill-after", "--signal"} and idx < len(tokens):
                        idx += 1
                if idx < len(tokens):
                    idx += 1  # skip positional duration
                continue
            if wrapper == "stdbuf":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "--":
                        break
                    if flag in {"-i", "-o", "-e", "--input", "--output", "--error"} and idx < len(tokens):
                        idx += 1
                continue
            if wrapper == "sudo":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "--":
                        break
                    if flag in {"-u", "-g", "-C", "-p", "-h", "-t", "-r"} and idx < len(tokens):
                        idx += 1
                continue
            if wrapper == "xargs":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    flag = tokens[idx]
                    idx += 1
                    if flag == "--":
                        break
                    if flag in {"-n", "-I", "-L", "-P", "-d", "-E", "-J", "-s"} and idx < len(tokens):
                        idx += 1
                continue
            break
        if idx >= len(tokens):
            continue

        cmd_name = Path(tokens[idx].lstrip("\\")).name
        if _depth < 3 and cmd_name in {"sh", "bash", "zsh", "dash", "ksh", "ash"}:
            s_args = tokens[idx + 1 :]
            for si, sarg in enumerate(s_args):
                if sarg == "--":
                    break
                if sarg == "-c" or (sarg.startswith("-") and not sarg.startswith("--") and "c" in sarg[1:]):
                    if si + 1 < len(s_args):
                        nested = _check_rm_segments(s_args[si + 1], cwd, _depth=_depth + 1)
                        if nested:
                            return nested
                    break
            continue

        if _depth < 3 and cmd_name == "eval" and idx + 1 < len(tokens):
            nested = _check_rm_segments(" ".join(tokens[idx + 1 :]), cwd, _depth=_depth + 1)
            if nested:
                return nested
            continue

        if cmd_name == "find":
            f_args = tokens[idx + 1 :]
            find_roots: list[str] = []
            fi = 0
            while fi < len(f_args) and not f_args[fi].startswith("-") and f_args[fi] not in {"(", "!", ","}:
                find_roots.append(f_args[fi])
                fi += 1
            for ej in range(fi, len(f_args)):
                if f_args[ej] in {"-exec", "-execdir"} and ej + 1 < len(f_args):
                    exec_cmd = Path(f_args[ej + 1].lstrip("\\")).name
                    if exec_cmd in {"rm", "srm", "unlink"}:
                        exec_tokens: list[str] = []
                        for ek in range(ej + 2, len(f_args)):
                            if f_args[ek] in {";", "+"}:
                                break
                            exec_tokens.append(f_args[ek])
                        has_rf = any(
                            t.startswith("-") and ("r" in t.lower() or "f" in t.lower() or t == "--recursive")
                            for t in exec_tokens
                        )
                        if has_rf:
                            snap = get_workspace_protection_snapshot()
                            check_targets = [
                                t for t in [*find_roots, *[x for x in exec_tokens if not x.startswith("-") and x != "{}"]]
                            ]
                            for target in check_targets:
                                if target in {".", "./", "..", "../"} and cwd.resolve() in snap.sensitive_rm_cwd:
                                    return f"安全拦截：禁止在关键目录 ({cwd}) 下递归删除 '{target}'。"
                                if _normalize_target_token(target, cwd, snap):
                                    return f"安全拦截：禁止对关键路径 '{target}' 执行递归/强制删除。"
            continue

        if cmd_name not in {"rm", "srm", "unlink"}:
            continue

        args = tokens[idx + 1 :]
        has_recursive_or_force = False
        targets: list[str] = []
        end_of_flags = False
        for arg in args:
            if not end_of_flags and arg == "--":
                end_of_flags = True
                continue
            if not end_of_flags and arg.startswith("-"):
                if "r" in arg.lower() or "f" in arg.lower() or arg == "--recursive":
                    has_recursive_or_force = True
                continue
            targets.append(arg)

        if not has_recursive_or_force:
            continue

        snap = get_workspace_protection_snapshot()
        for target in targets:
            if target in {".", "./", "..", "../"} and cwd.resolve() in snap.sensitive_rm_cwd:
                return f"安全拦截：禁止在关键目录 ({cwd}) 下递归删除 '{target}'。"
            bad = _normalize_target_token(target, cwd, snap)
            if bad:
                return f"安全拦截：禁止对关键路径 '{target}' 执行递归/强制删除。"
    return None


_MAX_GUARD_CAPTURE_BYTES = 64 * 1024
_MAX_GUARD_ERROR_CHARS = 600


def _resolve_command_guard_timeout() -> float:
    """解析外部命令安全钩子的超时时间（秒），默认 10 秒并夹紧在 1~30 秒。"""
    raw = os.environ.get("LOCAL_MCP_COMMAND_GUARD_TIMEOUT", "").strip()
    if not raw:
        return 10.0
    try:
        val = float(raw)
    except ValueError:
        return 10.0
    if not math.isfinite(val):
        return 10.0
    return max(1.0, min(val, 30.0))


def _format_guard_error(detail: str, fallback: str = "") -> str:
    """先脱敏再截断外部安全钩子报错并去重「安全拦截：」前缀。"""
    raw = (detail or "").strip() or (fallback or "").strip()
    redacted = _redact_secrets(raw)
    if len(redacted) > _MAX_GUARD_ERROR_CHARS:
        redacted = redacted[: _MAX_GUARD_ERROR_CHARS - 3] + "..."
    if not redacted:
        return "安全拦截：外部命令安全钩子拒绝执行。"
    if redacted.startswith("安全拦截："):
        return redacted
    return f"安全拦截：{redacted}"


def _extract_guard_json_reason(data: dict) -> str:
    """从 PreToolUse / 通用钩子 JSON 对象提取拒绝理由文本。"""
    hso = data.get("hookSpecificOutput")
    candidates: list[object] = []
    if isinstance(hso, dict):
        candidates.extend([hso.get("permissionDecisionReason"), hso.get("reason")])
    candidates.extend(
        [
            data.get("permissionDecisionReason"),
            data.get("reason"),
            data.get("stopReason"),
            data.get("agent_message"),
            data.get("user_message"),
        ]
    )
    for item in candidates:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return ""


def _parse_guard_exit0_json(stdout_text: str) -> str | None:
    """解析退出码 0 时的 PreToolUse JSON 决策输出，阻断 deny/ask/block/continue=false 与坏 JSON。"""
    stripped = (stdout_text or "").strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        data = json.loads(stripped)
    except Exception:
        return _format_guard_error("外部命令安全钩子返回了无效的 JSON 决策输出，已按 fail-closed 拦截。")
    if not isinstance(data, dict):
        return _format_guard_error("外部命令安全钩子返回了非对象 JSON 决策输出，已按 fail-closed 拦截。")

    reason = _extract_guard_json_reason(data)

    if "continue" in data and data.get("continue") is not True:
        return _format_guard_error(reason, "外部命令安全钩子要求中止执行 (continue=false)。")

    if data.get("decision") is not None:
        dec = data.get("decision")
        if not isinstance(dec, str) or dec.strip().lower() not in {"", "allow", "approve"}:
            return _format_guard_error(reason, f"外部命令安全钩子拒绝执行 (decision={dec})。")

    if data.get("permission") is not None:
        perm = data.get("permission")
        if not isinstance(perm, str) or perm.strip().lower() not in {"", "allow"}:
            return _format_guard_error(reason, f"外部命令安全钩子拒绝执行 (permission={perm})。")

    if data.get("permissionDecision") is not None:
        top_pdec = data.get("permissionDecision")
        if not isinstance(top_pdec, str) or top_pdec.strip().lower() not in {"", "allow"}:
            return _format_guard_error(reason, f"外部命令安全钩子拒绝执行 (permissionDecision={top_pdec})。")

    if data.get("updatedInput") is not None:
        return _format_guard_error(reason, "外部命令安全钩子要求重写命令参数 (updatedInput)，当前模式不支持重写，已按 fail-closed 拦截。")

    if data.get("hookSpecificOutput") is not None:
        hso = data.get("hookSpecificOutput")
        if not isinstance(hso, dict):
            return _format_guard_error(reason, "外部命令安全钩子返回了无效的 hookSpecificOutput，已按 fail-closed 拦截。")
        pdec = hso.get("permissionDecision")
        if pdec is not None:
            if not isinstance(pdec, str) or pdec.strip().lower() not in {"", "allow"}:
                return _format_guard_error(reason, f"外部命令安全钩子拒绝执行 (permissionDecision={pdec})。")
        if hso.get("updatedInput") is not None:
            return _format_guard_error(reason, "外部命令安全钩子要求重写命令参数 (hookSpecificOutput.updatedInput)，当前模式不支持重写，已按 fail-closed 拦截。")

    return None


def _read_bounded_stream(stream, limit_bytes: int, chunks: list[bytes]) -> None:
    """有界读取子进程输出流并在达到上限后继续排空管道，防内存膨胀与子进程写阻塞。"""
    captured = 0
    try:
        while True:
            data = stream.read(4096)
            if not data:
                break
            if captured < limit_bytes:
                remain = limit_bytes - captured
                if len(data) <= remain:
                    chunks.append(data)
                    captured += len(data)
                else:
                    chunks.append(data[:remain])
                    captured = limit_bytes
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _write_stdin_payload(stream, payload_bytes: bytes) -> None:
    """异步线程写入并关闭子进程标准输入，避免大载荷或早退钩子触发管道死锁。"""
    try:
        stream.write(payload_bytes)
        stream.flush()
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """超时后强制结束钩子及其整个进程组，防止子孙进程泄漏为孤儿进程。"""
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


def run_external_command_guard(command: str, cwd: Path) -> str | None:
    """按需调用 LOCAL_MCP_COMMAND_GUARD 指向的外部安全钩子（兼容 PreToolUse JSON 协议，fail-closed）。"""
    raw_guard = os.environ.get("LOCAL_MCP_COMMAND_GUARD", "").strip()
    if not raw_guard:
        return None

    try:
        if "\x00" in raw_guard:
            raise ValueError("guard path contains NUL byte")
        guard_path = Path(os.path.expanduser(raw_guard)).resolve(strict=True)
        if not guard_path.is_file():
            return _format_guard_error(f"外部命令安全钩子不存在或不是文件：{guard_path}")
        if os.name != "nt" and not os.access(guard_path, os.X_OK):
            return _format_guard_error(f"外部命令安全钩子缺少可执行权限：{guard_path}")
        cwd_str = os.path.abspath(str(cwd))
    except FileNotFoundError:
        return _format_guard_error(f"外部命令安全钩子不存在或不是文件：{raw_guard}")
    except (OSError, RuntimeError, ValueError) as exc:
        return _format_guard_error(f"外部命令安全钩子路径无效或不可访问（{exc}），已按 fail-closed 拦截。")

    payload_bytes = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": cwd_str,
            "tool_input": {"command": command},
        },
        ensure_ascii=False,
    ).encode("utf-8")

    # 通用可选环境变量剥离：通过逗号分隔的 LOCAL_MCP_COMMAND_GUARD_STRIP_ENV 指定
    guard_env = os.environ.copy()
    strip_env_raw = os.environ.get("LOCAL_MCP_COMMAND_GUARD_STRIP_ENV", "")
    if strip_env_raw:
        for raw_name in strip_env_raw.split(","):
            env_name = raw_name.strip()
            if env_name:
                guard_env.pop(env_name, None)

    timeout_s = _resolve_command_guard_timeout()
    popen_kwargs: dict[str, object] = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    else:
        create_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if create_group:
            popen_kwargs["creationflags"] = create_group

    try:
        proc = subprocess.Popen(
            [str(guard_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=guard_env,
            **popen_kwargs,
        )
    except OSError as exc:
        return _format_guard_error(f"无法执行外部命令安全钩子（{exc}），已按 fail-closed 拦截。")

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    t_out = threading.Thread(
        target=_read_bounded_stream,
        args=(proc.stdout, _MAX_GUARD_CAPTURE_BYTES, stdout_chunks),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_read_bounded_stream,
        args=(proc.stderr, _MAX_GUARD_CAPTURE_BYTES, stderr_chunks),
        daemon=True,
    )
    t_in = threading.Thread(
        target=_write_stdin_payload,
        args=(proc.stdin, payload_bytes),
        daemon=True,
    )
    t_out.start()
    t_err.start()
    t_in.start()

    try:
        returncode = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        t_out.join(timeout=0.5)
        t_err.join(timeout=0.5)
        t_in.join(timeout=0.5)
        return _format_guard_error(f"外部命令安全钩子执行超时（>{timeout_s:g}s），已按 fail-closed 拦截。")
    except BaseException as exc:
        _terminate_process_tree(proc)
        t_out.join(timeout=0.5)
        t_err.join(timeout=0.5)
        t_in.join(timeout=0.5)
        if isinstance(exc, OSError):
            return _format_guard_error(f"等待外部命令安全钩子异常（{exc}），已按 fail-closed 拦截。")
        raise

    t_out.join(timeout=1.0)
    t_err.join(timeout=1.0)
    t_in.join(timeout=0.5)

    stdout_lingering = t_out.is_alive()
    stderr_lingering = t_err.is_alive()
    if stdout_lingering or stderr_lingering:
        _terminate_process_tree(proc)
        t_out.join(timeout=0.5)
        t_err.join(timeout=0.5)
        if returncode == 0 and stdout_lingering:
            return _format_guard_error("外部命令安全钩子退出后标准输出管道仍未关闭（可能残留后台子进程），已按 fail-closed 拦截。")

    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")

    if returncode == 0:
        return _parse_guard_exit0_json(stdout_text)

    detail = stderr_text.strip() or stdout_text.strip()
    return _format_guard_error(detail, f"外部命令安全钩子拒绝执行（退出码 {returncode}）。")


def validate_command(command: str, cwd: Path, *, allow_sudo: bool = False) -> str | None:
    """Return an error reason if the command is blocked, or None if allowed."""
    stripped = command.strip()
    if not stripped:
        return "命令不能为空。"
    if "\x00" in stripped:
        return "安全拦截：命令包含非法空字符。"
    stripped, _ = fold_shell_line_continuations(stripped)
    if not stripped.strip():
        return "命令不能为空。"

    for pattern, reason in BLOCKED_REGEXES:
        if allow_sudo and "sudo / doas" in reason:
            continue
        if pattern.search(stripped):
            return f"安全拦截：{reason}"

    power_error = _check_power_segments(stripped)
    if power_error:
        return power_error

    rm_error = _check_rm_segments(stripped, cwd)
    if rm_error:
        return rm_error

    win_rm_error = _check_windows_delete_segments(stripped)
    if win_rm_error:
        return win_rm_error

    # 传递原始未折行命令给外部安全钩子，保留引号与多行脚本原貌
    ext_guard_error = run_external_command_guard(command, cwd)
    if ext_guard_error:
        return ext_guard_error

    return None


async def validate_command_async(command: str, cwd: Path, *, allow_sudo: bool = False) -> str | None:
    """异步包装器：将命令校验与外部安全钩子子进程放到工作线程执行，避免阻塞 asyncio 事件循环。"""
    return await asyncio.to_thread(validate_command, command, cwd, allow_sudo=allow_sudo)


_WIN_DELETE_CMDS = {"remove-item", "ri", "rd", "rmdir", "del", "erase", "rm"}
_WIN_PROTECTED_PREFIXES = (
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "system volume information",
)
_WIN_ADMIN_UNC_RE = re.compile(r"^\\\\[^\\]+\\(?:admin\$|[a-z]\$)(?:\\|$)", re.IGNORECASE)


def _strip_win_extended_prefix(path_str: str) -> str:
    s = path_str.strip()
    low = s.lower()
    if low.startswith("\\\\?\\unc\\"):
        return "\\\\" + s[8:]
    if low.startswith("\\\\?\\") or low.startswith("\\\\.\\"):
        return s[4:]
    return s


def _normalize_win_delete_target(raw: str) -> str:
    s = raw.strip().strip("\"'")
    # Expand common Windows system env vars case-insensitively
    replacements = {
        "$env:systemroot": "c:\\windows",
        "%systemroot%": "c:\\windows",
        "$env:windir": "c:\\windows",
        "%windir%": "c:\\windows",
        "$env:programfiles": "c:\\program files",
        "%programfiles%": "c:\\program files",
        "$env:userprofile": "c:\\users\\user",
        "%userprofile%": "c:\\users\\user",
        "$home": "c:\\users\\user",
    }
    low = s.lower()
    for var_pat, target_val in replacements.items():
        if low == var_pat or low.startswith(var_pat + "\\") or low.startswith(var_pat + "/"):
            s = target_val + s[len(var_pat) :]
            break
    s = _strip_win_extended_prefix(s).replace("/", "\\")
    s = re.sub(r"\\\*+$", "", s)
    return s.lower()


def _is_windows_protected_delete_target(raw: str) -> bool:
    norm = _normalize_win_delete_target(raw)
    if not norm:
        return False
    if _WIN_ADMIN_UNC_RE.match(norm):
        return True
    # Drive root like C: or C:\
    if re.match(r"^[a-z]:\\?$", norm):
        return True
    m = re.match(r"^[a-z]:\\(.+)$", norm)
    if m:
        rest = m.group(1).rstrip("\\")
        # Block C:\Users and C:\Users\<username> itself, while allowing project subdirs underneath
        if rest == "users" or re.match(r"^users\\[^\\]+$", rest):
            return True
        for pref in _WIN_PROTECTED_PREFIXES:
            if rest == pref or rest.startswith(pref + "\\"):
                return True
    return False


_WIN_PS_VALUE_FLAGS = frozenset({
    "-executionpolicy", "-ep", "-windowstyle", "-w",
    "-inputformat", "-outputformat", "-version", "-v",
    "-configurationname", "-custompipename", "-workingdirectory", "-wd",
    "-settingsfile",
})
_WIN_PS_BOOL_FLAGS = frozenset({
    "-noprofile", "-nop", "-noninteractive", "-noni",
    "-nologo", "-nol", "-sta", "-mta", "-noexit", "-noe",
    "-command", "-c",
})


def _check_windows_delete_segments(command: str, _depth: int = 0) -> str | None:
    """Order-independent check for Windows recursive delete commands (PowerShell & cmd)."""
    segments = _split_top_level_segments(command)
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg, posix=False)
        except ValueError:
            tokens = seg.split()
        if not tokens:
            continue

        idx = 0
        saw_shell_wrapper = False
        while idx < len(tokens):
            t_low = tokens[idx].strip("\"'").lstrip("(").lower()
            t_base = t_low.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
            if t_base in {"cmd", "cmd.exe"}:
                saw_shell_wrapper = True
                idx += 1
                while idx < len(tokens):
                    cf = tokens[idx].strip("\"'").lower()
                    if cf in {"/c", "/k"}:
                        idx += 1
                        break
                    if cf.startswith("/") and len(cf) >= 2:
                        idx += 1
                        continue
                    break
                continue
            if t_base in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}:
                saw_shell_wrapper = True
                idx += 1
                while idx < len(tokens):
                    pf = tokens[idx].strip("\"'").lower()
                    if pf in {"-command", "-c"}:
                        idx += 1
                        break
                    if pf in _WIN_PS_VALUE_FLAGS:
                        idx += 2
                        continue
                    if pf in _WIN_PS_BOOL_FLAGS or pf.startswith("-executionpolicy:") or pf.startswith("-ep:") or pf.startswith("-windowstyle:"):
                        idx += 1
                        continue
                    break
                continue
            if t_low in {"/c", "/k", "-command", "-c"}:
                saw_shell_wrapper = True
                idx += 1
                continue
            break
        if idx >= len(tokens):
            continue

        # If a shell wrapper passed the inner command as a single quoted string, recurse into it.
        if saw_shell_wrapper and _depth < 3:
            raw_inner = tokens[idx]
            if len(raw_inner) >= 2 and raw_inner[0] == raw_inner[-1] and raw_inner[0] in {'"', "'"}:
                unquoted = raw_inner[1:-1].strip()
                if " " in unquoted or "\t" in unquoted:
                    nested = _check_windows_delete_segments(unquoted, _depth=_depth + 1)
                    if nested:
                        return nested
                    continue

        cmd_tok = tokens[idx].strip("\"'").lstrip("(").lower()
        cmd_base = cmd_tok.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        if cmd_base.endswith(".exe"):
            cmd_base = cmd_base[:-4]
        if cmd_base not in _WIN_DELETE_CMDS:
            continue

        args = tokens[idx + 1 :]
        is_recursive = False
        targets: list[str] = []
        for tok in args:
            t_low = tok.strip("\"'").lower()
            if t_low in {"/s", "/s/q", "/q/s", "-r", "-rf", "-fr", "-recurse", "-rec"} or t_low.startswith("-rec"):
                is_recursive = True
                continue
            if t_low.startswith("-path:") or t_low.startswith("-literalpath:"):
                val = tok.split(":", 1)[1].strip()
                if val:
                    targets.append(val)
                continue
            if t_low.startswith("/") or t_low.startswith("-"):
                continue
            targets.append(tok)

        if not is_recursive:
            continue
        for tgt in targets:
            if _is_windows_protected_delete_target(tgt):
                return f"安全拦截：不允许在 Windows 下递归删除系统目录或磁盘根目录 ({tgt})。"
    return None


def is_protected_write_path(target: Path) -> bool:
    """Prevent accidental writes into macOS/Linux/Windows system directories."""
    resolved = str(target.resolve())
    if sys.platform == "win32":
        raw_str = _strip_win_extended_prefix(str(target))
        res_str = _strip_win_extended_prefix(resolved)
        for cand in (raw_str, res_str):
            if _WIN_ADMIN_UNC_RE.match(cand.replace("/", "\\")):
                return True
        resolved_cmp = os.path.normcase(os.path.normpath(res_str))
        win_roots: list[str] = []
        for env_key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            val = os.environ.get(env_key, "").strip()
            if val:
                win_roots.append(os.path.normcase(os.path.normpath(_strip_win_extended_prefix(val))))
        for fallback in (r"C:\Windows", r"C:\Program Files", r"C:\Program Files (x86)", r"C:\ProgramData"):
            norm_fb = os.path.normcase(os.path.normpath(fallback))
            if norm_fb not in win_roots:
                win_roots.append(norm_fb)
        return any(
            resolved_cmp == p or resolved_cmp.startswith(p + "\\")
            for p in win_roots
        )

    forbidden_prefixes = (
        "/System",
        "/bin",
        "/sbin",
        "/usr",
        "/etc",
        "/private/etc",
        "/private/var/db",
        "/Library",
    )
    if sys.platform == "darwin":
        resolved_cmp = resolved.lower()
        return any(
            resolved_cmp == p.lower() or resolved_cmp.startswith(p.lower() + "/")
            for p in forbidden_prefixes
        )
    return any(resolved == p or resolved.startswith(p + "/") for p in forbidden_prefixes)


def _skip_line_cont(command: str, idx: int) -> int:
    """跳过任意连续的 POSIX 续行符 (\\\n)，返回下一个有效字符偏移。"""
    n = len(command)
    while idx + 1 < n and command[idx] == "\\" and command[idx + 1] == "\n":
        idx += 2
    return idx


def _parse_heredoc_op(command: str, start: int) -> tuple[tuple[str, bool, bool] | None, int]:
    """解析引号外 '<<' / '<<-' heredoc 定界符（排除 '<<<' here-string，支持续行、空引号、$'...' 与 $"..." 定界符），返回 ((delim, strip_tabs, quoted), next_idx)。"""
    n = len(command)
    if start >= n or command[start] != "<":
        return None, start
    nxt1 = _skip_line_cont(command, start + 1)
    if nxt1 >= n or command[nxt1] != "<":
        return None, start
    nxt2 = _skip_line_cont(command, nxt1 + 1)
    if nxt2 < n and command[nxt2] == "<":
        return None, nxt2 + 1
    j = nxt2
    strip_tabs = False
    if j < n and command[j] == "-":
        strip_tabs = True
        j = _skip_line_cont(command, j + 1)
    while j < n and command[j] in " \t":
        j = _skip_line_cont(command, j + 1)
    delim_chars: list[str] = []
    has_delim_token = False
    quoted = False
    in_sq = False
    in_ansi_sq = False
    in_dq = False
    while j < n:
        ch = command[j]
        if in_ansi_sq:
            if ch == "\\" and j + 1 < n:
                esc = command[j + 1]
                delim_chars.append({"n": "\n", "t": "\t", "r": "\r"}.get(esc, esc))
                j += 2
                continue
            if ch == "'":
                in_ansi_sq = False
            else:
                delim_chars.append(ch)
            j += 1
            continue
        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                delim_chars.append(ch)
            j += 1
            continue
        if in_dq:
            if ch == "\\" and j + 1 < n:
                if command[j + 1] == "\n":
                    j += 2
                    continue
                if command[j + 1] in '"\\$`':
                    delim_chars.append(command[j + 1])
                else:
                    delim_chars.append("\\")
                    delim_chars.append(command[j + 1])
                j += 2
                continue
            if ch == '"':
                in_dq = False
            else:
                delim_chars.append(ch)
            j += 1
            continue
        if ch == "\\" and j + 1 < n:
            if command[j + 1] == "\n":
                j += 2
                continue
            has_delim_token = True
            quoted = True
            delim_chars.append(command[j + 1])
            j += 2
            continue
        if ch in " \t\n;|&()<>":
            break
        if ch == "$":
            nxt_q = _skip_line_cont(command, j + 1)
            if nxt_q < n and command[nxt_q] == "'":
                has_delim_token = True
                quoted = True
                in_ansi_sq = True
                j = nxt_q + 1
                continue
            if nxt_q < n and command[nxt_q] == '"':
                has_delim_token = True
                quoted = True
                in_dq = True
                j = nxt_q + 1
                continue
        if ch == "'":
            has_delim_token = True
            quoted = True
            in_sq = True
            j += 1
            continue
        if ch == '"':
            has_delim_token = True
            quoted = True
            in_dq = True
            j += 1
            continue
        has_delim_token = True
        delim_chars.append(ch)
        j += 1
    if not has_delim_token:
        return None, j
    return ("".join(delim_chars), strip_tabs, quoted), j


def _extract_unquoted_heredoc_subs(
    body: str,
    *,
    ansi_c_flag: list[bool] | None = None,
) -> list[str]:
    """从无引号定界符的 heredoc 正文中提取 $(...)、`...`、${...} 内部命令替换（忽略单双引号与分号，跳过续行）。"""
    subs: list[str] = []
    n = len(body)
    i = 0
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$":
            nxt1 = _skip_line_cont(body, i + 1)
            if nxt1 < n and body[nxt1] == "(":
                nxt2 = _skip_line_cont(body, nxt1 + 1)
                if nxt2 < n and body[nxt2] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(
                        body, nxt2 + 1, out_nested=subs, ansi_c_flag=ansi_c_flag
                    )
                    if is_a:
                        i = a_nxt
                        continue
                inner, nxt, _ = _scan_balanced_paren_sub(body, nxt1 + 1)
                if inner:
                    subs.append(inner)
                i = nxt
                continue
            if nxt1 < n and body[nxt1] == "{":
                nxt, _ = _scan_param_expansion(
                    body, nxt1 + 1, in_double=True, out_nested=subs, ansi_c_flag=ansi_c_flag
                )
                i = nxt
                continue
        if ch == "`":
            bt_start = i + 1
            j = bt_start
            while j < n:
                if body[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if body[j] == "`":
                    break
                j += 1
            raw_inner = body[bt_start:j].strip()
            if raw_inner:
                subs.append(re.sub(r"\\([$`\\])", r"\1", raw_inner))
            i = j + 1 if j < n else j
            continue
        i += 1
    return subs


def _consume_heredocs(
    command: str,
    start: int,
    pending: list[tuple[str, bool, bool]],
    *,
    out_nested: list[str] | None = None,
    check_ansi_c: bool = False,
    require_trailing_nl: bool = False,
) -> tuple[int, bool, bool]:
    """在换行符之后按 FIFO 顺序消费所有待读取的 heredoc 正文，返回 (下一索引, 是否全部闭合, 是否检出 ANSI-C 引号)。"""
    n = len(command)
    idx = start
    all_closed = True
    found_ansi_c = False
    queue = list(pending)
    pending.clear()
    for delim, strip_tabs, quoted in queue:
        body_lines: list[str] = []
        matched = False
        while idx < n:
            nl = command.find("\n", idx)
            if nl == -1:
                line = command[idx:]
                idx = n
                has_nl = False
            else:
                line = command[idx:nl]
                idx = nl + 1
                has_nl = True
            cmp_line = line.lstrip("\t") if strip_tabs else line
            if cmp_line == delim and (has_nl or not require_trailing_nl):
                matched = True
                break
            body_lines.append(line)
        if not matched:
            all_closed = False
        if not quoted and body_lines and (out_nested is not None or check_ansi_c):
            hd_ansi = [False] if check_ansi_c else None
            body_subs = _extract_unquoted_heredoc_subs("\n".join(body_lines), ansi_c_flag=hd_ansi)
            if out_nested is not None:
                out_nested.extend(body_subs)
            if check_ansi_c and ((hd_ansi and hd_ansi[0]) or any(_has_ansi_c_quoting(sub) for sub in body_subs)):
                found_ansi_c = True
    return idx, all_closed, found_ansi_c


def _heredoc_op_has_unquoted_dollar_quote(raw_op: str) -> bool:
    """检测 heredoc 操作符及定界符片段中是否存在引号外的 $' 或 $"（避免误报 <<"$\'" 等字面定界符）。"""
    n = len(raw_op)
    i = 0
    in_sq = False
    in_dq = False
    while i < n:
        ch = raw_op[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and raw_op[i + 1] in {"'", '"'}:
            return True
        if ch == "'":
            in_sq = True
        elif ch == '"':
            in_dq = True
        i += 1
    return False


def _scan_arith_paren(
    command: str,
    start: int,
    *,
    out_nested: list[str] | None = None,
    ansi_c_flag: list[bool] | None = None,
) -> tuple[str, int, bool, bool]:
    """从 '$((' 或 '((' 之后扫描算术表达式至配对的 '))'（跟踪单双引号边界防止 a['))'] / a['('] 提前闭合或失衡，同时继续提取引号内展开并兼容 dash 引号内 '))' 提前闭合）。
    返回 (原始内层文本, 下一索引, 是否闭合, 是否为算术形式)。若在 inner_depth==0 时遇到非 '))' 的单 ')'，返回 is_arith=False 供调用方退回普通括号扫描。"""
    n = len(command)
    j = start
    inner_depth = 0
    raw_depth = 0
    in_single = False
    in_ansi_single = False
    in_double = False
    quoted_close_pos: int | None = None
    while j < n:
        c = command[j]
        if in_ansi_single:
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if c == "'":
                in_ansi_single = False
            j += 1
            continue
        if c == "\\" and not in_single and j + 1 < n:
            j += 2
            continue
        if c == "$":
            nxt1 = _skip_line_cont(command, j + 1)
            if nxt1 < n and command[nxt1] == "'" and not in_single and not in_double:
                if ansi_c_flag is not None:
                    ansi_c_flag[0] = True
                in_ansi_single = True
                j = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == "(":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(
                        command, nxt2 + 1, out_nested=out_nested, ansi_c_flag=ansi_c_flag
                    )
                    if is_a:
                        j = a_nxt
                        continue
                inner, j, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if out_nested is not None and inner:
                    out_nested.append(inner)
                continue
            if nxt1 < n and command[nxt1] == "{":
                j, _ = _scan_param_expansion(
                    command, nxt1 + 1, in_double=True, out_nested=out_nested, ansi_c_flag=ansi_c_flag
                )
                continue
        if c == "`":
            bt_start = j + 1
            k = bt_start
            while k < n:
                if command[k] == "\\" and k + 1 < n:
                    k += 2
                    continue
                if command[k] == "`":
                    break
                k += 1
            if out_nested is not None:
                raw_inner = command[bt_start:k].strip()
                if raw_inner:
                    out_nested.append(re.sub(r'\\([$`\\"])', r"\1", raw_inner))
            j = k + 1 if k < n else k
            continue
        if in_single:
            if c == "'":
                in_single = False
                j += 1
                continue
            if c == "(":
                raw_depth += 1
            elif c == ")":
                if raw_depth > 0:
                    raw_depth -= 1
                elif quoted_close_pos is None:
                    nxt_close = _skip_line_cont(command, j + 1)
                    if nxt_close < n and command[nxt_close] == ")":
                        quoted_close_pos = nxt_close + 1
            j += 1
            continue
        if in_double:
            if c == '"':
                in_double = False
                j += 1
                continue
            if c == "(":
                raw_depth += 1
            elif c == ")":
                if raw_depth > 0:
                    raw_depth -= 1
                elif quoted_close_pos is None:
                    nxt_close = _skip_line_cont(command, j + 1)
                    if nxt_close < n and command[nxt_close] == ")":
                        quoted_close_pos = nxt_close + 1
            j += 1
            continue
        if c == "'":
            in_single = True
            j += 1
            continue
        if c == '"':
            in_double = True
            j += 1
            continue
        if c == "(":
            inner_depth += 1
            raw_depth += 1
            j += 1
            continue
        if c == ")":
            if raw_depth > 0:
                raw_depth -= 1
            if inner_depth > 0:
                inner_depth -= 1
                j += 1
                continue
            nxt_close = _skip_line_cont(command, j + 1)
            if nxt_close < n and command[nxt_close] == ")":
                if out_nested is not None and quoted_close_pos is not None and quoted_close_pos < j:
                    tail = command[quoted_close_pos:j].strip()
                    if tail:
                        out_nested.append(tail)
                return command[start:j], nxt_close + 1, True, True
            return "", j, False, False
        j += 1
    if out_nested is not None and quoted_close_pos is not None and quoted_close_pos < n:
        tail = command[quoted_close_pos:n].strip()
        if tail:
            out_nested.append(tail)
    return command[start:n], n, False, False


def _scan_param_expansion(
    command: str,
    start: int,
    *,
    in_double: bool = False,
    out_nested: list[str] | None = None,
    ansi_c_flag: list[bool] | None = None,
) -> tuple[int, bool]:
    """从 '${' 之后扫描到配对的 '}'（仅嵌套 '${' 递增深度，区分外层双引号上下文，支持续行前瞻，并可选收集内部嵌套命令替换与 ANSI-C 引号），返回 (下一索引, 是否闭合)。"""
    n = len(command)
    i = start
    p_depth = 1
    p_single = False
    p_ansi_single = False
    p_double = False
    while i < n and p_depth > 0:
        pc = command[i]
        if p_ansi_single:
            if pc == "\\" and i + 1 < n:
                i += 2
                continue
            if pc == "'":
                p_ansi_single = False
            i += 1
            continue
        if p_single:
            if pc == "'":
                p_single = False
            i += 1
            continue
        if p_double:
            if pc == "\\" and i + 1 < n:
                i += 2
                continue
            if pc == "$":
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] == "(":
                        _, a_nxt, _, is_a = _scan_arith_paren(
                            command, nxt2 + 1, out_nested=out_nested, ansi_c_flag=ansi_c_flag
                        )
                        if is_a:
                            i = a_nxt
                            continue
                    inner, i, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                    if out_nested is not None and inner:
                        out_nested.append(inner)
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    i, _ = _scan_param_expansion(
                        command, nxt1 + 1, in_double=True, out_nested=out_nested, ansi_c_flag=ansi_c_flag
                    )
                    continue
            if pc == "`":
                bt_start = i + 1
                j = bt_start
                while j < n:
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if command[j] == "`":
                        break
                    j += 1
                if out_nested is not None:
                    raw_inner = command[bt_start:j].strip()
                    if raw_inner:
                        out_nested.append(re.sub(r'\\([$`\\"])', r"\1", raw_inner))
                i = j + 1 if j < n else j
                continue
            if pc == '"':
                p_double = False
            i += 1
            continue
        if pc == "\\" and i + 1 < n:
            i += 2
            continue
        if pc == "$":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "'":
                if ansi_c_flag is not None:
                    ansi_c_flag[0] = True
                if not in_double:
                    p_ansi_single = True
                    i = nxt1 + 1
                    continue
            if nxt1 < n and command[nxt1] == "(":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(
                        command, nxt2 + 1, out_nested=out_nested, ansi_c_flag=ansi_c_flag
                    )
                    if is_a:
                        i = a_nxt
                        continue
                inner, i, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if out_nested is not None and inner:
                    out_nested.append(inner)
                continue
            if nxt1 < n and command[nxt1] == "{":
                p_depth += 1
                i = nxt1 + 1
                continue
        if pc == "`":
            bt_start = i + 1
            j = bt_start
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == "`":
                    break
                j += 1
            if out_nested is not None:
                raw_inner = command[bt_start:j].strip()
                if raw_inner:
                    if in_double:
                        out_nested.append(re.sub(r'\\([$`\\"])', r"\1", raw_inner))
                    else:
                        out_nested.append(re.sub(r"\\([$`\\])", r"\1", raw_inner))
            i = j + 1 if j < n else j
            continue
        if not in_double and pc == "'":
            p_single = True
            i += 1
            continue
        if pc == '"':
            p_double = True
            i += 1
            continue
        if pc == "}":
            p_depth -= 1
        i += 1
    return i, p_depth == 0


def _split_shell_segments_quote_aware(command: str) -> list[tuple[list[str], bool]]:
    """纯引号感知扫描器与直出分词器：引号外剥离 POSIX 词首 # 注释、消费 heredoc 正文、直接按未加引号运算符切段并输出原子 token，避免 shlex.split 破坏 $'\\'' 或拆开 $((...))。"""
    segments: list[tuple[list[str], bool]] = []
    cur_seg: list[str] = []
    cur_seg_quoted: list[bool] = []
    cur_tok: list[str] = []
    has_tok = False
    tok_had_quote = False
    cur_after_pipe = False
    # pipe_stack 元素为 [kind, after_pipe, stage]，其中 case 的 stage ∈ {"expect_in", "pat_start", "pat_more", "body"}，loop 的 stage ∈ {"need_do", "body"}
    pipe_stack: list[list[Any]] = []
    in_double_bracket = False
    case_pushed_in_seg = False
    _CMD_POS_KWS = {"!", "if", "then", "elif", "else", "while", "until", "do", "coproc"}
    n = len(command)
    i = 0
    in_single = False
    in_ansi_single = False
    in_double = False
    at_word_start = True
    pending_heredocs: list[tuple[str, bool, bool]] = []

    def _at_cmd_pos(*, for_close_brace: bool = False) -> bool:
        if has_tok or cur_tok:
            return False
        if not cur_seg:
            return True
        allowed = _CMD_POS_KWS | ({"fi", "done", "esac"} if for_close_brace else set())
        if all((not q) and (t in allowed) for t, q in zip(cur_seg, cur_seg_quoted)):
            return True
        if (
            len(cur_seg) >= 2
            and not cur_seg_quoted[-2]
            and cur_seg[-2] == "coproc"
            and all((not q) and (t in _CMD_POS_KWS) for t, q in zip(cur_seg[:-1], cur_seg_quoted[:-1]))
        ):
            return True
        return False

    def _in_case_pat() -> bool:
        return bool(pipe_stack and pipe_stack[-1][0] == "case" and pipe_stack[-1][2] in {"pat_start", "pat_more"})

    def _end_tok() -> None:
        nonlocal has_tok, tok_had_quote, in_double_bracket, case_pushed_in_seg
        if has_tok or cur_tok:
            tok = "".join(cur_tok)
            was_quoted = tok_had_quote
            cur_seg.append(tok)
            cur_seg_quoted.append(was_quoted)
            cur_tok.clear()
            has_tok = False
            tok_had_quote = False
            if not was_quoted:
                if not in_double_bracket and tok == "[[" and all(
                    (not q) and (t in _CMD_POS_KWS) for t, q in zip(cur_seg[:-1], cur_seg_quoted[:-1])
                ):
                    in_double_bracket = True
                elif in_double_bracket and tok == "]]":
                    in_double_bracket = False
                if pipe_stack and pipe_stack[-1][0] == "case":
                    stage = pipe_stack[-1][2]
                    if stage == "expect_in" and len(cur_seg) == 1 and tok == "in":
                        pipe_stack[-1][2] = "pat_start"
                    elif stage == "pat_start":
                        if tok == "esac":
                            pipe_stack.pop()
                        else:
                            pipe_stack[-1][2] = "pat_more"
                if not case_pushed_in_seg:
                    k = 0
                    while k < len(cur_seg) and not cur_seg_quoted[k] and cur_seg[k] in _CMD_POS_KWS:
                        k += 1
                    if (
                        len(cur_seg) == k + 3
                        and not cur_seg_quoted[k]
                        and cur_seg[k] == "case"
                        and not cur_seg_quoted[k + 2]
                        and cur_seg[k + 2] == "in"
                    ):
                        pipe_stack.append(["case", cur_after_pipe, "pat_start"])
                        case_pushed_in_seg = True

    def _flush(is_pipe: bool, *, skip_case_esac_pop: bool = False) -> None:
        nonlocal cur_after_pipe, in_double_bracket, case_pushed_in_seg
        _end_tok()
        if cur_seg:
            segments.append((list(cur_seg), cur_after_pipe))
            k_idx = 0
            while k_idx < len(cur_seg):
                if cur_seg_quoted[k_idx]:
                    break
                kw = cur_seg[k_idx]
                if kw == "do":
                    if pipe_stack and pipe_stack[-1][0] == "loop" and pipe_stack[-1][2] == "need_do":
                        pipe_stack[-1][2] = "body"
                    k_idx += 1
                    continue
                if kw in {"!", "then", "elif", "else", "coproc"}:
                    k_idx += 1
                    continue
                if kw == "if":
                    pipe_stack.append(["if", cur_after_pipe, ""])
                    k_idx += 1
                    continue
                if kw in {"while", "until"}:
                    pipe_stack.append(["loop", cur_after_pipe, "need_do"])
                    k_idx += 1
                    continue
                if kw in {"for", "select"}:
                    pipe_stack.append(["loop", cur_after_pipe, "need_do"])
                    break
                if kw == "case":
                    if not case_pushed_in_seg:
                        pipe_stack.append(["case", cur_after_pipe, "expect_in"])
                    break
                if kw == "fi" and pipe_stack and pipe_stack[-1][0] == "if":
                    pipe_stack.pop()
                    k_idx += 1
                    continue
                if kw == "done" and pipe_stack and pipe_stack[-1][0] == "loop":
                    pipe_stack.pop()
                    k_idx += 1
                    continue
                if kw == "esac" and not skip_case_esac_pop and pipe_stack and pipe_stack[-1][0] == "case":
                    pipe_stack.pop()
                    k_idx += 1
                    continue
                break
            cur_seg.clear()
            cur_seg_quoted.clear()
            cur_after_pipe = True if is_pipe else (pipe_stack[-1][1] if pipe_stack else False)
        elif is_pipe:
            cur_after_pipe = True
        in_double_bracket = False
        case_pushed_in_seg = False

    while i < n:
        ch = command[i]
        if in_ansi_single:
            if ch == "\\" and i + 1 < n:
                cur_tok.append(ch)
                cur_tok.append(command[i + 1])
                has_tok = True
                i += 2
                continue
            cur_tok.append(ch)
            has_tok = True
            if ch == "'":
                in_ansi_single = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
                has_tok = True
                i += 1
                continue
            cur_tok.append(ch)
            has_tok = True
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                # POSIX 双引号内反斜杠加换行属于续行符，直接删除
                if command[i + 1] == "\n":
                    i += 2
                    continue
                if command[i + 1] in {'"', "\\", "$", "`"}:
                    cur_tok.append(command[i + 1])
                else:
                    cur_tok.append(ch)
                    cur_tok.append(command[i + 1])
                has_tok = True
                i += 2
                continue
            # 双引号内的 $(...)、$((...))、${...}、`...` 拥有独立词法上下文，整段作为原子片段保留
            if ch == "$":
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] == "(":
                        _, a_nxt, _, is_a = _scan_arith_paren(command, nxt2 + 1)
                        if is_a:
                            cur_tok.append(command[i:a_nxt])
                            has_tok = True
                            i = a_nxt
                            continue
                    _, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                    cur_tok.append(command[i:nxt])
                    has_tok = True
                    i = nxt
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    nxt, _ = _scan_param_expansion(command, nxt1 + 1, in_double=True)
                    cur_tok.append(command[i:nxt])
                    has_tok = True
                    i = nxt
                    continue
            if ch == "`":
                j = i + 1
                while j < n:
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if command[j] == "`":
                        j += 1
                        break
                    j += 1
                cur_tok.append(command[i:j])
                has_tok = True
                i = j
                continue
            if ch == '"':
                in_double = False
                has_tok = True
                i += 1
                continue
            cur_tok.append(ch)
            has_tok = True
            i += 1
            continue
        # 引号外
        if ch == "\\" and i + 1 < n:
            # POSIX 引号外反斜杠加换行属于续行符，直接删除以还原被拆开的动词/参数
            if command[i + 1] == "\n":
                i += 2
                continue
            cur_tok.append(command[i + 1])
            has_tok = True
            tok_had_quote = True
            at_word_start = False
            i += 2
            continue
        # Heredoc 重定向 << / <<- / <<< 及进程替换 <( ... )
        if ch == "<":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "<":
                hd, nxt = _parse_heredoc_op(command, i)
                _end_tok()
                cur_seg.append(command[i:nxt].replace("\\\n", ""))
                cur_seg_quoted.append(False)
                if hd is not None:
                    pending_heredocs.append(hd)
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                _end_tok()
                cur_seg.append(command[i:nxt])
                cur_seg_quoted.append(False)
                at_word_start = False
                i = nxt
                continue
        if ch == ">":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                _end_tok()
                cur_seg.append(command[i:nxt])
                cur_seg_quoted.append(False)
                at_word_start = False
                i = nxt
                continue
        if ch == "=" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                _end_tok()
                cur_seg.append(command[i:nxt])
                cur_seg_quoted.append(False)
                at_word_start = False
                i = nxt
                continue
        # ANSI-C 引号 $'...'、本地化双引号 $"..."、算术展开 $((...))、命令替换 $(...)、参数展开 ${...}
        if ch == "$":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "'":
                in_ansi_single = True
                cur_tok.append("$'")
                has_tok = True
                tok_had_quote = True
                at_word_start = False
                i = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == '"':
                in_double = True
                has_tok = True
                tok_had_quote = True
                at_word_start = False
                i = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == "(":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(command, nxt2 + 1)
                    if is_a:
                        cur_tok.append(command[i:a_nxt])
                        has_tok = True
                        at_word_start = False
                        i = a_nxt
                        continue
                _, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                cur_tok.append(command[i:nxt])
                has_tok = True
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "{":
                nxt, _ = _scan_param_expansion(command, nxt1 + 1, in_double=False)
                cur_tok.append(command[i:nxt])
                has_tok = True
                at_word_start = False
                i = nxt
                continue
        if ch == "`":
            j = i + 1
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == "`":
                    j += 1
                    break
                j += 1
            cur_tok.append(command[i:j])
            has_tok = True
            at_word_start = False
            i = j
            continue
        if ch == "'":
            in_single = True
            has_tok = True
            tok_had_quote = True
            at_word_start = False
            i += 1
            continue
        if ch == '"':
            in_double = True
            has_tok = True
            tok_had_quote = True
            at_word_start = False
            i += 1
            continue
        # POSIX 词首 # 注释：忽略至行尾，防止注释中孤立引号破坏后续分词
        if ch == "#" and at_word_start:
            while i < n and command[i] != "\n":
                i += 1
            continue
        if ch in " \t":
            was_in_db = in_double_bracket
            _end_tok()
            if was_in_db and not in_double_bracket and cur_seg and not cur_seg_quoted[0] and cur_seg[0] in {"if", "elif", "while", "until"}:
                _flush(False)
            at_word_start = True
            i += 1
            continue
        if ch == "\n":
            _flush(False)
            at_word_start = True
            i += 1
            if pending_heredocs:
                i, _, _ = _consume_heredocs(command, i, pending_heredocs)
            continue
        if in_double_bracket and ch in "()|&":
            if cur_tok == ["]", "]"] and not tok_had_quote:
                _end_tok()
            elif ch in "()":
                _end_tok()
                cur_seg.append(ch)
                cur_seg_quoted.append(False)
                at_word_start = True
                i += 1
                continue
            else:
                cur_tok.append(ch)
                has_tok = True
                at_word_start = False
                i += 1
                continue
        # 重定向运算符（含 zsh 变体与续行符前瞻）：独立成 token，不按 & 或 | 切段
        if ch in {"<", ">", "&"}:
            nxt1 = _skip_line_cont(command, i + 1)
            if ch == "&" and nxt1 < n and command[nxt1] == ">":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == ">":
                    nxt3 = _skip_line_cont(command, nxt2 + 1)
                    if nxt3 < n and command[nxt3] in {"!", "|"}:
                        _end_tok()
                        cur_seg.append("&>>" + command[nxt3])
                        cur_seg_quoted.append(False)
                        at_word_start = False
                        i = nxt3 + 1
                        continue
                    _end_tok()
                    cur_seg.append("&>>")
                    cur_seg_quoted.append(False)
                    at_word_start = False
                    i = nxt2 + 1
                    continue
                if nxt2 < n and command[nxt2] in {"!", "|"}:
                    _end_tok()
                    cur_seg.append("&>" + command[nxt2])
                    cur_seg_quoted.append(False)
                    at_word_start = False
                    i = nxt2 + 1
                    continue
                _end_tok()
                cur_seg.append("&>")
                cur_seg_quoted.append(False)
                at_word_start = False
                i = nxt1 + 1
                continue
            if ch == ">":
                if nxt1 < n and command[nxt1] in {">", "&"}:
                    c1 = command[nxt1]
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] in {"!", "|"}:
                        _end_tok()
                        cur_seg.append(">" + c1 + command[nxt2])
                        cur_seg_quoted.append(False)
                        at_word_start = False
                        i = nxt2 + 1
                        continue
                    _end_tok()
                    cur_seg.append(">" + c1)
                    cur_seg_quoted.append(False)
                    at_word_start = False
                    i = nxt1 + 1
                    continue
                if nxt1 < n and command[nxt1] in {"|", "!"}:
                    _end_tok()
                    cur_seg.append(">" + command[nxt1])
                    cur_seg_quoted.append(False)
                    at_word_start = False
                    i = nxt1 + 1
                    continue
                _end_tok()
                cur_seg.append(">")
                cur_seg_quoted.append(False)
                at_word_start = False
                i += 1
                continue
            if ch == "<":
                if nxt1 < n and command[nxt1] in {"&", ">"}:
                    _end_tok()
                    cur_seg.append("<" + command[nxt1])
                    cur_seg_quoted.append(False)
                    at_word_start = False
                    i = nxt1 + 1
                    continue
                _end_tok()
                cur_seg.append("<")
                cur_seg_quoted.append(False)
                at_word_start = False
                i += 1
                continue
        # 双字符运算符：&& || |& ;; ;& ;|
        if ch in {"&", "|", ";"}:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and (ch + command[nxt1]) in {"&&", "||", "|&", ";;", ";&", ";|"}:
                op2 = ch + command[nxt1]
                _flush(op2 == "|&")
                if op2 in {";;", ";&", ";|"} and pipe_stack and pipe_stack[-1][0] == "case":
                    pipe_stack[-1][2] = "pat_start"
                at_word_start = True
                i = nxt1 + 1
                continue
            if ch == "|":
                _end_tok()
                if _in_case_pat():
                    pipe_stack[-1][2] = "pat_more"
                    at_word_start = True
                    i += 1
                    continue
            _flush(ch == "|")
            at_word_start = True
            i += 1
            continue
        # 算术命令 ((...))（含 if/for/while/! 等关键字后）与子 shell 分组界定符 ( )
        if ch == "(":
            if not has_tok and not cur_tok and (
                not cur_seg or (not cur_seg_quoted[-1] and cur_seg[-1] in {"if", "elif", "while", "until", "for", "!", "then", "do", "else"})
            ):
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(command, nxt1 + 1)
                    if is_a:
                        cur_seg.append(command[i:a_nxt])
                        cur_seg_quoted.append(False)
                        if cur_seg and not cur_seg_quoted[0] and cur_seg[0] in {"if", "elif", "while", "until", "for"}:
                            _flush(False)
                        at_word_start = True
                        i = a_nxt
                        continue
            _end_tok()
            if _in_case_pat() and pipe_stack[-1][2] == "pat_start":
                pipe_stack[-1][2] = "pat_more"
                at_word_start = True
                i += 1
                continue
            _flush(False)
            pipe_stack.append(["paren", cur_after_pipe, ""])
            at_word_start = True
            i += 1
            continue
        if ch == ")":
            _end_tok()
            if _in_case_pat():
                _flush(False, skip_case_esac_pop=True)
                pipe_stack[-1][2] = "body"
                cur_after_pipe = pipe_stack[-1][1]
                at_word_start = True
                i += 1
                continue
            _flush(False)
            if pipe_stack and pipe_stack[-1][0] == "paren":
                pipe_stack.pop()
            cur_after_pipe = pipe_stack[-1][1] if pipe_stack else False
            at_word_start = True
            i += 1
            continue
        # 命令组保留字 { 与 }：仅在命令位置且独立成词时切段，保留花括号展开如 -{r,f}、参数位置 { / } 与命名 FD 如 {fd}>
        nxt_b = _skip_line_cont(command, i + 1)
        if ch == "{" and at_word_start and _at_cmd_pos() and (nxt_b == n or command[nxt_b] in " \t\n;|&()<>"):
            _flush(False)
            if pipe_stack and pipe_stack[-1][0] == "loop" and pipe_stack[-1][2] == "need_do":
                pipe_stack[-1][0] = "brace"
                pipe_stack[-1][2] = ""
            else:
                pipe_stack.append(["brace", cur_after_pipe, ""])
            at_word_start = True
            i += 1
            continue
        if ch == "}" and at_word_start and _at_cmd_pos(for_close_brace=True) and (nxt_b == n or command[nxt_b] in " \t\n;|&()<>"):
            _flush(False)
            if pipe_stack and pipe_stack[-1][0] == "brace":
                pipe_stack.pop()
            cur_after_pipe = pipe_stack[-1][1] if pipe_stack else False
            at_word_start = True
            i += 1
            continue
        cur_tok.append(ch)
        has_tok = True
        at_word_start = False
        i += 1

    _flush(False)
    return segments


def _scan_balanced_paren_sub(command: str, start: int) -> tuple[str, int, bool]:
    """从 '(' 之后扫描到配对的 ')'（忽略引号、$'...'、${...}、$((...))、((...))、heredoc、词首 # 注释、函数定义头、[[ ... ]]、for/select ... do 与同层级 case ... ) 模式右括号），返回 (内层文本, 下一索引, 是否闭合)。"""
    n = len(command)
    depth = 1
    # case_stack 元素为 [depth, stage, has_leading_paren]，stage ∈ {"expect_word", "expect_in", "pat_start", "pat_more", "body"}
    case_stack: list[list[Any]] = []
    pending_heredocs: list[tuple[str, bool, bool]] = []
    j = start
    sub_single = False
    sub_ansi_single = False
    sub_double = False
    at_word_start = True
    at_cmd_start = True
    just_read_cmd_word = False
    ident_prefix_kind = ""
    time_opt_state = ""
    just_read_for = False
    in_for_header = 0
    just_saw_assign_eq = False
    in_double_bracket = False
    no_cmd_paren_depth = 0
    _CMD_PREFIX_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until"}
    _IDENT_PREFIX_KEYWORDS = {"coproc", "function", "repeat"}

    def _advance_case_word_or_pat() -> None:
        if case_stack and case_stack[-1][0] == depth:
            if case_stack[-1][1] == "expect_word":
                case_stack[-1][1] = "expect_in"
            elif case_stack[-1][1] == "pat_start":
                case_stack[-1][1] = "pat_more"

    def _reset_transient_flags() -> None:
        nonlocal just_read_cmd_word, ident_prefix_kind, time_opt_state, just_read_for, just_saw_assign_eq
        just_read_cmd_word = False
        ident_prefix_kind = ""
        time_opt_state = ""
        just_read_for = False
        just_saw_assign_eq = False

    while j < n and depth > 0:
        c = command[j]
        if sub_ansi_single:
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if c == "'":
                sub_ansi_single = False
            j += 1
            continue
        if sub_single:
            if c == "'":
                sub_single = False
            j += 1
            continue
        if sub_double:
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if c == "$":
                nxt1 = _skip_line_cont(command, j + 1)
                if nxt1 < n and command[nxt1] == "(":
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] == "(":
                        _, a_nxt, _, is_a = _scan_arith_paren(command, nxt2 + 1)
                        if is_a:
                            j = a_nxt
                            continue
                    _, j, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    j, _ = _scan_param_expansion(command, nxt1 + 1, in_double=True)
                    continue
            if c == "`":
                j += 1
                while j < n:
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if command[j] == "`":
                        j += 1
                        break
                    j += 1
                continue
            if c == '"':
                sub_double = False
            j += 1
            continue
        if c == "\\" and j + 1 < n:
            if command[j + 1] == "\n":
                j += 2
                continue
            _advance_case_word_or_pat()
            at_word_start = False
            at_cmd_start = False
            _reset_transient_flags()
            j += 2
            continue
        if c == "<":
            nxt1 = _skip_line_cont(command, j + 1)
            if nxt1 < n and command[nxt1] == "<":
                hd, nxt = _parse_heredoc_op(command, j)
                if hd is not None:
                    pending_heredocs.append(hd)
                at_word_start = False
                at_cmd_start = False
                _reset_transient_flags()
                j = nxt
                continue
            if nxt1 < n and command[nxt1] == "(":
                _advance_case_word_or_pat()
                _, j, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                at_word_start = False
                at_cmd_start = False
                _reset_transient_flags()
                continue
            if nxt1 < n and command[nxt1] in {"&", ">"}:
                _advance_case_word_or_pat()
                at_word_start = True
                at_cmd_start = False
                _reset_transient_flags()
                j = nxt1 + 1
                continue
        if c == ">":
            nxt1 = _skip_line_cont(command, j + 1)
            if nxt1 < n and command[nxt1] == "(":
                _advance_case_word_or_pat()
                _, j, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                at_word_start = False
                at_cmd_start = False
                _reset_transient_flags()
                continue
            if nxt1 < n and command[nxt1] in {">", "&"}:
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                _advance_case_word_or_pat()
                at_word_start = True
                at_cmd_start = False
                _reset_transient_flags()
                j = (nxt2 + 1) if (nxt2 < n and command[nxt2] in {"!", "|"}) else (nxt1 + 1)
                continue
            if nxt1 < n and command[nxt1] in {"|", "!"}:
                _advance_case_word_or_pat()
                at_word_start = True
                at_cmd_start = False
                _reset_transient_flags()
                j = nxt1 + 1
                continue
        if c == "=" and at_word_start:
            nxt1 = _skip_line_cont(command, j + 1)
            if nxt1 < n and command[nxt1] == "(":
                _advance_case_word_or_pat()
                _, j, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                at_word_start = False
                at_cmd_start = False
                _reset_transient_flags()
                continue
        if c == "&":
            nxt1 = _skip_line_cont(command, j + 1)
            if nxt1 < n and command[nxt1] == ">":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == ">":
                    nxt3 = _skip_line_cont(command, nxt2 + 1)
                    j = (nxt3 + 1) if (nxt3 < n and command[nxt3] in {"!", "|"}) else (nxt2 + 1)
                elif nxt2 < n and command[nxt2] in {"!", "|"}:
                    j = nxt2 + 1
                else:
                    j = nxt1 + 1
                _advance_case_word_or_pat()
                at_word_start = True
                at_cmd_start = False
                _reset_transient_flags()
                continue
        if c == "$":
            nxt1 = _skip_line_cont(command, j + 1)
            if nxt1 < n and command[nxt1] == "'":
                _advance_case_word_or_pat()
                sub_ansi_single = True
                at_word_start = False
                at_cmd_start = False
                _reset_transient_flags()
                j = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == "{":
                _advance_case_word_or_pat()
                j, _ = _scan_param_expansion(command, nxt1 + 1, in_double=False)
                at_word_start = False
                at_cmd_start = False
                _reset_transient_flags()
                continue
            if nxt1 < n and command[nxt1] == "(":
                _advance_case_word_or_pat()
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(command, nxt2 + 1)
                    if is_a:
                        at_word_start = False
                        at_cmd_start = False
                        _reset_transient_flags()
                        j = a_nxt
                        continue
                _, j, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                at_word_start = False
                at_cmd_start = False
                _reset_transient_flags()
                continue
        if c == "'":
            _advance_case_word_or_pat()
            sub_single = True
            at_word_start = False
            at_cmd_start = False
            _reset_transient_flags()
            j += 1
            continue
        if c == '"':
            _advance_case_word_or_pat()
            sub_double = True
            at_word_start = False
            at_cmd_start = False
            _reset_transient_flags()
            j += 1
            continue
        if c == "`":
            _advance_case_word_or_pat()
            j += 1
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == "`":
                    j += 1
                    break
                j += 1
            at_word_start = False
            at_cmd_start = False
            _reset_transient_flags()
            continue
        if c == "#" and at_word_start:
            while j < n and command[j] != "\n":
                j += 1
            at_word_start = True
            continue
        # case 分支结束符：;; ;& ;|（支持续行前瞻）将当前层 case 切回 pat_start
        if c == ";":
            nxt_s = _skip_line_cont(command, j + 1)
            if nxt_s < n and command[nxt_s] in {";", "&", "|"}:
                if case_stack and case_stack[-1][0] == depth:
                    case_stack[-1][1] = "pat_start"
                    case_stack[-1][2] = False
                at_word_start = True
                at_cmd_start = no_cmd_paren_depth == 0
                in_for_header = 0
                in_double_bracket = False
                _reset_transient_flags()
                j = nxt_s + 1
                continue
        in_case_pat = bool(case_stack and case_stack[-1][0] == depth and case_stack[-1][1] in {"pat_start", "pat_more"})
        nxt_b = _skip_line_cont(command, j + 1)
        if c == "!" and at_cmd_start and no_cmd_paren_depth == 0 and not in_case_pat and (nxt_b == n or command[nxt_b] in " \t\n;|&()<>"):
            at_word_start = False
            at_cmd_start = True
            _reset_transient_flags()
            j += 1
            continue
        if at_word_start and c not in " \t\n;|&()<>'\"`$\\#{}":
            word_chars: list[str] = []
            w_end = j
            while w_end < n:
                if command[w_end] == "\\" and w_end + 1 < n and command[w_end + 1] == "\n":
                    w_end += 2
                    continue
                if command[w_end] in " \t\n;|&()<>'\"`$\\":
                    break
                word_chars.append(command[w_end])
                w_end += 1
            word = "".join(word_chars)
            is_boundary = w_end == n or command[w_end] in " \t\n;|&()<>"
            in_same_case = bool(case_stack and case_stack[-1][0] == depth)
            case_stage = case_stack[-1][1] if in_same_case else ""
            was_cmd_start = at_cmd_start and no_cmd_paren_depth == 0
            was_ident_kind = ident_prefix_kind
            was_time_state = time_opt_state
            _reset_transient_flags()
            if w_end < n and command[w_end] == "(" and len(word) > 1 and word.endswith("="):
                just_saw_assign_eq = True
            if in_double_bracket:
                if is_boundary and word == "]]":
                    in_double_bracket = False
                at_cmd_start = False
            elif in_same_case and case_stage == "expect_word":
                case_stack[-1][1] = "expect_in"
                at_cmd_start = False
            elif is_boundary and in_same_case and case_stage == "expect_in" and word == "in":
                case_stack[-1][1] = "pat_start"
                case_stack[-1][2] = False
                at_cmd_start = True
            elif in_same_case and case_stage == "pat_start":
                if is_boundary and word == "esac":
                    case_stack.pop()
                    at_cmd_start = False
                else:
                    case_stack[-1][1] = "pat_more"
                    at_cmd_start = False
            elif in_same_case and case_stage == "pat_more":
                at_cmd_start = False
            elif is_boundary and was_cmd_start and word == "[[":
                in_double_bracket = True
                at_cmd_start = False
            elif in_for_header == 1:
                in_for_header = 2
                at_cmd_start = False
            elif is_boundary and in_for_header == 2 and word == "in":
                in_for_header = 0
                at_cmd_start = False
            elif is_boundary and in_for_header == 2 and word == "do":
                in_for_header = 0
                at_cmd_start = True
            elif is_boundary and was_cmd_start and word == "case":
                case_stack.append([depth, "expect_word", False])
                at_cmd_start = False
            elif is_boundary and was_cmd_start and word in {"for", "select"}:
                just_read_for = word == "for"
                in_for_header = 1
                at_cmd_start = False
            elif is_boundary and was_cmd_start and word == "esac" and in_same_case and case_stage == "body":
                case_stack.pop()
                at_cmd_start = False
            elif is_boundary and was_cmd_start and word == "time":
                at_cmd_start = True
                time_opt_state = "any"
            elif is_boundary and was_time_state == "any" and word == "-p":
                at_cmd_start = True
                time_opt_state = "only_dash"
            elif is_boundary and was_time_state in {"any", "only_dash"} and word == "--":
                at_cmd_start = True
            elif is_boundary and was_cmd_start and word in _CMD_PREFIX_KEYWORDS:
                at_cmd_start = True
            elif is_boundary and was_cmd_start and word in _IDENT_PREFIX_KEYWORDS:
                at_cmd_start = True
                ident_prefix_kind = word
            elif is_boundary and was_ident_kind:
                if was_ident_kind == "repeat" or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", word):
                    at_cmd_start = True
                    if was_ident_kind == "function":
                        just_read_cmd_word = True
                else:
                    at_cmd_start = False
            else:
                at_cmd_start = False
                if is_boundary and was_cmd_start:
                    just_read_cmd_word = True
            at_word_start = False
            j = w_end
            continue
        if c == "(":
            if no_cmd_paren_depth > 0:
                no_cmd_paren_depth += 1
                depth += 1
                at_word_start = True
                at_cmd_start = False
                _reset_transient_flags()
                j += 1
                continue
            if just_read_cmd_word and not in_double_bracket:
                k = _skip_line_cont(command, j + 1)
                while k < n and command[k] in " \t":
                    k = _skip_line_cont(command, k + 1)
                if k < n and command[k] == ")":
                    j = k + 1
                    at_word_start = True
                    at_cmd_start = True
                    _reset_transient_flags()
                    continue
            if (at_cmd_start or just_read_for) and not in_case_pat and not in_double_bracket:
                nxt1 = _skip_line_cont(command, j + 1)
                if nxt1 < n and command[nxt1] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(command, nxt1 + 1)
                    if is_a:
                        j = a_nxt
                        at_word_start = True
                        at_cmd_start = False
                        _reset_transient_flags()
                        continue
            # 非命令位置的 '('（数组赋值、[[ ... ]] 分组、extglob、case 模式括号）均不开启命令位置
            if just_saw_assign_eq or in_case_pat or in_double_bracket or not at_cmd_start:
                if case_stack and case_stack[-1][0] == depth and case_stack[-1][1] == "pat_start":
                    case_stack[-1][1] = "pat_more"
                    case_stack[-1][2] = True
                no_cmd_paren_depth = 1
                depth += 1
                at_word_start = True
                at_cmd_start = False
                _reset_transient_flags()
                j += 1
                continue
            depth += 1
            at_word_start = True
            at_cmd_start = True
            in_for_header = 0
            _reset_transient_flags()
        elif c == ")":
            _reset_transient_flags()
            if no_cmd_paren_depth > 0:
                no_cmd_paren_depth -= 1
                depth -= 1
                if (
                    no_cmd_paren_depth == 0
                    and case_stack
                    and case_stack[-1][0] == depth
                    and case_stack[-1][1] in {"pat_start", "pat_more"}
                    and case_stack[-1][2]
                ):
                    case_stack[-1][1] = "body"
                    case_stack[-1][2] = False
                    at_cmd_start = True
                else:
                    at_cmd_start = False
                at_word_start = True
            elif case_stack and case_stack[-1][0] == depth and case_stack[-1][1] in {"pat_start", "pat_more"}:
                case_stack[-1][1] = "body"
                case_stack[-1][2] = False
                at_word_start = True
                at_cmd_start = True
            else:
                depth -= 1
                in_for_header = 0
                if (
                    case_stack
                    and case_stack[-1][0] == depth
                    and case_stack[-1][1] in {"pat_start", "pat_more"}
                    and case_stack[-1][2]
                ):
                    case_stack[-1][1] = "body"
                    case_stack[-1][2] = False
                    at_cmd_start = True
                else:
                    at_cmd_start = False
                at_word_start = True
        elif c == "\n":
            at_word_start = True
            at_cmd_start = no_cmd_paren_depth == 0 and not in_double_bracket
            in_for_header = 0
            _reset_transient_flags()
            j += 1
            if pending_heredocs:
                j, _, _ = _consume_heredocs(command, j, pending_heredocs)
            continue
        elif c in " \t":
            at_word_start = True
            just_saw_assign_eq = False
        elif c == "|" and case_stack and case_stack[-1][0] == depth and case_stack[-1][1] in {"pat_start", "pat_more"}:
            case_stack[-1][1] = "pat_more"
            at_word_start = True
            at_cmd_start = False
            _reset_transient_flags()
        elif c in ";&|":
            at_word_start = True
            if not in_double_bracket:
                at_cmd_start = no_cmd_paren_depth == 0
                in_for_header = 0
            else:
                at_cmd_start = False
            _reset_transient_flags()
        elif c == "{" and at_word_start and (nxt_b == n or command[nxt_b] in " \t\n;|&()<>"):
            if case_stack and case_stack[-1][0] == depth and case_stack[-1][1] in {"expect_word", "pat_start"}:
                _advance_case_word_or_pat()
                at_word_start = True
                at_cmd_start = False
            else:
                at_word_start = True
                at_cmd_start = no_cmd_paren_depth == 0 and not in_double_bracket
            _reset_transient_flags()
        elif c == "}" and at_word_start and (nxt_b == n or command[nxt_b] in " \t\n;|&()<>"):
            if case_stack and case_stack[-1][0] == depth and case_stack[-1][1] in {"expect_word", "pat_start"}:
                _advance_case_word_or_pat()
            at_word_start = True
            at_cmd_start = False
            _reset_transient_flags()
        elif c in "<>":
            _advance_case_word_or_pat()
            at_word_start = True
            at_cmd_start = False
            _reset_transient_flags()
        else:
            _advance_case_word_or_pat()
            at_word_start = False
            at_cmd_start = False
            _reset_transient_flags()
        j += 1
    closed = depth == 0
    inner = command[start : j - 1 if closed else j].strip()
    return inner, j, closed


_ARITH_TOK_RE = re.compile(
    r"\s*(?:"
    r"(?P<num>0[xX][0-9a-fA-F]+|\d+)"
    r"|(?P<ident>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<incdec>\+\+|--)"
    r"|(?P<op><<=|>>=|<<|>>|\*\*|[+\-*/%&|^!<>=]=|&&|\|\||[+\-*/%&|^~!=<>?:,])"
    r"|(?P<lparen>\()"
    r"|(?P<rparen>\))"
    r")"
)


_ARITH_RISKY_CMD_NAMES = {
    "rm", "srm", "unlink", "rmdir", "sh", "bash", "zsh", "dash", "ksh",
    "eval", "find", "xargs", "git", "curl", "wget", "sudo", "doas", "su",
}
_ARITH_UNARY_OPS = {"+", "-", "~", "!"}


def _looks_like_pure_arith_expr(expr: str) -> bool:
    """判断独立 ((...)) 内部文本是否为纯 Bash/Zsh 算术表达式（不含相邻操作数、路径、引号或命令分隔符），避免 (( rm - 1 )) / (( a | sh )) 误报。"""
    s = expr.strip()
    if not s:
        return True
    pos = 0
    n = len(s)
    prev_kind = ""
    prev_val = ""
    depth = 0
    tokens_seen: list[tuple[str, str]] = []
    while pos < n:
        m = _ARITH_TOK_RE.match(s, pos)
        if not m:
            return False
        kind = m.lastgroup or ""
        val = m.group(kind)
        if kind in {"num", "ident"}:
            if prev_kind in {"num", "ident", "rparen"}:
                return False
        elif kind == "lparen":
            if prev_kind in {"num", "ident", "rparen"}:
                return False
            depth += 1
        elif kind == "rparen":
            if depth <= 0 or prev_kind in {"", "op", "lparen"}:
                return False
            depth -= 1
        elif kind == "op":
            if prev_kind in {"", "op", "lparen"} and val not in _ARITH_UNARY_OPS:
                return False
            # 拒绝如 (( rm / x )) 等删除命令后紧跟 '/' 的歧义形式
            if val == "/" and prev_kind == "ident" and prev_val.lower() in {"rm", "srm", "unlink", "rmdir"}:
                return False
        tokens_seen.append((kind, val))
        prev_kind = kind
        prev_val = val
        pos = m.end()
    if depth != 0 or prev_kind not in {"num", "ident", "rparen", "incdec"}:
        return False
    if len(tokens_seen) < 2:
        return False
    if tokens_seen[0][0] == "ident" and tokens_seen[0][1].lower() in _ARITH_RISKY_CMD_NAMES:
        if len(tokens_seen) == 2 and tokens_seen[1][0] == "incdec":
            return True
        if len(tokens_seen) == 3 and tokens_seen[1][0] == "op" and tokens_seen[2][0] == "num":
            return True
        return False
    return True


def _extract_nested_substitutions(command: str) -> list[str]:
    """提取命令中的 $(...)、`...`、<( ... )、>( ... )、=( ... ) 嵌套子命令（跟踪单双引号、$'...'、${...}、$((...))、((...))、heredoc、续行与词首 # 注释）。"""
    nested: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    in_ansi_single = False
    in_double = False
    at_word_start = True
    bang_at_word_start = False
    extglob_paren_depth = 0
    pending_heredocs: list[tuple[str, bool, bool]] = []
    while i < n:
        ch = command[i]
        if in_ansi_single:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_ansi_single = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
                at_word_start = False
                i += 1
                continue
            if ch == "$":
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] == "(":
                        _, a_nxt, _, is_a = _scan_arith_paren(command, nxt2 + 1, out_nested=nested)
                        if is_a:
                            i = a_nxt
                            continue
                    inner, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                    if inner:
                        nested.append(inner)
                    i = nxt
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    i, _ = _scan_param_expansion(command, nxt1 + 1, in_double=True, out_nested=nested)
                    continue
            if ch == "`":
                start = i + 1
                j = start
                while j < n:
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if command[j] == "`":
                        break
                    j += 1
                raw_inner = command[start:j].strip()
                if raw_inner:
                    nested.append(re.sub(r'\\([$`\\"])', r"\1", raw_inner))
                i = j + 1
                continue
            i += 1
            continue
        # 引号外
        if ch == "\\" and i + 1 < n:
            if command[i + 1] == "\n":
                i += 2
                continue
            at_word_start = False
            i += 2
            continue
        if ch == "<":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "<":
                hd, nxt = _parse_heredoc_op(command, i)
                if hd is not None:
                    pending_heredocs.append(hd)
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "(":
                inner, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner:
                    nested.append(inner)
                at_word_start = False
                i = nxt
                continue
        if ch == ">":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                inner, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner:
                    nested.append(inner)
                at_word_start = False
                i = nxt
                continue
        if ch == "=" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                inner, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner:
                    nested.append(inner)
                at_word_start = False
                i = nxt
                continue
        if ch == "#" and at_word_start:
            while i < n and command[i] != "\n":
                i += 1
            at_word_start = True
            continue
        if ch == "\n":
            at_word_start = True
            i += 1
            if pending_heredocs:
                i, _, _ = _consume_heredocs(command, i, pending_heredocs, out_nested=nested)
            continue
        if ch == "(" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                a_inner, a_nxt, _, is_a = _scan_arith_paren(command, nxt1 + 1, out_nested=nested)
                if is_a:
                    # 兼容 POSIX sh 中 ((cmd)) 双重子 shell：仅当内层不是纯算术表达式时才交由外层递归检查
                    a_stripped = a_inner.strip()
                    if a_stripped and not _looks_like_pure_arith_expr(a_stripped):
                        nested.append(a_stripped)
                    at_word_start = True
                    i = a_nxt
                    continue
        if ch == "$":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "'":
                in_ansi_single = True
                at_word_start = False
                i = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == "{":
                i, _ = _scan_param_expansion(command, nxt1 + 1, in_double=False, out_nested=nested)
                at_word_start = False
                continue
            if nxt1 < n and command[nxt1] == "(":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    _, a_nxt, _, is_a = _scan_arith_paren(command, nxt2 + 1, out_nested=nested)
                    if is_a:
                        at_word_start = False
                        i = a_nxt
                        continue
                inner, nxt, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner:
                    nested.append(inner)
                at_word_start = False
                i = nxt
                continue
        if ch == "'":
            in_single = True
            at_word_start = False
            i += 1
            continue
        if ch == '"':
            in_double = True
            at_word_start = False
            i += 1
            continue
        if ch == "`":
            start = i + 1
            j = start
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == "`":
                    break
                j += 1
            raw_inner = command[start:j].strip()
            if raw_inner:
                nested.append(re.sub(r"\\([$`\\])", r"\1", raw_inner))
            at_word_start = False
            i = j + 1
            continue
        if ch == "(":
            prev_ch = command[i - 1] if i > 0 else ""
            if not at_word_start and (
                prev_ch in {"@", "?", "*", "+"}
                or (prev_ch == "!" and not bang_at_word_start)
            ):
                extglob_paren_depth += 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == ")":
            if extglob_paren_depth > 0:
                extglob_paren_depth -= 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == "{" and at_word_start:
            nxt_b = _skip_line_cont(command, i + 1)
            at_word_start = nxt_b == n or command[nxt_b] in " \t\n;|&()<>"
            bang_at_word_start = False
        elif ch in " \t;|&<>":
            at_word_start = True
            bang_at_word_start = False
        else:
            bang_at_word_start = ch == "!" and at_word_start
            at_word_start = False
        i += 1
    return nested


def _has_ansi_c_quoting(command: str) -> bool:
    """检测未在普通单双引号、heredoc 正文或词首 # 注释内的 $'...' ANSI-C 转义引号及跨 Shell 歧义 heredoc 定界符（递归检查命令替换、参数展开与反引号）。"""
    n = len(command)
    i = 0
    in_single = False
    in_double = False
    at_word_start = True
    bang_at_word_start = False
    extglob_paren_depth = 0
    pending_heredocs: list[tuple[str, bool, bool]] = []
    while i < n:
        ch = command[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$":
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] == "(":
                        sub_nested_a: list[str] = []
                        ansi_a = [False]
                        _, a_nxt, _, is_a = _scan_arith_paren(
                            command, nxt2 + 1, out_nested=sub_nested_a, ansi_c_flag=ansi_a
                        )
                        if is_a:
                            if ansi_a[0] or any(_has_ansi_c_quoting(s) for s in sub_nested_a):
                                return True
                            i = a_nxt
                            continue
                    inner, i, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                    if inner and _has_ansi_c_quoting(inner):
                        return True
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    sub_nested: list[str] = []
                    ansi_flag = [False]
                    i, _ = _scan_param_expansion(
                        command, nxt1 + 1, in_double=True, out_nested=sub_nested, ansi_c_flag=ansi_flag
                    )
                    if ansi_flag[0] or any(_has_ansi_c_quoting(s) for s in sub_nested):
                        return True
                    continue
            if ch == "`":
                bt_start = i + 1
                j = bt_start
                while j < n:
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if command[j] == "`":
                        break
                    j += 1
                raw_inner = command[bt_start:j].strip()
                if raw_inner:
                    unescaped = re.sub(r'\\([$`\\"])', r"\1", raw_inner)
                    folded, _ = fold_shell_line_continuations(unescaped)
                    if _has_ansi_c_quoting(folded):
                        return True
                i = j + 1 if j < n else j
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if command[i + 1] == "\n":
                i += 2
                continue
            at_word_start = False
            i += 2
            continue
        if ch == "<":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "<":
                hd, nxt = _parse_heredoc_op(command, i)
                raw_op = command[i:nxt].replace("\\\n", "")
                if _heredoc_op_has_unquoted_dollar_quote(raw_op):
                    return True
                if hd is not None:
                    pending_heredocs.append(hd)
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "(":
                inner, i, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner and _has_ansi_c_quoting(inner):
                    return True
                at_word_start = False
                continue
        if ch == ">":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                inner, i, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner and _has_ansi_c_quoting(inner):
                    return True
                at_word_start = False
                continue
        if ch == "=" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                inner, i, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner and _has_ansi_c_quoting(inner):
                    return True
                at_word_start = False
                continue
        if ch == "#" and at_word_start:
            while i < n and command[i] != "\n":
                i += 1
            at_word_start = True
            continue
        if ch == "\n":
            at_word_start = True
            i += 1
            if pending_heredocs:
                i, _, found_hd = _consume_heredocs(command, i, pending_heredocs, check_ansi_c=True)
                if found_hd:
                    return True
            continue
        if ch == "(" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                sub_nested_a = []
                ansi_a = [False]
                _, a_nxt, _, is_a = _scan_arith_paren(
                    command, nxt1 + 1, out_nested=sub_nested_a, ansi_c_flag=ansi_a
                )
                if is_a:
                    if ansi_a[0] or any(_has_ansi_c_quoting(s) for s in sub_nested_a):
                        return True
                    at_word_start = True
                    i = a_nxt
                    continue
        if ch == "$":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "'":
                return True
            if nxt1 < n and command[nxt1] == "(":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    sub_nested_a = []
                    ansi_a = [False]
                    _, a_nxt, _, is_a = _scan_arith_paren(
                        command, nxt2 + 1, out_nested=sub_nested_a, ansi_c_flag=ansi_a
                    )
                    if is_a:
                        if ansi_a[0] or any(_has_ansi_c_quoting(s) for s in sub_nested_a):
                            return True
                        at_word_start = False
                        i = a_nxt
                        continue
                inner, i, _ = _scan_balanced_paren_sub(command, nxt1 + 1)
                if inner and _has_ansi_c_quoting(inner):
                    return True
                at_word_start = False
                continue
            if nxt1 < n and command[nxt1] == "{":
                sub_nested = []
                ansi_flag = [False]
                i, _ = _scan_param_expansion(
                    command, nxt1 + 1, in_double=False, out_nested=sub_nested, ansi_c_flag=ansi_flag
                )
                if ansi_flag[0] or any(_has_ansi_c_quoting(s) for s in sub_nested):
                    return True
                at_word_start = False
                continue
        if ch == "`":
            bt_start = i + 1
            j = bt_start
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == "`":
                    break
                j += 1
            raw_inner = command[bt_start:j].strip()
            if raw_inner:
                unescaped = re.sub(r"\\([$`\\])", r"\1", raw_inner)
                folded, _ = fold_shell_line_continuations(unescaped)
                if _has_ansi_c_quoting(folded):
                    return True
            at_word_start = False
            i = j + 1 if j < n else j
            continue
        if ch == "'":
            in_single = True
            at_word_start = False
            bang_at_word_start = False
        elif ch == '"':
            in_double = True
            at_word_start = False
            bang_at_word_start = False
        elif ch == "(":
            prev_ch = command[i - 1] if i > 0 else ""
            if not at_word_start and (
                prev_ch in {"@", "?", "*", "+"}
                or (prev_ch == "!" and not bang_at_word_start)
            ):
                extglob_paren_depth += 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == ")":
            if extglob_paren_depth > 0:
                extglob_paren_depth -= 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == "{" and at_word_start:
            nxt_b = _skip_line_cont(command, i + 1)
            at_word_start = nxt_b == n or command[nxt_b] in " \t\n;|&()<>"
            bang_at_word_start = False
        elif ch in " \t;|&<>":
            at_word_start = True
            bang_at_word_start = False
        else:
            bang_at_word_start = ch == "!" and at_word_start
            at_word_start = False
        i += 1
    return False


def _fold_backtick_cont(command: str, start: int) -> tuple[str, int, bool]:
    """从反引号后开始折叠外层 POSIX 续行符 (奇数个 \\ 加 \\n) 直至配对反引号，保留内部反斜杠交由解转义后的内层扫描折叠，返回 (折叠片段含闭合反引号, 下一索引, 未闭合且末尾为续行符)。"""
    out: list[str] = ["`"]
    n = len(command)
    j = start
    ended_cont = False
    while j < n:
        ch = command[j]
        ended_cont = False
        if ch == "\\":
            m = 0
            while j + m < n and command[j + m] == "\\":
                m += 1
            if j + m < n and command[j + m] == "\n":
                if m % 2 == 1:
                    if m > 1:
                        out.append("\\" * (m - 1))
                    ended_cont = True
                    j += m + 1
                    continue
                out.append("\\" * m)
                out.append("\n")
                j += m + 1
                continue
            out.append("\\" * m)
            j += m
            if m % 2 == 1 and j < n:
                out.append(command[j])
                j += 1
            continue
        out.append(ch)
        if ch == "`":
            return "".join(out), j + 1, False
        j += 1
    return "".join(out), n, ended_cont


def _fold_arith_body(body: str, *, allow_comments: bool = False) -> tuple[str, bool]:
    """折叠算术表达式 $((...)) / ((...)) 内部 POSIX 续行符 (\\\n)（按 POSIX 类双引号规则不以单双引号屏蔽展开；独立 ((...)) 保留词首 # 注释），不将位左移 '<<' 误判为 heredoc。"""
    out: list[str] = []
    n = len(body)
    i = 0
    at_word_start = True
    ended_cont = False
    while i < n:
        ch = body[i]
        ended_cont = False
        if ch == "\\" and i + 1 < n:
            if body[i + 1] == "\n":
                ended_cont = True
                i += 2
                continue
            out.append(ch)
            out.append(body[i + 1])
            at_word_start = False
            i += 2
            continue
        if allow_comments and ch == "#" and at_word_start:
            while i < n and body[i] != "\n":
                if body[i] == "`":
                    seg, i, sub_cont = _fold_backtick_cont(body, i + 1)
                    out.append(seg)
                    ended_cont = sub_cont
                    continue
                if body[i] == "$":
                    nxt1 = _skip_line_cont(body, i + 1)
                    if nxt1 < n and body[nxt1] == "(":
                        nxt2 = _skip_line_cont(body, nxt1 + 1)
                        if nxt2 < n and body[nxt2] == "(":
                            a_raw, a_nxt, a_closed, is_a = _scan_arith_paren(body, nxt2 + 1)
                            if is_a:
                                a_folded, a_cont = _fold_arith_body(a_raw, allow_comments=False)
                                out.append("$((")
                                out.append(a_folded)
                                if a_closed:
                                    out.append("))")
                                else:
                                    ended_cont = a_cont
                                i = a_nxt
                                continue
                        _, nxt, closed = _scan_balanced_paren_sub(body, nxt1 + 1)
                        inner_raw = body[nxt1 + 1 : nxt - 1 if closed else nxt]
                        inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                        out.append("$(")
                        out.append(inner_folded)
                        if closed:
                            out.append(")")
                        else:
                            ended_cont = inner_cont
                        i = nxt
                        continue
                    if nxt1 < n and body[nxt1] == "{":
                        seg, i, sub_cont = _fold_param_cont(body, nxt1 + 1, in_double=True)
                        out.append(seg)
                        ended_cont = sub_cont
                        continue
                out.append(body[i])
                i += 1
            at_word_start = True
            continue
        if ch == "$":
            nxt1 = _skip_line_cont(body, i + 1)
            if nxt1 < n and body[nxt1] == "(":
                nxt2 = _skip_line_cont(body, nxt1 + 1)
                if nxt2 < n and body[nxt2] == "(":
                    a_raw, a_nxt, a_closed, is_a = _scan_arith_paren(body, nxt2 + 1)
                    if is_a:
                        a_folded, a_cont = _fold_arith_body(a_raw, allow_comments=False)
                        out.append("$((")
                        out.append(a_folded)
                        if a_closed:
                            out.append("))")
                        else:
                            ended_cont = a_cont
                        at_word_start = False
                        i = a_nxt
                        continue
                _, nxt, closed = _scan_balanced_paren_sub(body, nxt1 + 1)
                inner_raw = body[nxt1 + 1 : nxt - 1 if closed else nxt]
                inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                out.append("$(")
                out.append(inner_folded)
                if closed:
                    out.append(")")
                else:
                    ended_cont = inner_cont
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and body[nxt1] == "{":
                seg, i, sub_cont = _fold_param_cont(body, nxt1 + 1, in_double=True)
                out.append(seg)
                ended_cont = sub_cont
                at_word_start = False
                continue
        if ch == "`":
            seg, i, sub_cont = _fold_backtick_cont(body, i + 1)
            out.append(seg)
            ended_cont = sub_cont
            at_word_start = False
            continue
        out.append(ch)
        if ch in " \t\n;|&({":
            at_word_start = True
        else:
            at_word_start = False
        i += 1
    return "".join(out), ended_cont


def _fold_param_cont(command: str, start: int, *, in_double: bool) -> tuple[str, int, bool]:
    """从 '${' 后开始折叠内部 POSIX 续行符 (\\\n) 直至配对 '}'，返回 (折叠片段含 '${', 下一索引, 未闭合且末尾为续行符)。"""
    out: list[str] = ["${"]
    n = len(command)
    i = start
    p_depth = 1
    p_single = False
    p_ansi_single = False
    p_double = False
    ended_cont = False
    while i < n and p_depth > 0:
        pc = command[i]
        ended_cont = False
        if p_ansi_single:
            if pc == "\\" and i + 1 < n:
                out.append(pc)
                out.append(command[i + 1])
                i += 2
                continue
            out.append(pc)
            if pc == "'":
                p_ansi_single = False
            i += 1
            continue
        if p_single:
            out.append(pc)
            if pc == "'":
                p_single = False
            i += 1
            continue
        if p_double:
            if pc == "\\" and i + 1 < n:
                if command[i + 1] == "\n":
                    ended_cont = True
                    i += 2
                    continue
                out.append(pc)
                out.append(command[i + 1])
                i += 2
                continue
            if pc == "$":
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                    inner_raw = command[nxt1 + 1 : nxt - 1 if closed else nxt]
                    inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                    out.append("$(")
                    out.append(inner_folded)
                    if closed:
                        out.append(")")
                    else:
                        ended_cont = inner_cont
                    i = nxt
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    seg, i, sub_cont = _fold_param_cont(command, nxt1 + 1, in_double=True)
                    out.append(seg)
                    ended_cont = sub_cont
                    continue
            if pc == "`":
                seg, i, sub_cont = _fold_backtick_cont(command, i + 1)
                out.append(seg)
                ended_cont = sub_cont
                continue
            out.append(pc)
            if pc == '"':
                p_double = False
            i += 1
            continue
        if pc == "\\" and i + 1 < n:
            if command[i + 1] == "\n":
                ended_cont = True
                i += 2
                continue
            out.append(pc)
            out.append(command[i + 1])
            i += 2
            continue
        if pc == "$":
            nxt1 = _skip_line_cont(command, i + 1)
            if not in_double and nxt1 < n and command[nxt1] == "'":
                p_ansi_single = True
                out.append("$'")
                i = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                inner_raw = command[nxt1 + 1 : nxt - 1 if closed else nxt]
                inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                out.append("$(")
                out.append(inner_folded)
                if closed:
                    out.append(")")
                else:
                    ended_cont = inner_cont
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "{":
                p_depth += 1
                out.append("${")
                i = nxt1 + 1
                continue
        if pc == "`":
            seg, i, sub_cont = _fold_backtick_cont(command, i + 1)
            out.append(seg)
            ended_cont = sub_cont
            continue
        if not in_double and pc == "'":
            p_single = True
            out.append(pc)
            i += 1
            continue
        if pc == '"':
            p_double = True
            out.append(pc)
            i += 1
            continue
        out.append(pc)
        if pc == "}":
            p_depth -= 1
        i += 1
    return "".join(out), i, (p_depth > 0 and ended_cont)


def _fold_heredoc_op_text(raw: str) -> str:
    """折叠 heredoc 重定向符及定界符片段中非单引号内的 POSIX 续行符 (\\\n)。"""
    out: list[str] = []
    n = len(raw)
    i = 0
    in_sq = False
    in_ansi_sq = False
    in_dq = False
    while i < n:
        ch = raw[i]
        if in_ansi_sq:
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(raw[i + 1])
                i += 2
                continue
            out.append(ch)
            if ch == "'":
                in_ansi_sq = False
            i += 1
            continue
        if in_sq:
            out.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                if raw[i + 1] == "\n":
                    i += 2
                    continue
                out.append(ch)
                out.append(raw[i + 1])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if raw[i + 1] == "\n":
                i += 2
                continue
            out.append(ch)
            out.append(raw[i + 1])
            i += 2
            continue
        if ch == "$":
            nxt_q = _skip_line_cont(raw, i + 1)
            if nxt_q < n and raw[nxt_q] == "'":
                in_ansi_sq = True
                out.append("$'")
                i = nxt_q + 1
                continue
            if nxt_q < n and raw[nxt_q] == '"':
                in_dq = True
                out.append('$"')
                i = nxt_q + 1
                continue
        if ch == "'":
            in_sq = True
        elif ch == '"':
            in_dq = True
        out.append(ch)
        i += 1
    return "".join(out)


def _fold_unquoted_heredoc_body(body: str) -> str:
    """折叠无引号定界符 heredoc 正文及其内 $(...)、${...}、`...` 中的 POSIX 续行符 (\\\n)。"""
    out: list[str] = []
    n = len(body)
    i = 0
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            if body[i + 1] == "\n":
                i += 2
                continue
            out.append(ch)
            out.append(body[i + 1])
            i += 2
            continue
        if ch == "$":
            nxt1 = _skip_line_cont(body, i + 1)
            if nxt1 < n and body[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(body, nxt1 + 1)
                inner_raw = body[nxt1 + 1 : nxt - 1 if closed else nxt]
                inner_folded, _ = fold_shell_line_continuations(inner_raw)
                out.append("$(")
                out.append(inner_folded)
                if closed:
                    out.append(")")
                i = nxt
                continue
            if nxt1 < n and body[nxt1] == "{":
                seg, i, _ = _fold_param_cont(body, nxt1 + 1, in_double=True)
                out.append(seg)
                continue
        if ch == "`":
            seg, i, _ = _fold_backtick_cont(body, i + 1)
            out.append(seg)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def fold_shell_line_continuations(command: str) -> tuple[str, bool]:
    """词法感知折叠 POSIX 续行符 (\\\n)：仅在非注释、非单引号（含 $'...'）与非引用 heredoc 正文内折叠，正确处理多字符前瞻及双引号、反引号、参数展开、命令替换与无引号 heredoc 嵌套，返回 (折叠后文本, 末尾是否为有效续行符)。"""
    out: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    in_ansi_single = False
    in_double = False
    at_word_start = True
    bang_at_word_start = False
    extglob_paren_depth = 0
    pending_heredocs: list[tuple[str, bool, bool]] = []
    ended_with_cont = False
    while i < n:
        ch = command[i]
        ended_with_cont = False
        if in_ansi_single:
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(command[i + 1])
                i += 2
                continue
            out.append(ch)
            if ch == "'":
                in_ansi_single = False
            i += 1
            continue
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                if command[i + 1] == "\n":
                    ended_with_cont = True
                    i += 2
                    continue
                out.append(ch)
                out.append(command[i + 1])
                i += 2
                continue
            if ch == "$":
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] == "(":
                        a_raw, a_nxt, a_closed, is_a = _scan_arith_paren(command, nxt2 + 1)
                        if is_a:
                            a_folded, a_cont = _fold_arith_body(a_raw)
                            out.append("$((")
                            out.append(a_folded)
                            if a_closed:
                                out.append("))")
                            else:
                                ended_with_cont = a_cont
                            i = a_nxt
                            continue
                    _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                    inner_raw = command[nxt1 + 1 : nxt - 1 if closed else nxt]
                    inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                    out.append("$(")
                    out.append(inner_folded)
                    if closed:
                        out.append(")")
                    else:
                        ended_with_cont = inner_cont
                    i = nxt
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    seg, i, sub_cont = _fold_param_cont(command, nxt1 + 1, in_double=True)
                    out.append(seg)
                    ended_with_cont = sub_cont
                    continue
            if ch == "`":
                seg, i, sub_cont = _fold_backtick_cont(command, i + 1)
                out.append(seg)
                ended_with_cont = sub_cont
                continue
            out.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        # 引号外
        if ch == "\\" and i + 1 < n:
            if command[i + 1] == "\n":
                ended_with_cont = True
                i += 2
                continue
            out.append(ch)
            out.append(command[i + 1])
            at_word_start = False
            i += 2
            continue
        if ch == "#" and at_word_start:
            while i < n and command[i] != "\n":
                out.append(command[i])
                i += 1
            at_word_start = True
            continue
        if ch == "<":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "<":
                hd, nxt = _parse_heredoc_op(command, i)
                out.append(_fold_heredoc_op_text(command[i:nxt]))
                if hd is not None:
                    pending_heredocs.append(hd)
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                inner_raw = command[nxt1 + 1 : nxt - 1 if closed else nxt]
                inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                out.append("<(")
                out.append(inner_folded)
                if closed:
                    out.append(")")
                else:
                    ended_with_cont = inner_cont
                at_word_start = False
                i = nxt
                continue
        if ch == ">":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                inner_raw = command[nxt1 + 1 : nxt - 1 if closed else nxt]
                inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                out.append(">(")
                out.append(inner_folded)
                if closed:
                    out.append(")")
                else:
                    ended_with_cont = inner_cont
                at_word_start = False
                i = nxt
                continue
        if ch == "=" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                inner_raw = command[nxt1 + 1 : nxt - 1 if closed else nxt]
                inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                out.append("=(")
                out.append(inner_folded)
                if closed:
                    out.append(")")
                else:
                    ended_with_cont = inner_cont
                at_word_start = False
                i = nxt
                continue
        if ch == "\n":
            out.append(ch)
            at_word_start = True
            i += 1
            if pending_heredocs:
                queue = list(pending_heredocs)
                pending_heredocs.clear()
                for delim, strip_tabs, quoted in queue:
                    body_chunks: list[str] = []
                    delim_chunk = ""
                    while i < n:
                        nl = command.find("\n", i)
                        if nl == -1:
                            line = command[i:]
                            raw_line = line
                            i = n
                        else:
                            line = command[i:nl]
                            raw_line = command[i : nl + 1]
                            i = nl + 1
                        cmp_line = line.lstrip("\t") if strip_tabs else line
                        if cmp_line == delim:
                            delim_chunk = raw_line
                            break
                        body_chunks.append(raw_line)
                    body_text = "".join(body_chunks)
                    if not quoted and body_text:
                        out.append(_fold_unquoted_heredoc_body(body_text))
                    else:
                        out.append(body_text)
                    if delim_chunk:
                        out.append(delim_chunk)
            continue
        if ch == "(" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                a_raw, a_nxt, a_closed, is_a = _scan_arith_paren(command, nxt1 + 1)
                if is_a:
                    a_folded, a_cont = _fold_arith_body(a_raw, allow_comments=True)
                    out.append("((")
                    out.append(a_folded)
                    if a_closed:
                        out.append("))")
                    else:
                        ended_with_cont = a_cont
                    at_word_start = True
                    i = a_nxt
                    continue
        if ch == "$":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "'":
                in_ansi_single = True
                out.append("$'")
                at_word_start = False
                i = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == "(":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    a_raw, a_nxt, a_closed, is_a = _scan_arith_paren(command, nxt2 + 1)
                    if is_a:
                        a_folded, a_cont = _fold_arith_body(a_raw)
                        out.append("$((")
                        out.append(a_folded)
                        if a_closed:
                            out.append("))")
                        else:
                            ended_with_cont = a_cont
                        at_word_start = False
                        i = a_nxt
                        continue
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                inner_raw = command[nxt1 + 1 : nxt - 1 if closed else nxt]
                inner_folded, inner_cont = fold_shell_line_continuations(inner_raw)
                out.append("$(")
                out.append(inner_folded)
                if closed:
                    out.append(")")
                else:
                    ended_with_cont = inner_cont
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "{":
                seg, i, sub_cont = _fold_param_cont(command, nxt1 + 1, in_double=False)
                out.append(seg)
                ended_with_cont = sub_cont
                at_word_start = False
                continue
        if ch == "`":
            seg, i, sub_cont = _fold_backtick_cont(command, i + 1)
            out.append(seg)
            ended_with_cont = sub_cont
            at_word_start = False
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            at_word_start = False
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            at_word_start = False
            i += 1
            continue
        out.append(ch)
        if ch == "(":
            prev_ch = command[i - 1] if i > 0 else ""
            if not at_word_start and (
                prev_ch in {"@", "?", "*", "+"}
                or (prev_ch == "!" and not bang_at_word_start)
            ):
                extglob_paren_depth += 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == ")":
            if extglob_paren_depth > 0:
                extglob_paren_depth -= 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == "{" and at_word_start:
            nxt_b = _skip_line_cont(command, i + 1)
            at_word_start = nxt_b == n or command[nxt_b] in " \t\n;|&()<>"
            bang_at_word_start = False
        elif ch in " \t;|&<>":
            at_word_start = True
            bang_at_word_start = False
        else:
            bang_at_word_start = ch == "!" and at_word_start
            at_word_start = False
        i += 1
    return "".join(out), ended_with_cont


def _scan_shell_context_state(command: str) -> tuple[bool, int]:
    """扫描交互式 Shell 流末尾的上下文状态，返回 (是否存在未闭合上下文, 最后一个顶层安全换行之后的偏移)。"""
    n = len(command)
    i = 0
    in_single = False
    in_ansi_single = False
    in_double = False
    at_word_start = True
    bang_at_word_start = False
    extglob_paren_depth = 0
    pending_heredocs: list[tuple[str, bool, bool]] = []
    last_top_nl = 0
    while i < n:
        ch = command[i]
        if in_ansi_single:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_ansi_single = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$":
                nxt1 = _skip_line_cont(command, i + 1)
                if nxt1 < n and command[nxt1] == "(":
                    nxt2 = _skip_line_cont(command, nxt1 + 1)
                    if nxt2 < n and command[nxt2] == "(":
                        _, a_nxt, a_closed, is_a = _scan_arith_paren(command, nxt2 + 1)
                        if is_a:
                            if not a_closed:
                                return True, last_top_nl
                            i = a_nxt
                            continue
                    _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                    if not closed:
                        return True, last_top_nl
                    i = nxt
                    continue
                if nxt1 < n and command[nxt1] == "{":
                    nxt, closed = _scan_param_expansion(command, nxt1 + 1, in_double=True)
                    if not closed:
                        return True, last_top_nl
                    i = nxt
                    continue
            if ch == "`":
                j = i + 1
                closed = False
                while j < n:
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if command[j] == "`":
                        closed = True
                        j += 1
                        break
                    j += 1
                if not closed:
                    return True, last_top_nl
                i = j
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            at_word_start = False
            continue
        if ch == "<":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "<":
                hd, nxt = _parse_heredoc_op(command, i)
                if hd is not None:
                    pending_heredocs.append(hd)
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                if not closed:
                    return True, last_top_nl
                at_word_start = False
                i = nxt
                continue
        if ch == ">":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                if not closed:
                    return True, last_top_nl
                at_word_start = False
                i = nxt
                continue
        if ch == "=" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                if not closed:
                    return True, last_top_nl
                at_word_start = False
                i = nxt
                continue
        if ch == "#" and at_word_start:
            while i < n and command[i] != "\n":
                i += 1
            at_word_start = True
            continue
        if ch == "\n":
            at_word_start = True
            i += 1
            if pending_heredocs:
                i, all_closed, _ = _consume_heredocs(
                    command, i, pending_heredocs, require_trailing_nl=True
                )
                if not all_closed:
                    return True, last_top_nl
            last_top_nl = i
            continue
        if ch == "(" and at_word_start:
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "(":
                _, a_nxt, a_closed, is_a = _scan_arith_paren(command, nxt1 + 1)
                if is_a:
                    if not a_closed:
                        return True, last_top_nl
                    at_word_start = True
                    i = a_nxt
                    continue
                if a_nxt == n and not a_closed:
                    return True, last_top_nl
        if ch == "$":
            nxt1 = _skip_line_cont(command, i + 1)
            if nxt1 < n and command[nxt1] == "'":
                in_ansi_single = True
                at_word_start = False
                i = nxt1 + 1
                continue
            if nxt1 < n and command[nxt1] == "(":
                nxt2 = _skip_line_cont(command, nxt1 + 1)
                if nxt2 < n and command[nxt2] == "(":
                    _, a_nxt, a_closed, is_a = _scan_arith_paren(command, nxt2 + 1)
                    if is_a:
                        if not a_closed:
                            return True, last_top_nl
                        at_word_start = False
                        i = a_nxt
                        continue
                _, nxt, closed = _scan_balanced_paren_sub(command, nxt1 + 1)
                if not closed:
                    return True, last_top_nl
                at_word_start = False
                i = nxt
                continue
            if nxt1 < n and command[nxt1] == "{":
                nxt, closed = _scan_param_expansion(command, nxt1 + 1, in_double=False)
                if not closed:
                    return True, last_top_nl
                at_word_start = False
                i = nxt
                continue
        if ch == "`":
            j = i + 1
            closed = False
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == "`":
                    closed = True
                    j += 1
                    break
                j += 1
            if not closed:
                return True, last_top_nl
            at_word_start = False
            i = j
            continue
        if ch == "'":
            in_single = True
            at_word_start = False
            bang_at_word_start = False
        elif ch == '"':
            in_double = True
            at_word_start = False
            bang_at_word_start = False
        elif ch == "(":
            prev_ch = command[i - 1] if i > 0 else ""
            if not at_word_start and (
                prev_ch in {"@", "?", "*", "+"}
                or (prev_ch == "!" and not bang_at_word_start)
            ):
                extglob_paren_depth += 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == ")":
            if extglob_paren_depth > 0:
                extglob_paren_depth -= 1
                at_word_start = False
            else:
                at_word_start = True
            bang_at_word_start = False
        elif ch == "{" and at_word_start:
            nxt_b = _skip_line_cont(command, i + 1)
            at_word_start = nxt_b == n or command[nxt_b] in " \t\n;|&()<>"
            bang_at_word_start = False
        elif ch in " \t;|&<>":
            at_word_start = True
            bang_at_word_start = False
        else:
            bang_at_word_start = ch == "!" and at_word_start
            at_word_start = False
        i += 1
    unclosed = in_single or in_ansi_single or in_double or bool(pending_heredocs)
    return unclosed, last_top_nl


def has_unclosed_shell_context(command: str) -> bool:
    """检测命令末尾是否存在未闭合的单双引号、$'...'、$(...)、${...}、反引号或 heredoc（用于交互式 stdin 跨行缓冲保留）。"""
    unclosed, _ = _scan_shell_context_state(command)
    return unclosed


def extract_pending_shell_tail(
    command: str,
    *,
    ended_with_cont: bool = False,
    ends_with_newline: bool = True,
) -> str:
    """提取交互式 stdin 流写入后仍需保留到下一次调用的未结束顶层语句尾部，避免截断多行引号或 heredoc。"""
    unclosed, last_top_nl = _scan_shell_context_state(command)
    if unclosed or ended_with_cont or not ends_with_newline:
        return command[last_top_nl:]
    return ""


def _short_flag_takes_next_arg(flag: str, val_chars: set[str]) -> bool:
    """按 POSIX getopt 语义自左向右扫描短选项串：首个命中 val_chars 的字符若位于末尾则消费下一 token，否则后续字符为其紧贴参数值。"""
    if not flag.startswith("-") or flag.startswith("--") or len(flag) < 2:
        return False
    for pos in range(1, len(flag)):
        if flag[pos] in val_chars:
            return pos == len(flag) - 1
    return False


def _is_long_opt_prefix(flag: str, val_long_opts: set[str], bool_long_opts: set[str]) -> bool:
    """按 GNU getopt_long 语义匹配无歧义长选项前缀（不含 '=' 内联值）。"""
    if not flag.startswith("--") or "=" in flag or len(flag) <= 2:
        return False
    if flag in val_long_opts:
        return True
    if flag in bool_long_opts:
        return False
    val_matches = [o for o in val_long_opts if o.startswith(flag)]
    if len(val_matches) != 1:
        return False
    return not any(o.startswith(flag) for o in bool_long_opts)


def match_high_risk_command(command: str, _depth: int = 0) -> str | None:
    """检测需人工确认的高危命令（如 git push、git reset --hard、rm、删分支等），命中时返回中文原因。"""
    stripped = str(command or "").strip()
    if not stripped:
        return None
    stripped, _ = fold_shell_line_continuations(stripped)
    if not stripped.strip():
        return None
    if _depth > 3:
        return "命令嵌套层级过深，需人工确认"
    if _has_ansi_c_quoting(stripped):
        return "包含 ANSI-C 转义引号 ($'...')，需人工确认"

    # 递归检查 $(...)、`...`、<( ... )、>( ... ) 嵌套子命令
    for sub in _extract_nested_substitutions(stripped):
        hit = match_high_risk_command(sub, _depth + 1)
        if hit:
            return hit

    _DELETE_CMDS = {"rm", "srm", "unlink", "rmdir"}
    _SHELL_WRAPPERS = {"sh", "bash", "zsh", "dash", "ksh"}
    _GIT_GLOBAL_VALUE_FLAGS = {
        "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
    }

    _REDIR_OPS = {
        "<", ">", ">>", ">|", ">!", ">>!", ">>|", "<>",
        "&>", "&>>", "&>!", "&>|", "&>>!", "&>>|",
        "<<", "<<-", "<<<", ">&", ">&!", ">&|", "<&",
    }
    _INPUT_REDIR_OPS = {"<", "<>", "<<", "<<-", "<<<", "<&"}

    for tokens, after_pipe in _split_shell_segments_quote_aware(stripped):
        idx = 0
        has_leading_input_redir = False
        # 剥离前置重定向、控制流关键字、环境变量赋值及常见命令包装器（含其自身选项）
        while idx < len(tokens):
            tok = tokens[idx]
            low = Path(tok.lstrip("\\")).name.lower()
            if tok == "coproc":
                idx += 1
                if idx + 1 < len(tokens) and tokens[idx + 1] in {"{", "(", "if", "while", "until", "for", "select", "case", "[["}:
                    idx += 1
                continue
            if tok in {"!", "{", "(", "if", "then", "elif", "else", "do", "while", "until", "noglob", "nocorrect"}:
                idx += 1
                continue
            if low == "builtin":
                idx += 1
                if idx < len(tokens) and tokens[idx] == "--":
                    idx += 1
                continue
            if tok in _REDIR_OPS:
                if tok in _INPUT_REDIR_OPS:
                    has_leading_input_redir = True
                idx += 2
                continue
            if tok.startswith("<<"):
                has_leading_input_redir = True
                idx += 1
                continue
            if (tok.isdigit() or re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", tok)) and idx + 1 < len(tokens):
                nxt_tok = tokens[idx + 1]
                if nxt_tok in _REDIR_OPS:
                    if nxt_tok in _INPUT_REDIR_OPS:
                        has_leading_input_redir = True
                    idx += 3
                    continue
                if nxt_tok.startswith("<<"):
                    has_leading_input_redir = True
                    idx += 2
                    continue
            if "=" in tok and not tok.startswith("-") and not tok.startswith("/"):
                idx += 1
                continue
            if low in {"nohup", "exec", "command", "time"}:
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    if f == "--":
                        idx += 1
                        break
                    if low == "exec":
                        takes_arg = _short_flag_takes_next_arg(f, {"a"})
                    elif low == "time":
                        takes_arg = _is_long_opt_prefix(
                            f,
                            {"--output", "--format"},
                            {"--append", "--portability", "--verbose", "--quiet", "--help", "--version"},
                        ) or _short_flag_takes_next_arg(f, {"o", "f"})
                    else:
                        takes_arg = False
                    idx += 2 if takes_arg else 1
                continue
            if low == "env":
                idx += 1
                _ENV_VAL_LONG = {"--unset", "--chdir", "--argv0"}
                _ENV_BOOL_LONG = {
                    "--ignore-environment", "--null", "--block-signal", "--default-signal",
                    "--ignore-signal", "--list-signal-handling", "--debug", "--help", "--version",
                    "--split-string",
                }
                _ENV_SPLIT_OTHERS = _ENV_VAL_LONG | (_ENV_BOOL_LONG - {"--split-string"})
                while idx < len(tokens):
                    t = tokens[idx]
                    if t == "--":
                        idx += 1
                        break
                    split_val: str | None = None
                    split_next_idx = idx + 1
                    t_flag_name = t.split("=", 1)[0]
                    if "=" in t and _is_long_opt_prefix(t_flag_name, {"--split-string"}, _ENV_SPLIT_OTHERS):
                        split_val = t.split("=", 1)[1]
                        split_next_idx = idx + 1
                    elif "=" not in t and _is_long_opt_prefix(t, {"--split-string"}, _ENV_SPLIT_OTHERS):
                        split_val = tokens[idx + 1] if idx + 1 < len(tokens) else ""
                        split_next_idx = idx + 2
                    elif _is_long_opt_prefix(t, _ENV_VAL_LONG, _ENV_BOOL_LONG):
                        idx += 2
                        continue
                    elif t.startswith("-") and not t.startswith("--") and len(t) >= 2:
                        handled_short = False
                        for pos in range(1, len(t)):
                            c_opt = t[pos]
                            if c_opt == "S":
                                if pos == len(t) - 1:
                                    split_val = tokens[idx + 1] if idx + 1 < len(tokens) else ""
                                    split_next_idx = idx + 2
                                else:
                                    split_val = t[pos + 1 :]
                                    split_next_idx = idx + 1
                                handled_short = True
                                break
                            if c_opt in {"u", "C", "P", "a", "L", "U"}:
                                idx += 2 if pos == len(t) - 1 else 1
                                handled_short = True
                                break
                        if handled_short and split_val is None:
                            continue
                    if split_val is not None:
                        if split_val:
                            decoded_split = split_val.replace(r"\_", " ")
                            hit = match_high_risk_command("env " + decoded_split, _depth + 1)
                            if hit:
                                return hit
                            if split_next_idx < len(tokens):
                                combined = "env " + decoded_split + " " + shlex.join(tokens[split_next_idx:])
                                hit = match_high_risk_command(combined, _depth + 1)
                                if hit:
                                    return hit
                        idx = split_next_idx
                        continue
                    if t.startswith("-") or ("=" in t and not t.startswith("/")):
                        idx += 1
                        continue
                    break
                continue
            if low == "sudo":
                idx += 1
                _SUDO_VAL_LONG = {
                    "--user", "--group", "--chdir", "--close-from", "--host",
                    "--prompt", "--role", "--type", "--command-timeout", "--chroot",
                }
                _SUDO_VAL_CHARS = {"u", "g", "C", "D", "h", "p", "r", "t", "T", "R"}
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    if f == "--":
                        idx += 1
                        break
                    takes_arg = f in _SUDO_VAL_LONG or _short_flag_takes_next_arg(f, _SUDO_VAL_CHARS)
                    idx += 2 if takes_arg else 1
                continue
            if low == "nice":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    if f == "--":
                        idx += 1
                        break
                    takes_arg = _is_long_opt_prefix(
                        f, {"--adjustment"}, {"--help", "--version"}
                    ) or _short_flag_takes_next_arg(f, {"n"})
                    idx += 2 if takes_arg else 1
                continue
            if low == "timeout":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    if f == "--":
                        idx += 1
                        break
                    takes_arg = _is_long_opt_prefix(
                        f,
                        {"--kill-after", "--signal"},
                        {"--preserve-status", "--foreground", "--verbose", "--help", "--version"},
                    ) or _short_flag_takes_next_arg(f, {"k", "s"})
                    idx += 2 if takes_arg else 1
                # 跳过时长参数（如 10 / +10 / 30s / .5 / 1e2 / 0x10 / inf / infinity，兼容前导空白）
                if idx < len(tokens) and re.fullmatch(
                    r"\s*\+?(?:0[xX](?:[0-9a-fA-F]+(?:\.[0-9a-fA-F]*)?|\.[0-9a-fA-F]+)(?:[pP][+-]?\d+)?|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|inf(?:inity)?)[smhd]?",
                    tokens[idx],
                    re.IGNORECASE,
                ):
                    idx += 1
                continue
            break

        if idx >= len(tokens):
            continue

        cmd_name = Path(tokens[idx].lstrip("\\")).name.lower()
        args = tokens[idx + 1 :]

        if cmd_name in _DELETE_CMDS:
            return f"删除本地文件或目录 ({cmd_name})"

        # sh/bash/zsh -c "<script>" 递归检测内层脚本（-c 为布尔开关，支持 -eo/-co 组合短选项消费选项名，跳过后续选项与 -- / -），并拦截管道/Here-String/显式 0< 重定向喂给解释器
        if cmd_name in _SHELL_WRAPPERS:
            found_c = False
            a_i = 0
            while a_i < len(args):
                a = args[a_i]
                if a in {"--", "-"}:
                    a_i += 1
                    break
                if a in {"--rcfile", "--init-file"}:
                    a_i += 2
                    continue
                if (a.startswith("-") or a.startswith("+")) and not a.startswith("--") and len(a) >= 2:
                    if a.startswith("-") and "c" in a[1:]:
                        found_c = True
                    opt_args = sum(1 for ch_o in a[1:] if ch_o in {"o", "O"})
                    a_i += 1 + opt_args
                    continue
                if a.startswith("--"):
                    a_i += 1
                    continue
                break
            if found_c and a_i < len(args):
                hit = match_high_risk_command(args[a_i], _depth + 1)
                if hit:
                    return hit
            has_arg_input_redir = any(
                a.startswith("<") or re.match(r"^0<", a) for a in args
            ) or any(
                args[k] == "0" and args[k + 1].startswith("<")
                for k in range(len(args) - 1)
            )
            if not found_c and (after_pipe or has_leading_input_redir or has_arg_input_redir):
                return f"通过管道或重定向向 Shell 解释器输入命令 ({cmd_name})"

        # eval 递归检测（跳过前导 --），若含动态变量展开或反引号命令替换则保守触发确认
        if cmd_name == "eval" and args:
            eval_args = args[1:] if args[0] == "--" else args
            if eval_args:
                joined = " ".join(eval_args)
                hit = match_high_risk_command(joined, _depth + 1)
                if hit:
                    return hit
                if "$" in joined or "`" in joined:
                    return "动态执行 Shell 脚本 (eval)"

        # find ... -delete / -exec / -execdir / -ok / -okdir 递归检测目标命令（'+' 仅紧跟 '{}' 时终止）
        if cmd_name == "find" and args:
            if any(a == "-delete" for a in args):
                return "批量删除匹配文件 (find -delete)"
            for a_i, a in enumerate(args):
                if a in {"-exec", "-execdir", "-ok", "-okdir"} and a_i + 1 < len(args):
                    inner_toks: list[str] = []
                    for t in args[a_i + 1 :]:
                        if t in {";", r"\;"} or (t == "+" and inner_toks and inner_toks[-1] == "{}"):
                            break
                        inner_toks.append(t)
                    if inner_toks:
                        hit = match_high_risk_command(shlex.join(inner_toks), _depth + 1)
                        if hit:
                            return f"通过 find {a} 执行高危命令：{hit}"

        # xargs 跳过自身选项（不含可选参数长选项 --replace/--eof/--max-lines，按 POSIX getopt / GNU getopt_long 扫描）后递归检测目标命令
        if cmd_name == "xargs" and args:
            x_i = 0
            _XARGS_VAL_LONG = {
                "--arg-file", "--max-args", "--max-procs",
                "--max-chars", "--process-slot-var", "--delimiter",
            }
            _XARGS_BOOL_LONG = {
                "--null", "--interactive", "--no-run-if-empty", "--verbose", "--exit",
                "--show-limits", "--open-tty", "--replace", "--eof", "--max-lines",
                "--help", "--version",
            }
            _XARGS_VAL_CHARS = {"I", "L", "n", "P", "s", "S", "d", "E", "J", "a", "R"}
            while x_i < len(args) and args[x_i].startswith("-"):
                xf = args[x_i]
                if xf == "--":
                    x_i += 1
                    break
                takes_arg = _is_long_opt_prefix(
                    xf, _XARGS_VAL_LONG, _XARGS_BOOL_LONG
                ) or _short_flag_takes_next_arg(xf, _XARGS_VAL_CHARS)
                x_i += 2 if takes_arg else 1
            if x_i < len(args):
                hit = match_high_risk_command(shlex.join(args[x_i:]), _depth + 1)
                if hit:
                    return f"通过 xargs 执行高危命令：{hit}"

        if cmd_name == "git" and args:
            # 跳过 git 全局选项（如 -C <dir>、-c key=val、--namespace foo）定位子命令
            sub_idx = 0
            while sub_idx < len(args) and args[sub_idx].startswith("-"):
                flag = args[sub_idx]
                sub_idx += 2 if flag in _GIT_GLOBAL_VALUE_FLAGS else 1
            if sub_idx >= len(args):
                continue
            subcmd = args[sub_idx].lower()
            sub_args = args[sub_idx + 1 :]

            if subcmd == "push":
                if any(a in {"-f", "--force", "--force-with-lease", "--delete", "-d"} or a.startswith(":") for a in sub_args):
                    return "强制推送或删除远程分支 (git push)"
                return "推送代码到远程仓库 (git push)"
            if subcmd == "reset" and any(a == "--hard" for a in sub_args):
                return "强制重置工作区并丢弃未提交改动 (git reset --hard)"
            if subcmd == "clean" and any(
                (a == "--force") or (a.startswith("-") and not a.startswith("--") and "f" in a[1:])
                for a in sub_args
            ):
                return "清理未追踪文件 (git clean -f)"
            if subcmd == "branch" and any(
                (a == "--delete") or (a.startswith("-") and not a.startswith("--") and ("d" in a[1:] or "D" in a[1:]))
                for a in sub_args
            ):
                return "删除本地 Git 分支 (git branch -d/-D)"
            if subcmd == "tag" and any(
                (a == "--delete") or (a.startswith("-") and not a.startswith("--") and "d" in a[1:])
                for a in sub_args
            ):
                return "删除 Git 标签 (git tag -d)"
            if subcmd == "checkout" and ("." in sub_args or "--" in sub_args):
                return "丢弃工作区改动 (git checkout)"
            if subcmd == "restore":
                has_staged = any(a in {"--staged", "-S"} for a in sub_args)
                has_worktree = any(a in {"--worktree", "-W"} for a in sub_args)
                if has_worktree or not has_staged:
                    return "丢弃工作区改动 (git restore)"
            if subcmd == "rebase":
                if not any(a in {"--abort", "--continue", "--quit", "--show-current-patch"} for a in sub_args):
                    return "改写提交历史 (git rebase)"
    return None
