"""Command safety validation and workspace configuration for web-ai-local-mcp."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

HOME_DIR = Path.home().resolve()


def _resolve_default_workspace() -> Path:
    env_ws = (
        os.environ.get("LOCAL_MCP_WORKSPACE", "").strip()
        or os.environ.get("GEMINI_MCP_WORKSPACE", "").strip()
    )
    if env_ws:
        return Path(os.path.expanduser(env_ws))
    return Path.cwd()


DEFAULT_WORKSPACE = _resolve_default_workspace()


def _build_protected_roots() -> tuple[set[str], set[Path]]:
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
        str(DEFAULT_WORKSPACE),
        f"{DEFAULT_WORKSPACE}/*",
        "/System",
        "/Applications",
        "/Library",
        "/usr",
        "/bin",
        "/sbin",
        "/etc",
        "/var",
        "/private",
    }
    sensitive_cwd: set[Path] = {
        Path("/"),
        HOME_DIR,
        Path("/Users"),
        Path("/Volumes"),
        DEFAULT_WORKSPACE,
    }
    # If the workspace lives on an external macOS volume (/Volumes/<Disk>/...), protect the volume root too.
    parts = DEFAULT_WORKSPACE.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        vol_root = Path("/Volumes") / parts[2]
        roots.add(str(vol_root))
        roots.add(f"{vol_root}/*")
        sensitive_cwd.add(vol_root)
    return roots, sensitive_cwd


PROTECTED_ROOTS, SENSITIVE_RM_CWD = _build_protected_roots()

BLOCKED_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?:^|[;&|(\n`]\s*)(?:sudo|doas)\b"),
        "不允许使用 sudo / doas 提权命令。",
    ),
    (
        re.compile(r"(?:^|[;&|(\n`]\s*)su(?:\s|$)"),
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
        re.compile(r"\bdd\b[^\n]*\bof=/dev/(?:r?disk\w*|null\b)?", re.IGNORECASE),
        "不允许向设备节点执行 dd 写入。",
    ),
    (
        re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\b"),
        "不允许执行关机或重启命令。",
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
            r"\b(?:chmod|chown)\b[^\n]*\s-(?:[a-zA-Z]*R[a-zA-Z]*)\s+[^\n]*\s(?:/|/\*|~|\$HOME|/Users|/System|/Applications|/Library)\s*(?:$|[;&|])"
        ),
        "不允许对系统或用户根目录递归修改权限或所有权。",
    ),
]


def _normalize_target_token(token: str, cwd: Path) -> str:
    cleaned = token.strip().strip("'\"")
    if cleaned in PROTECTED_ROOTS:
        return cleaned
    expanded = cleaned.replace("$HOME", str(HOME_DIR)).replace("${HOME}", str(HOME_DIR))
    if expanded.startswith("~"):
        expanded = str(HOME_DIR) + expanded[1:]
    if expanded in PROTECTED_ROOTS:
        return expanded
    try:
        resolved = Path(expanded)
        if not resolved.is_absolute():
            resolved = cwd / resolved
        resolved_str = str(resolved.resolve())
        if resolved_str in PROTECTED_ROOTS:
            return resolved_str
    except Exception:
        pass
    return ""


def _check_rm_segments(command: str, cwd: Path) -> str | None:
    segments = re.split(r"(?:&&|\|\||[;\n|])", command)
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        if not tokens:
            continue

        idx = 0
        while idx < len(tokens) and tokens[idx] in {"command", "env", "nohup"}:
            idx += 1
        if idx >= len(tokens):
            continue

        cmd_name = Path(tokens[idx]).name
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

        for target in targets:
            if target in {".", "./", "..", "../"} and cwd.resolve() in SENSITIVE_RM_CWD:
                return f"安全拦截：禁止在关键目录 ({cwd}) 下递归删除 '{target}'。"
            bad = _normalize_target_token(target, cwd)
            if bad:
                return f"安全拦截：禁止对关键路径 '{target}' 执行递归/强制删除。"
    return None


def validate_command(command: str, cwd: Path, *, allow_sudo: bool = False) -> str | None:
    """Return an error reason if the command is blocked, or None if allowed."""
    stripped = command.strip()
    if not stripped:
        return "命令不能为空。"
    if "\x00" in stripped:
        return "安全拦截：命令包含非法空字符。"

    for pattern, reason in BLOCKED_REGEXES:
        if allow_sudo and "sudo / doas" in reason:
            continue
        if pattern.search(stripped):
            return f"安全拦截：{reason}"

    rm_error = _check_rm_segments(stripped, cwd)
    if rm_error:
        return rm_error

    return None


def is_protected_write_path(target: Path) -> bool:
    """Prevent accidental writes into macOS system directories (~/Library is still allowed)."""
    resolved = str(target.resolve())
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
    return any(resolved == p or resolved.startswith(p + "/") for p in forbidden_prefixes)
