"""Command safety validation and workspace configuration for web-ai-local-mcp."""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

HOME_DIR = Path.home().resolve()
IS_WINDOWS = sys.platform == "win32"


def _resolve_default_workspace() -> Path:
    env_ws = (
        os.environ.get("LOCAL_MCP_WORKSPACE", "").strip()
        or os.environ.get("GEMINI_MCP_WORKSPACE", "").strip()
    )
    if env_ws:
        return Path(os.path.expanduser(env_ws)).resolve()
    return Path.cwd().resolve()


DEFAULT_WORKSPACE = _resolve_default_workspace()


def _norm(path: str) -> str:
    """Normalize a path string for comparison (case-insensitive on Windows/macOS)."""
    p = path.replace("\\", "/")
    while len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    if IS_WINDOWS or sys.platform == "darwin":
        p = p.lower()
    return p


def _expand_user_vars(text: str) -> str:
    expanded = text
    expanded = expanded.replace("$HOME", str(HOME_DIR)).replace("${HOME}", str(HOME_DIR))
    expanded = expanded.replace("%USERPROFILE%", str(HOME_DIR))
    expanded = re.sub(
        r"%([A-Za-z0-9_()]+)%",
        lambda m: os.environ.get(m.group(1), m.group(0)),
        expanded,
    )
    return os.path.expanduser(expanded)


def _build_protected_roots() -> tuple[set[str], set[str], set[Path]]:
    """Return (exact_protected, recursive_protected, sensitive_cwd) sets.

    exact_protected: deleting the path itself is forbidden (e.g. workspace root).
    recursive_protected: deleting anything *inside* it is forbidden (system dirs).
    """
    exact: set[str] = set()
    recursive: set[str] = set()
    sensitive_cwd: set[Path] = set()

    if IS_WINDOWS:
        for d in (
            os.environ.get("SystemRoot"),
            os.environ.get("windir"),
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
            os.environ.get("ProgramData"),
        ):
            if d:
                recursive.add(_norm(d))
        drive = HOME_DIR.anchor  # e.g. "C:\\"
        if drive:
            exact.add(_norm(drive))
            sensitive_cwd.add(Path(drive))
        exact.add(_norm(str(HOME_DIR)))
        exact.add(_norm(str(DEFAULT_WORKSPACE)))
        sensitive_cwd.update({HOME_DIR, DEFAULT_WORKSPACE})
        return exact, recursive, sensitive_cwd

    exact.update(
        {
            _norm("/"),
            _norm(str(HOME_DIR)),
            _norm(str(DEFAULT_WORKSPACE)),
            _norm("/Users"),
            _norm("/Volumes"),
        }
    )
    recursive.update(
        {
            _norm("/System"),
            _norm("/Applications"),
            _norm("/Library"),
            _norm("/usr"),
            _norm("/bin"),
            _norm("/sbin"),
            _norm("/etc"),
            _norm("/private/etc"),
            _norm("/var"),
            _norm("/private/var"),
            _norm("/private"),
        }
    )
    sensitive_cwd.update(
        {Path("/"), HOME_DIR, Path("/Users"), Path("/Volumes"), DEFAULT_WORKSPACE}
    )
    parts = DEFAULT_WORKSPACE.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        vol_root = Path("/Volumes") / parts[2]
        exact.add(_norm(str(vol_root)))
        sensitive_cwd.add(vol_root)
    return exact, recursive, sensitive_cwd


EXACT_PROTECTED, RECURSIVE_PROTECTED, SENSITIVE_RM_CWD = _build_protected_roots()


_COMMON_BLOCKED_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?:^|[;&|(\n`]\s*)(?:(?:command|env|nohup)\s+)*(?:/[\w./-]*/)?\\?(?:sudo|doas)\b"),
        "不允許使用 sudo / doas 提權命令。",
    ),
    (
        re.compile(r"(?:^|[;&|(\n`]\s*)(?:(?:command|env|nohup)\s+)*(?:/[\w./-]*/)?\\?su(?:\s|$)"),
        "不允許使用 su 切換使用者。",
    ),
    (
        re.compile(
            r"\bdiskutil\s+(?:erase\w*|partition\w*|apfs\s+delete\w*|zeroDisk|randomDisk)\b",
            re.IGNORECASE,
        ),
        "不允許執行磁碟抹除或分割區破壞命令 (diskutil)。",
    ),
    (
        re.compile(r"\b(?:newfs_\w+|mkfs(?:\.\w+)?|fdisk|gpt)\b", re.IGNORECASE),
        "不允許執行檔案系統格式化或分割區表命令。",
    ),
    (
        re.compile(r"\bdd\b[^\n]*\bof=/dev/(?:r?disk\w*|sd\w*|nvme\w*)", re.IGNORECASE),
        "不允許向裝置節點執行 dd 寫入。",
    ),
    (
        re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\b"),
        "不允許執行關機或重啟命令。",
    ),
    (
        re.compile(r"\b(?:csrutil|nvram)\b"),
        "不允許修改系統安全策略或 NVRAM。",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;?\s*:"),
        "偵測到 Fork 炸彈模式，已攔截。",
    ),
    (
        re.compile(
            r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:env\s+)?(?:sh|bash|zsh)\b",
            re.IGNORECASE,
        ),
        "不允許直接將遠端下載指令碼透過管線交給 shell 執行。",
    ),
    (
        re.compile(r"--no-preserve-root"),
        "不允許使用 --no-preserve-root。",
    ),
    (
        re.compile(
            r"\b(?:chmod|chown)\b[^\n]*\s-(?:[a-zA-Z]*R[a-zA-Z]*)\s+[^\n]*\s(?:/|/\*|~|\$HOME|/Users|/System|/Applications|/Library)\s*(?:$|[;&|])",
            re.IGNORECASE,
        ),
        "不允許對系統或使用者根目錄遞迴修改權限或所有權。",
    ),
]


_WINDOWS_BLOCKED_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?:^|[;&|(\n]\s*)(?:\S*[\\/])?format(?:\.com)?\s+[A-Za-z]:",
            re.IGNORECASE,
        ),
        "不允許格式化磁碟。",
    ),
    (
        re.compile(r"\bdiskpart\b", re.IGNORECASE),
        "不允許使用 diskpart 磁碟工具。",
    ),
    (
        re.compile(r"\b(?:bcdedit|bootrec)\b", re.IGNORECASE),
        "不允許修改啟動設定 (bcdedit/bootrec)。",
    ),
    (
        re.compile(r"\bvssadmin\b[^\n]*\bdelete\b", re.IGNORECASE),
        "不允許刪除卷影副本 (vssadmin delete)。",
    ),
    (
        re.compile(
            r"\b(?:Clear-Disk|Initialize-Disk|Remove-Partition|Format-Volume|Set-Disk)\b",
            re.IGNORECASE,
        ),
        "不允許執行磁碟/分割區操作。",
    ),
    (
        re.compile(r"\bcipher\b[^\n]*\s/w", re.IGNORECASE),
        "不允許擦除磁碟空閒空間 (cipher /w)。",
    ),
    (
        re.compile(r"\breg\s+delete\b", re.IGNORECASE),
        "不允許刪除登入檔項。",
    ),
    (
        re.compile(r"\b(?:stop-computer|restart-computer)\b", re.IGNORECASE),
        "不允許執行關機或重啟命令。",
    ),
    (
        re.compile(
            r"\b(?:rd|rmdir|del|erase|remove-item)\b[^\n]*\s[A-Za-z]:[\\/]?\s*(?:$|[;&|])",
            re.IGNORECASE,
        ),
        "不允許刪除整個磁碟根目錄。",
    ),
    (
        re.compile(
            r"\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod|curl|wget)\b[^\n|]*\|\s*(?:iex|Invoke-Expression)\b",
            re.IGNORECASE,
        ),
        "不允許將遠端下載指令碼透過管線交給 Invoke-Expression 執行。",
    ),
    (
        re.compile(
            r"\b(?:takeown|icacls)\b[^\n]*\s(?:[A-Za-z]:\\(?:Windows|Program Files|ProgramData)|%SystemRoot%)",
            re.IGNORECASE,
        ),
        "不允許對系統目錄修改權限或所有權。",
    ),
]


BLOCKED_REGEXES: list[tuple[re.Pattern[str], str]] = _COMMON_BLOCKED_REGEXES + (
    _WINDOWS_BLOCKED_REGEXES if IS_WINDOWS else []
)


_POSIX_DELETE_CMDS = {"rm", "srm", "unlink"}
_WINDOWS_DELETE_CMDS = {"del", "erase", "rd", "rmdir", "remove-item", "rm", "ri"}


def _is_protected_root(candidate: str) -> bool:
    c = candidate.strip().strip("'\"")
    if not c:
        return False
    if c in {
        "/",
        "/*",
        "\\",
        "\\*",
        "~",
        "~/*",
        "$HOME",
        "$HOME/*",
        "${HOME}",
        "${HOME}/*",
    }:
        return True
    expanded = _expand_user_vars(c)
    try:
        resolved = _norm(str(Path(expanded).resolve()))
    except Exception:
        return False
    if resolved in EXACT_PROTECTED:
        return True
    return any(
        resolved == root or resolved.startswith(root + "/") for root in RECURSIVE_PROTECTED
    )


def _inside_recursive_protected(token: str, cwd: Path) -> bool:
    expanded = _expand_user_vars(token.strip().strip("'\""))
    try:
        resolved = Path(expanded)
        if not resolved.is_absolute():
            resolved = cwd / resolved
        resolved_n = _norm(str(resolved.resolve()))
    except Exception:
        return False
    return any(
        resolved_n == root or resolved_n.startswith(root + "/")
        for root in RECURSIVE_PROTECTED
    )


def _normalize_target_token(token: str, cwd: Path) -> str:
    cleaned = token.strip().strip("'\"")
    if not cleaned:
        return ""
    if _is_protected_root(cleaned):
        return cleaned
    expanded = _expand_user_vars(cleaned)
    if _is_protected_root(expanded):
        return expanded
    try:
        resolved = Path(expanded)
        if not resolved.is_absolute():
            resolved = cwd / resolved
        resolved_str = str(resolved.resolve())
        if _is_protected_root(resolved_str):
            return resolved_str
    except Exception:
        pass
    return ""


def _tokenize_segment(seg: str) -> list[str]:
    try:
        if IS_WINDOWS:
            return [t.strip("'\"") for t in shlex.split(seg, posix=False)]
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def _check_rm_segments(command: str, cwd: Path) -> str | None:
    segments = re.split(r"(?:&&|\|\||[;\n|])", command)
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        tokens = _tokenize_segment(seg)
        if not tokens:
            continue

        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok.lower() in {"command", "env", "nohup"} or (
                "=" in tok and not tok.startswith("-") and not tok.startswith("/")
            ):
                idx += 1
                continue
            break
        if idx >= len(tokens):
            continue

        cmd_name = Path(tokens[idx].lstrip("\\")).name.lower()
        is_posix = (not IS_WINDOWS) and cmd_name in _POSIX_DELETE_CMDS
        is_windows = IS_WINDOWS and cmd_name in _WINDOWS_DELETE_CMDS
        if not (is_posix or is_windows):
            continue

        args = tokens[idx + 1 :]
        has_recursive_or_force = False
        targets: list[str] = []
        end_of_flags = False
        for arg in args:
            low = arg.lower()
            if not end_of_flags and arg == "--":
                end_of_flags = True
                continue
            if not end_of_flags and arg.startswith("-"):
                if (
                    low in {"-r", "-rf", "-fr", "-f", "-recurse", "-force"}
                    or low.startswith("-r")
                    or low.startswith("-f")
                    or "recurse" in low
                    or "force" in low
                ):
                    has_recursive_or_force = True
                continue
            if (
                not end_of_flags
                and IS_WINDOWS
                and re.fullmatch(r"/[A-Za-z]+", arg)
            ):
                # cmd.exe style switches: /s /q /f
                if any(ch in low for ch in ("s", "q", "f")):
                    has_recursive_or_force = True
                continue
            targets.append(arg)

        for target in targets:
            if target in {".", "./", "..", "../"} and cwd.resolve() in SENSITIVE_RM_CWD:
                return f"安全攔截：禁止在關鍵目錄 ({cwd}) 下遞迴刪除 '{target}'。"
            bad = _normalize_target_token(target, cwd)
            if not bad:
                continue
            if has_recursive_or_force:
                return f"安全攔截：禁止對關鍵路徑 '{target}' 執行遞迴/強制刪除。"
            if _inside_recursive_protected(target, cwd):
                return f"安全攔截：禁止刪除系統目錄內的檔案 '{target}'。"
    return None


def validate_command(command: str, cwd: Path, *, allow_sudo: bool = False) -> str | None:
    """Return an error reason if the command is blocked, or None if allowed."""
    stripped = command.strip()
    if not stripped:
        return "命令不能為空。"
    if "\x00" in stripped:
        return "安全攔截：命令包含非法空字元。"

    for pattern, reason in BLOCKED_REGEXES:
        if allow_sudo and "sudo / doas" in reason:
            continue
        if pattern.search(stripped):
            return f"安全攔截：{reason}"

    rm_error = _check_rm_segments(stripped, cwd)
    if rm_error:
        return rm_error

    return None


def is_protected_write_path(target: Path) -> bool:
    """Prevent accidental writes inside system directories (case-insensitive where relevant)."""
    try:
        resolved = _norm(str(target.resolve()))
    except OSError:
        resolved = _norm(str(target))
    return any(
        resolved == root or resolved.startswith(root + "/")
        for root in RECURSIVE_PROTECTED
    )
