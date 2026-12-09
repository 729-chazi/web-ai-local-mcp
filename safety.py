"""Command safety validation and workspace configuration for web-ai-local-mcp."""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

HOME_DIR = Path.home().resolve()


def _resolve_default_workspace() -> Path:
    env_ws = (
        os.environ.get("LOCAL_MCP_WORKSPACE", "").strip()
        or os.environ.get("GEMINI_MCP_WORKSPACE", "").strip()
    )
    if env_ws:
        return Path(os.path.expanduser(env_ws)).resolve()
    return Path.cwd().resolve()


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
        DEFAULT_WORKSPACE,
    }
    parts = DEFAULT_WORKSPACE.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        vol_root = Path("/Volumes") / parts[2]
        roots.add(str(vol_root))
        roots.add(f"{vol_root}/*")
        sensitive_cwd.add(vol_root)
    return roots, sensitive_cwd


PROTECTED_ROOTS, SENSITIVE_RM_CWD = _build_protected_roots()
_PROTECTED_ROOTS_LOWER = {r.lower() for r in PROTECTED_ROOTS}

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


def _is_protected_root(candidate: str) -> bool:
    if sys.platform == "darwin":
        return candidate.lower() in _PROTECTED_ROOTS_LOWER
    return candidate in PROTECTED_ROOTS


def _normalize_target_token(token: str, cwd: Path) -> str:
    cleaned = token.strip().strip("'\"")
    if _is_protected_root(cleaned):
        return cleaned
    # Strip trailing wildcard suffix (e.g. /Library/*, /etc/*) before checking protected roots
    stripped_glob = re.sub(r"/\*+$", "", cleaned)
    if stripped_glob and _is_protected_root(stripped_glob):
        return stripped_glob
    expanded = cleaned.replace("$HOME", str(HOME_DIR)).replace("${HOME}", str(HOME_DIR))
    if expanded.startswith("~"):
        expanded = str(HOME_DIR) + expanded[1:]
    if _is_protected_root(expanded):
        return expanded
    expanded_no_glob = re.sub(r"/\*+$", "", expanded)
    if expanded_no_glob and _is_protected_root(expanded_no_glob):
        return expanded_no_glob
    try:
        resolved = Path(expanded_no_glob or expanded)
        if not resolved.is_absolute():
            resolved = cwd / resolved
        resolved_str = str(resolved.resolve())
        if _is_protected_root(resolved_str):
            return resolved_str
    except Exception:
        pass
    return ""


def _check_rm_segments(command: str, cwd: Path) -> str | None:
    segments = re.split(r"(?:&&|\|\||[;\n|])", command)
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
            if tok in {"command", "env", "nohup"} or (
                "=" in tok and not tok.startswith("-") and not tok.startswith("/")
            ):
                idx += 1
                continue
            break
        if idx >= len(tokens):
            continue

        cmd_name = Path(tokens[idx].lstrip("\\")).name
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

    win_rm_error = _check_windows_delete_segments(stripped)
    if win_rm_error:
        return win_rm_error

    return None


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


def _check_windows_delete_segments(command: str) -> str | None:
    """Order-independent check for Windows recursive delete commands (PowerShell & cmd)."""
    segments = re.split(r"(?:&&|\|\||[;|\n])", command)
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
        while idx < len(tokens) and tokens[idx].lstrip("(").lower() in {"cmd", "cmd.exe", "/c", "powershell", "powershell.exe", "pwsh", "-command"}:
            idx += 1
        if idx >= len(tokens):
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


def _split_shell_segments_quote_aware(command: str) -> list[tuple[list[str], bool]]:
    """按未加引号的 Shell 分隔符（; && || & | 换行）拆分为 (tokens, after_pipe) 列表，避免引号内分号误报。"""
    segments: list[tuple[list[str], bool]] = []
    cur: list[str] = []
    cur_after_pipe = False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = False
        lexer.whitespace = " \t\r"
        for tok in lexer:
            if tok == "\n" or tok in {";", "&&", "||", "&", "|"}:
                if cur:
                    segments.append((cur, cur_after_pipe))
                    cur = []
                cur_after_pipe = (tok == "|")
                continue
            if tok in {"(", ")", "{", "}", "!"}:
                if tok in {"(", ")", "{", "}"} and cur:
                    segments.append((cur, cur_after_pipe))
                    cur = []
                    cur_after_pipe = False
                continue
            cur.append(tok)
        if cur:
            segments.append((cur, cur_after_pipe))
        return segments
    except ValueError:
        pass
    # 引号不配对时退化为正则拆分
    parts = re.split(r"(&&|\|\||[;\n|&])", command)
    next_pipe = False
    for part in parts:
        if part in {"&&", "||", ";", "\n", "|", "&"}:
            next_pipe = (part == "|")
            continue
        seg = part.strip().lstrip("({!$ ").rstrip(")} ")
        if not seg:
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        if toks:
            segments.append((toks, next_pipe))
        next_pipe = False
    return segments


def _extract_nested_substitutions(command: str) -> list[str]:
    """提取命令中的 $(...)、`...`、<( ... )、>( ... ) 嵌套子命令（忽略单引号内字面量，深入 $((...)) 内部）。"""
    nested: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = not in_single
            i += 1
            continue
        if in_single:
            i += 1
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            # $((...)) 算术展开本身不是命令替换，但内部仍可嵌套 $(...)，仅跳过外层 $(( 继续向内扫描
            if i + 2 < n and command[i + 2] == "(":
                i += 3
                continue
            depth = 1
            start = i + 2
            j = start
            while j < n and depth > 0:
                c = command[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                j += 1
            inner = command[start : j - 1 if depth == 0 else j].strip()
            if inner:
                nested.append(inner)
            i = j
            continue
        if ch in {"<", ">"} and i + 1 < n and command[i + 1] == "(":
            depth = 1
            start = i + 2
            j = start
            while j < n and depth > 0:
                c = command[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                j += 1
            inner = command[start : j - 1 if depth == 0 else j].strip()
            if inner:
                nested.append(inner)
            i = j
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
            inner = command[start:j].strip()
            if inner:
                nested.append(inner)
            i = j + 1
            continue
        i += 1
    return nested


def _has_ansi_c_quoting(command: str) -> bool:
    """检测未在普通单引号内的 $'...' ANSI-C 转义引号（可绕过 shlex 词法分析）。"""
    n = len(command)
    i = 0
    in_single = False
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "$" and not in_single and i + 1 < n and command[i + 1] == "'":
            return True
        if ch == "'":
            in_single = not in_single
        i += 1
    return False


def match_high_risk_command(command: str, _depth: int = 0) -> str | None:
    """检测需人工确认的高危命令（如 git push、git reset --hard、rm、删分支等），命中时返回中文原因。"""
    stripped = str(command or "").strip()
    if not stripped:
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

    for tokens, after_pipe in _split_shell_segments_quote_aware(stripped):
        idx = 0
        # 剥离环境变量赋值及常见命令包装器（含其自身选项）
        while idx < len(tokens):
            tok = tokens[idx]
            low = Path(tok.lstrip("\\")).name.lower()
            if tok in {"!", "{", "("}:
                idx += 1
                continue
            if "=" in tok and not tok.startswith("-") and not tok.startswith("/"):
                idx += 1
                continue
            if low in {"nohup", "exec", "command", "time"}:
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    idx += 2 if (low == "exec" and f == "-a") else 1
                    if f == "--":
                        break
                continue
            if low == "env":
                idx += 1
                while idx < len(tokens):
                    t = tokens[idx]
                    if t == "--":
                        idx += 1
                        break
                    if t in {"-u", "-C", "-S"}:
                        idx += 2
                        continue
                    if t.startswith("-") or ("=" in t and not t.startswith("/")):
                        idx += 1
                        continue
                    break
                continue
            if low == "sudo":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    idx += 2 if f in {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T"} else 1
                    if f == "--":
                        break
                continue
            if low == "nice":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    idx += 2 if f == "-n" else 1
                    if f == "--":
                        break
                continue
            if low == "timeout":
                idx += 1
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    f = tokens[idx]
                    idx += 2 if f in {"-k", "-s", "--kill-after", "--signal"} else 1
                    if f == "--":
                        break
                # 跳过时长参数（如 10 / 30s）
                if idx < len(tokens) and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", tokens[idx]):
                    idx += 1
                continue
            break

        if idx >= len(tokens):
            continue

        cmd_name = Path(tokens[idx].lstrip("\\")).name.lower()
        args = tokens[idx + 1 :]

        if cmd_name in _DELETE_CMDS:
            return f"删除本地文件或目录 ({cmd_name})"

        # sh/bash/zsh -c "<script>" 递归检测内层脚本，并拦截管道/Here-String 喂给解释器
        if cmd_name in _SHELL_WRAPPERS:
            found_c = False
            a_i = 0
            while a_i < len(args):
                a = args[a_i]
                if a == "--":
                    break
                if a == "-o" or a == "+o":
                    a_i += 2
                    continue
                if a == "-c" or (a.startswith("-") and not a.startswith("--") and "c" in a[1:]):
                    found_c = True
                    if a_i + 1 < len(args):
                        hit = match_high_risk_command(args[a_i + 1], _depth + 1)
                        if hit:
                            return hit
                    break
                if a.startswith("-") or a.startswith("+"):
                    a_i += 1
                    continue
                break
            if not found_c and (after_pipe or any(a.startswith("<") for a in args)):
                return f"通过管道或重定向向 Shell 解释器输入命令 ({cmd_name})"

        # eval 递归检测，若含动态变量展开则保守触发确认
        if cmd_name == "eval" and args:
            joined = " ".join(args)
            hit = match_high_risk_command(joined, _depth + 1)
            if hit:
                return hit
            if "$" in joined:
                return "动态执行 Shell 脚本 (eval)"

        # find ... -delete / -exec / -execdir / -ok / -okdir 递归检测目标命令
        if cmd_name == "find" and args:
            if any(a == "-delete" for a in args):
                return "批量删除匹配文件 (find -delete)"
            for a_i, a in enumerate(args):
                if a in {"-exec", "-execdir", "-ok", "-okdir"} and a_i + 1 < len(args):
                    inner_toks: list[str] = []
                    for t in args[a_i + 1 :]:
                        if t in {";", "+", r"\;"}:
                            break
                        inner_toks.append(t)
                    if inner_toks:
                        hit = match_high_risk_command(shlex.join(inner_toks), _depth + 1)
                        if hit:
                            return f"通过 find {a} 执行高危命令：{hit}"

        # xargs 跳过自身选项后递归检测目标命令
        if cmd_name == "xargs" and args:
            x_i = 0
            while x_i < len(args) and args[x_i].startswith("-"):
                xf = args[x_i]
                x_i += 2 if xf in {"-I", "-L", "-n", "-P", "-s", "-d", "-E", "-J"} else 1
                if xf == "--":
                    break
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
                return "改写提交历史 (git rebase)"
    return None
