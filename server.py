"""Local Streamable HTTP MCP bridge for Web AI -> local (Windows / macOS) development."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import difflib
import fnmatch
import os
import re
import secrets
import shlex
import signal
import string
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from activity_monitor import (
    get_recent_events,
    is_local_only_request,
    record_activity,
    rename_session,
    render_activity_html,
)
from safety import DEFAULT_WORKSPACE, is_protected_write_path, validate_command
from skills_scanner import SKIP_DIR_NAMES, discover_all

BASE_DIR = Path(__file__).resolve().parent
SECRET_FILE = BASE_DIR / ".mcp_secret"
SECRET_ALPHABET = string.ascii_letters + string.digits
SECRET_LENGTH = 32

MAX_READ_BYTES = 65536
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_COMMAND_OUTPUT_CHARS = 20000
MAX_SKILL_SUPPORTING_CHARS = 24000

IS_WINDOWS = sys.platform == "win32"

# Wrap every command so PowerShell reports the native exit code back to Python and
# forces UTF-8 console output (avoids mojibake in captured stdout/stderr).
_SHELL_WRAP_PREFIX = "$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
_SHELL_WRAP_SUFFIX = "\n$__mcp_ec = $LASTEXITCODE; if ($null -ne $__mcp_ec) { exit $__mcp_ec }"


def _shell_argv(command: str) -> list[str]:
    """Return the argv used to run a shell command on the current platform."""
    if IS_WINDOWS:
        return [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            _SHELL_WRAP_PREFIX + command + _SHELL_WRAP_SUFFIX,
        ]
    return ["/bin/zsh", "-c", command]


def _subprocess_spawn_kwargs() -> dict[str, Any]:
    """Platform-specific kwargs that put the child in its own process group/session."""
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _kill_process_tree(proc: Any) -> None:
    """Force-kill a process and all of its children."""
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
        except OSError:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _terminate_process_tree(proc: Any) -> None:
    """Gracefully terminate a process tree (Windows has no SIGTERM equivalent)."""
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
        except OSError:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

TEXT_EXTENSIONS = {
    ".md",
    ".txt",
    ".py",
    ".sh",
    ".zsh",
    ".bash",
    ".ps1",
    ".psm1",
    ".cmd",
    ".bat",
    ".swift",
    ".m",
    ".mm",
    ".h",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".plist",
    ".pbxproj",
    ".xcconfig",
    ".strings",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".css",
    ".html",
}


def get_or_create_secret(rotate: bool = False) -> str:
    """Return a persisted 32-character random secret key for the /mcp/<secret> path."""
    env_secret = os.environ.get("MCP_SECRET", "").strip()
    if env_secret and not rotate:
        return env_secret

    if not rotate and SECRET_FILE.is_file():
        existing = SECRET_FILE.read_text(encoding="utf-8").strip()
        if len(existing) == SECRET_LENGTH and existing.isalnum():
            return existing

    new_secret = "".join(secrets.choice(SECRET_ALPHABET) for _ in range(SECRET_LENGTH))
    fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as sf:
        sf.write(new_secret + "\n")
    return new_secret


def _resolve_path(raw_path: str) -> Path:
    """Resolve empty/relative paths against DEFAULT_WORKSPACE while allowing cross-drive paths."""
    cleaned = raw_path.strip()
    if not cleaned or cleaned == ".":
        return DEFAULT_WORKSPACE
    expanded = os.path.expanduser(cleaned)
    p = Path(expanded)
    if not p.is_absolute():
        p = DEFAULT_WORKSPACE / p
    return Path(os.path.abspath(str(p)))


def _is_binary_bytes(sample: bytes) -> bool:
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    return b"\x00" in sample


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _should_skip_dir(dir_path: Path, explicit_root: Path) -> bool:
    name = dir_path.name
    if name.startswith("._"):
        return True
    if name in SKIP_DIR_NAMES:
        # Allow descending if the caller explicitly targeted this folder or inside it.
        if dir_path == explicit_root or explicit_root.is_relative_to(dir_path):
            return False
        return True
    return False


def _is_change_summary_enabled() -> bool:
    if "--require-change-summary" in sys.argv:
        return True
    return os.environ.get("MCP_REQUIRE_CHANGE_SUMMARY", "0").strip().lower() in {"1", "true", "yes", "on"}


def _is_gui_sudo_enabled() -> bool:
    if "--allow-gui-sudo" in sys.argv:
        return True
    return os.environ.get("MCP_ALLOW_GUI_SUDO", "0").strip().lower() in {"1", "true", "yes", "on"}


REQUIRE_CHANGE_SUMMARY = _is_change_summary_enabled()
ALLOW_GUI_SUDO = _is_gui_sudo_enabled()

SERVER_INSTRUCTIONS = (
    "You are connected to the user's local "
    + ("Windows" if IS_WINDOWS else "Mac")
    + " MCP bridge for local software development. "
    f"The default project workspace is {DEFAULT_WORKSPACE}, and cross-drive paths are supported. "
    + (
        "Commands are executed through Windows PowerShell (use PowerShell syntax: Remove-Item, "
        "New-Item, Get-ChildItem, etc.; drive paths like C:\\Projects\\MyApp are valid). "
        if IS_WINDOWS
        else (
            "Commands are executed through /bin/zsh; macOS tools such as `xcodebuild`, "
            "`xcrun simctl` and Xcode logs in ~/Library/Developer/Xcode are available. "
        )
    )
    + "Before starting project tasks, call `list_skills` and `read_skill` "
    "to follow the user's Antigravity skills and project GEMINI.md/AGENTS.md conventions. "
    "For long-running builds or tests (>30s), "
    "ALWAYS use `start_background_command` followed by `get_background_job` instead of polling "
    "with `run_command` `for`/`sleep` loops."
    + (
        " Whenever you call `write_file` or `edit_file` to create or modify any file, "
        "you MUST include a concise summary list at the end of your reply stating every "
        "modified file path and what was changed."
        if REQUIRE_CHANGE_SUMMARY
        else ""
    )
)

def _extract_session_info(ctx: Context | None) -> tuple[str, str]:
    """Extract a stable session identifier and optional client name from MCP Context."""
    if ctx is None:
        return "default", ""
    sid = ""
    client_name = ""
    try:
        headers = ctx.headers
        if headers:
            for k, v in headers.items():
                if str(k).lower() == "mcp-session-id" and v:
                    sid = str(v).strip()
                    break
    except Exception:
        pass
    try:
        sess = ctx.session
        if sess is not None:
            if not sid:
                sid = f"sess-{id(sess) & 0xFFFF:04x}"
            cparams = getattr(sess, "client_params", None)
            cinfo = getattr(cparams, "clientInfo", None) if cparams else None
            cname = getattr(cinfo, "name", "") if cinfo else ""
            if cname:
                client_name = str(cname)
    except Exception:
        pass
    return sid or "default", client_name


mcp = MCPServer(
    name="web-ai-local-mcp",
    version="1.3.1",
    instructions=SERVER_INSTRUCTIONS,
)

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
EDIT_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
COMMAND_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "workspace_exists": DEFAULT_WORKSPACE.is_dir()})


@mcp.custom_route("/activity", methods=["GET"])
async def activity_page(request: Request) -> HTMLResponse:
    if not is_local_only_request(request):
        return HTMLResponse("403 Forbidden: 監控頁僅限本機存取 (127.0.0.1)", status_code=403)
    return HTMLResponse(render_activity_html())


@mcp.custom_route("/activity/events", methods=["GET"])
async def activity_events(request: Request) -> JSONResponse:
    if not is_local_only_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    only_mut = request.query_params.get("only_mutations", "1") == "1"
    session_id = request.query_params.get("session_id", "all")
    events, sessions = get_recent_events(only_mutations=only_mut, session_id=session_id)
    return JSONResponse({"events": events, "sessions": sessions})


@mcp.custom_route("/activity/rename", methods=["POST"])
async def activity_rename(request: Request) -> JSONResponse:
    if not is_local_only_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    sid = str(payload.get("session_id") or "").strip()
    new_name = str(payload.get("name") or "")
    if not sid:
        return JSONResponse({"error": "missing_session_id"}, status_code=400)
    updated = rename_session(sid, new_name)
    return JSONResponse({"ok": True, "session": updated})


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def list_files(
    path: str = "",
    recursive: bool = False,
    max_depth: int = 3,
    include_hidden: bool = False,
    max_entries: int = 300,
) -> str:
    """List files and folders. Defaults to the configured workspace (LOCAL_MCP_WORKSPACE); supports cross-drive paths."""
    target = _resolve_path(path)
    record_activity(
        "list_files",
        str(target),
        "遞迴列出" if recursive else "檢視目錄",
        category="read",
        print_to_terminal=False,
    )
    if not target.exists():
        return f"錯誤：路徑不存在：{target}"
    if target.is_file():
        stat = target.stat()
        return f"[FILE] {target} ({_human_size(stat.st_size)})"

    max_depth = max(1, min(max_depth, 10))
    max_entries = max(1, min(max_entries, 1000))
    lines: list[str] = [f"目錄：{target}"]
    count = 0
    truncated = False

    if not recursive:
        try:
            entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            return f"錯誤：無法讀取目錄 {target}：{exc}"

        for entry in entries:
            name = entry.name
            if name.startswith("._") or name == ".DS_Store":
                continue
            if not include_hidden and name.startswith("."):
                continue
            if entry.is_dir():
                lines.append(f"[DIR]  {name}/")
            else:
                try:
                    size_str = _human_size(entry.stat().st_size)
                except OSError:
                    size_str = "?"
                lines.append(f"[FILE] {name} ({size_str})")
            count += 1
            if count >= max_entries:
                truncated = True
                break
    else:
        base_depth = len(target.parts)
        for root_str, dirnames, filenames in os.walk(target):
            root_path = Path(root_str)
            depth = len(root_path.parts) - base_depth

            filtered_dirs: list[str] = []
            for d in sorted(dirnames, key=str.lower):
                if d.startswith("._"):
                    continue
                if not include_hidden and d.startswith("."):
                    continue
                if _should_skip_dir(root_path / d, target):
                    continue
                filtered_dirs.append(d)
            dirnames[:] = filtered_dirs

            if depth > 0:
                rel_dir = root_path.relative_to(target)
                lines.append(f"[DIR]  {rel_dir}/")
                count += 1
                if count >= max_entries:
                    truncated = True
                    break

            for fname in sorted(filenames, key=str.lower):
                if fname.startswith("._") or fname == ".DS_Store":
                    continue
                if not include_hidden and fname.startswith("."):
                    continue
                fpath = root_path / fname
                rel_file = fpath.relative_to(target)
                try:
                    size_str = _human_size(fpath.stat().st_size)
                except OSError:
                    size_str = "?"
                lines.append(f"[FILE] {rel_file} ({size_str})")
                count += 1
                if count >= max_entries:
                    truncated = True
                    break
            if truncated:
                break
            if depth >= max_depth:
                dirnames[:] = []

    if truncated:
        lines.append(f"\n[已截斷：僅顯示前 {max_entries} 項，請指定更具體的子目錄。]")
    elif count == 0:
        lines.append("(空目錄)")
    return "\n".join(lines)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def read_file(
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    max_bytes: int = MAX_READ_BYTES,
) -> str:
    """Read a text file with line numbers. Supports cross-drive paths (e.g. Xcode logs in ~/Library)."""
    target = _resolve_path(path)
    line_hint = f"第 {start_line}–{end_line} 行" if end_line else (f"從第 {start_line} 行起" if start_line > 1 else "全文")
    record_activity(
        "read_file",
        str(target),
        line_hint,
        category="read",
        print_to_terminal=False,
    )
    if not target.exists():
        return f"錯誤：檔案不存在：{target}"
    if not target.is_file():
        return f"錯誤：路徑不是檔案：{target}"

    start_line = max(1, start_line)
    max_bytes = max(1024, min(max_bytes, 262144))

    try:
        with target.open("rb") as f:
            sample = f.read(4096)
            if _is_binary_bytes(sample):
                size = target.stat().st_size
                return f"錯誤：偵測到二進位制檔案，無法作為文字讀取：{target} ({_human_size(size)})"
    except OSError as exc:
        return f"錯誤：讀取檔案失敗 {target}：{exc}"

    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"錯誤：讀取檔案失敗 {target}：{exc}"

    all_lines = content.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        return f"檔案：{target} (空檔案，0 行)"

    if start_line > total_lines:
        return f"檔案：{target} 共 {total_lines} 行，請求的起始行 {start_line} 超出範圍。"

    stop_line = total_lines if end_line is None else min(total_lines, max(start_line, end_line))
    out_lines: list[str] = [f"檔案：{target} (共 {total_lines} 行)"]
    used_bytes = 0
    last_shown = start_line - 1
    truncated = False

    for line_no in range(start_line, stop_line + 1):
        formatted = f"{line_no:5d} | {all_lines[line_no - 1]}"
        encoded_len = len(formatted.encode("utf-8")) + 1
        if used_bytes + encoded_len > max_bytes and last_shown >= start_line:
            truncated = True
            break
        out_lines.append(formatted)
        used_bytes += encoded_len
        last_shown = line_no

    if end_line is None and last_shown < total_lines:
        truncated = True
    if truncated and last_shown < total_lines:
        out_lines.append(
            f"\n[已截斷：顯示第 {start_line}-{last_shown} 行，共 {total_lines} 行。"
            f"繼續讀取請傳 start_line={last_shown + 1}]"
        )
    return "\n".join(out_lines)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def search_files(
    query: str,
    path: str = "",
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    max_results: int = 100,
) -> str:
    """Search text or regex across files. Defaults to the configured workspace (LOCAL_MCP_WORKSPACE); supports cross-drive paths."""
    if not query:
        return "錯誤：query 不能為空。"

    target = _resolve_path(path)
    record_activity(
        "search_files",
        str(target),
        f"關鍵詞：{query[:60]}",
        category="read",
        print_to_terminal=False,
    )
    if not target.exists():
        return f"錯誤：路徑不存在：{target}"

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if is_regex else re.escape(query), flags)
    except re.error as exc:
        return f"錯誤：正規表示式無效：{exc}"

    max_results = max(1, min(max_results, 500))
    matches: list[str] = []
    files_to_scan: list[Path] = []

    if target.is_file():
        files_to_scan.append(target)
    else:
        for root_str, dirnames, filenames in os.walk(target):
            root_path = Path(root_str)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not _should_skip_dir(root_path / d, target)
            )
            for fname in sorted(filenames):
                if fname.startswith("._") or fname == ".DS_Store":
                    continue
                if file_glob and not fnmatch.fnmatch(fname, file_glob):
                    continue
                fpath = root_path / fname
                try:
                    if fpath.stat().st_size > MAX_SEARCH_FILE_BYTES:
                        continue
                except OSError:
                    continue
                files_to_scan.append(fpath)

    for fpath in files_to_scan:
        try:
            with fpath.open("rb") as f:
                if _is_binary_bytes(f.read(4096)):
                    continue
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        for idx, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                display_path = str(fpath)
                if target.is_dir():
                    try:
                        display_path = str(fpath.relative_to(target))
                    except ValueError:
                        pass
                snippet = line.strip()
                if len(snippet) > 300:
                    snippet = snippet[:300] + "..."
                matches.append(f"{display_path}:{idx}: {snippet}")
                if len(matches) >= max_results:
                    matches.append(f"\n[已達到最大回傳筆數 {max_results}，請縮小搜尋範圍或提供 file_glob。]")
                    return f"搜尋：{query}（目錄：{target}）\n" + "\n".join(matches)

    if not matches:
        return f"未找到匹配內容：{query}（目錄：{target}）"
    return f"搜尋：{query}（目錄：{target}，共 {len(matches)} 筆符合）\n" + "\n".join(matches)


@mcp.tool(annotations=EDIT_ANNOTATIONS)
def write_file(path: str, content: str, overwrite: bool = True, ctx: Context | None = None) -> str:
    """Create or overwrite a text file. Automatically creates parent directories."""
    target = _resolve_path(path)
    if is_protected_write_path(target):
        return f"安全攔截：禁止寫入系統目錄：{target}"
    if target.exists() and target.is_dir():
        return f"錯誤：目標是一個目錄，無法寫入檔案：{target}"
    if target.exists() and not overwrite:
        return f"錯誤：檔案已存在且 overwrite=False：{target}"

    existed = target.is_file()
    old_content = ""
    if existed:
        try:
            old_content = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            old_content = ""

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"錯誤：寫入檔案失敗 {target}：{exc}"

    line_count = len(content.splitlines())
    byte_count = len(content.encode("utf-8"))
    if existed:
        diff_lines = list(
            difflib.unified_diff(
                old_content.splitlines(),
                content.splitlines(),
                fromfile=f"a/{target.name}",
                tofile=f"b/{target.name}",
                lineterm="",
                n=3,
            )
        )
        detail = "\n".join(diff_lines[:200])
        if len(diff_lines) > 200:
            detail += "\n... (diff 已截斷)"
        summary = f"覆蓋寫入，共 {line_count} 行"
    else:
        preview_lines = content.splitlines()[:120]
        detail = "\n".join(f"+{ln}" for ln in preview_lines)
        if line_count > 120:
            detail += "\n... (新檔案內容預覽已截斷)"
        summary = f"新建檔案，共 {line_count} 行"

    sid, cname = _extract_session_info(ctx)
    record_activity(
        "write_file",
        str(target),
        summary,
        category="mutation",
        detail=detail,
        session_id=sid,
        client_name=cname,
    )
    return f"已寫入檔案：{target}（{line_count} 行，{_human_size(byte_count)}）"


@mcp.tool(annotations=EDIT_ANNOTATIONS)
def edit_file(
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    ctx: Context | None = None,
) -> str:
    """Modify an existing file by replacing exact old_text with new_text."""
    target = _resolve_path(path)
    if is_protected_write_path(target):
        return f"安全攔截：禁止修改系統目錄：{target}"
    if not target.is_file():
        return f"錯誤：檔案不存在：{target}"
    if not old_text:
        return "錯誤：old_text 不能為空。"

    try:
        original = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"錯誤：讀取檔案失敗 {target}：{exc}"

    occurrences = original.count(old_text)
    if occurrences == 0:
        return f"錯誤：在 {target} 中未找到完全匹配的 old_text。請先用 read_file 確認精確內容和縮排。"
    if occurrences > 1 and not replace_all:
        return (
            f"錯誤：在 {target} 中找到 {occurrences} 處匹配。"
            "請提供更多上下文使 old_text 唯一，或設定 replace_all=True。"
        )

    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    try:
        target.write_text(updated, encoding="utf-8")
    except OSError as exc:
        return f"錯誤：儲存修改失敗 {target}：{exc}"

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{target.name}",
            tofile=f"b/{target.name}",
            lineterm="",
            n=3,
        )
    )
    diff_text = "\n".join(diff_lines[:80])
    if len(diff_lines) > 80:
        diff_text += "\n... (diff 已截斷)"
    replaced_count = occurrences if replace_all else 1
    added_cnt = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed_cnt = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    full_diff = "\n".join(diff_lines[:200])
    if len(diff_lines) > 200:
        full_diff += "\n... (diff 已截斷)"
    sid, cname = _extract_session_info(ctx)
    record_activity(
        "edit_file",
        str(target),
        f"替換 {replaced_count} 處，+{added_cnt} / -{removed_cnt} 行",
        category="mutation",
        detail=full_diff,
        session_id=sid,
        client_name=cname,
    )
    return f"已修改檔案：{target}（替換 {replaced_count} 處）\n```diff\n{diff_text}\n```"


@mcp.tool(annotations=COMMAND_ANNOTATIONS)
async def run_command(
    command: str,
    cwd: str = "",
    timeout_seconds: int = 120,
    ctx: Context | None = None,
) -> str:
    """Run a local terminal command (PowerShell on Windows, zsh on macOS) with safety checks."""
    workdir = _resolve_path(cwd)
    if not workdir.exists() or not workdir.is_dir():
        return f"錯誤：工作目錄不存在或不是資料夾：{workdir}"

    blocked_reason = validate_command(command, workdir)
    if blocked_reason:
        return blocked_reason

    timeout_seconds = max(1, min(timeout_seconds, 600))
    env = _build_dev_env()

    try:
        proc = await asyncio.create_subprocess_exec(
            *_shell_argv(command),
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_spawn_kwargs(),
        )
    except OSError as exc:
        return f"錯誤：執行命令失敗：{exc}"

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        _kill_process_tree(proc)
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5)
        except Exception:
            stdout_bytes, stderr_bytes = b"", b""
        partial_out = (
            stdout_bytes.decode("utf-8", errors="replace")
            + ("\n" + stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else "")
        )
        if len(partial_out) > 4000:
            partial_out = partial_out[-4000:]
        short_cmd = command.strip().splitlines()[0][:100]
        sid, cname = _extract_session_info(ctx)
        record_activity(
            "run_command",
            short_cmd,
            f"逾時（>{timeout_seconds}s）",
            category="mutation",
            detail=f"$ {command}\n(cwd: {workdir})\n\n{partial_out}",
            status="error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return (
            f"命令逾時（超過 {timeout_seconds} 秒被終止）。\n"
            f"工作目錄：{workdir}\n"
            f"最後輸出：\n{partial_out}"
        )

    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")

    combined = ""
    if stdout_text:
        combined += stdout_text
    if stderr_text:
        if combined and not combined.endswith("\n"):
            combined += "\n"
        combined += f"[stderr]\n{stderr_text}"

    total_len = len(combined)
    if total_len > MAX_COMMAND_OUTPUT_CHARS:
        combined = (
            f"[輸出過長，共 {total_len} 字元，以下保留最後 {MAX_COMMAND_OUTPUT_CHARS} 字元]\n"
            + combined[-MAX_COMMAND_OUTPUT_CHARS:]
        )

    short_cmd = command.strip().splitlines()[0][:100]
    sid, cname = _extract_session_info(ctx)
    record_activity(
        "run_command",
        short_cmd,
        f"結束代碼 {proc.returncode}",
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})\n\n{combined[:6000]}",
        status="ok" if proc.returncode == 0 else "error",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
    )
    return (
        f"結束代碼：{proc.returncode}\n"
        f"工作目錄：{workdir}\n"
        f"{combined.strip() if combined.strip() else '(無輸出)'}"
    )


_BG_JOBS: dict[str, dict[str, Any]] = {}
_BG_TASKS: set[asyncio.Task[Any]] = set()
_MAX_BG_JOBS = 30


def _cleanup_bg_jobs_on_exit() -> None:
    for job in list(_BG_JOBS.values()):
        proc = job.get("proc")
        if proc is not None and proc.returncode is None:
            _terminate_process_tree(proc)
        log_path = job.get("log_path")
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass


atexit.register(_cleanup_bg_jobs_on_exit)


def _build_dev_env() -> dict[str, str]:
    env = os.environ.copy()
    if IS_WINDOWS:
        return env
    extra_paths = [
        "/usr/local/bin",
        "/opt/homebrew/bin",
        str(Path.home() / ".local" / "bin"),
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    current_path = env.get("PATH", "")
    env["PATH"] = ":".join(extra_paths + ([current_path] if current_path else []))
    return env


def _prune_old_bg_jobs() -> None:
    if len(_BG_JOBS) <= _MAX_BG_JOBS:
        return
    finished = [
        (jid, job)
        for jid, job in _BG_JOBS.items()
        if job.get("finished_at") is not None
    ]
    finished.sort(key=lambda item: item[1]["started_at"])
    while len(_BG_JOBS) > _MAX_BG_JOBS and finished:
        old_id, old_job = finished.pop(0)
        _BG_JOBS.pop(old_id, None)
        log_path = old_job.get("log_path")
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass


async def _watch_bg_job(job_id: str) -> None:
    job = _BG_JOBS.get(job_id)
    if not job:
        return
    proc = job["proc"]
    try:
        rc = await proc.wait()
        job["returncode"] = rc
    finally:
        job["finished_at"] = time.time()
        fp = job.get("log_fp")
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass
            job["log_fp"] = None
        job["done_event"].set()


@mcp.tool(annotations=COMMAND_ANNOTATIONS)
async def start_background_command(
    command: str,
    cwd: str = "",
    ctx: Context | None = None,
) -> str:
    """Start a long-running local command (builds, tests, etc.) in the background and return a job_id immediately."""
    workdir = _resolve_path(cwd)
    if not workdir.exists() or not workdir.is_dir():
        return f"錯誤：工作目錄不存在或不是資料夾：{workdir}"

    blocked_reason = validate_command(command, workdir)
    if blocked_reason:
        return blocked_reason

    _prune_old_bg_jobs()
    job_id = "bg-" + secrets.token_hex(4)
    log_path = ""
    log_handle = None
    try:
        fd, log_path = tempfile.mkstemp(
            prefix=f"web_ai_{job_id}_",
            suffix=".log",
        )
        os.close(fd)
        log_handle = open(log_path, "wb")
        proc = await asyncio.create_subprocess_exec(
            *_shell_argv(command),
            cwd=str(workdir),
            env=_build_dev_env(),
            stdout=log_handle,
            stderr=asyncio.subprocess.STDOUT,
            **_subprocess_spawn_kwargs(),
        )
    except OSError as exc:
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass
        return f"錯誤：啟動背景命令失敗：{exc}"
    finally:
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass

    done_event = asyncio.Event()
    _BG_JOBS[job_id] = {
        "job_id": job_id,
        "command": command,
        "cwd": str(workdir),
        "pid": proc.pid,
        "proc": proc,
        "log_path": log_path,
        "log_fp": None,
        "started_at": time.time(),
        "finished_at": None,
        "returncode": None,
        "done_event": done_event,
    }
    task = asyncio.create_task(_watch_bg_job(job_id))
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)

    sid, cname = _extract_session_info(ctx)
    short_cmd = command.strip().splitlines()[0][:100]
    record_activity(
        "start_background_command",
        short_cmd,
        f"已啟動 ({job_id}, PID {proc.pid})",
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})\njob_id: {job_id}, pid: {proc.pid}",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
    )
    return (
        f"已啟動背景任務：{job_id}（PID {proc.pid}）\n"
        f"工作目錄：{workdir}\n"
        f"請呼叫 get_background_job(job_id=\"{job_id}\", wait_seconds=35) 檢視完成狀態與最新日誌，無需使用 run_command 輪詢。"
    )


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_background_job(
    job_id: str,
    wait_seconds: int = 30,
    tail_lines: int = 80,
) -> str:
    """Read-only check for a background job started by start_background_command. Waits up to wait_seconds (max 55s) for completion and returns status + log tail."""
    key = job_id.strip()
    job = _BG_JOBS.get(key)
    if not job:
        active_ids = ", ".join(list(_BG_JOBS.keys())[-10:]) or "無"
        return f"錯誤：未找到背景任務 '{key}'。最近任務：{active_ids}"

    wait_seconds = max(0, min(wait_seconds, 55))
    tail_lines = max(10, min(tail_lines, 300))

    if job["finished_at"] is None and wait_seconds > 0:
        try:
            await asyncio.wait_for(job["done_event"].wait(), timeout=wait_seconds)
        except asyncio.TimeoutError:
            pass

    elapsed = int((job["finished_at"] or time.time()) - job["started_at"])
    status_str = "finished" if job["finished_at"] is not None else "running"

    log_tail = ""
    try:
        max_seek_bytes = 256 * 1024
        with Path(job["log_path"]).open("rb") as lf:
            lf.seek(0, 2)
            size = lf.tell()
            if size > max_seek_bytes:
                lf.seek(size - max_seek_bytes)
                lf.readline()
            else:
                lf.seek(0)
            raw = lf.read().decode("utf-8", errors="replace")
        lines = raw.splitlines()
        log_tail = "\n".join(lines[-tail_lines:])
        if len(log_tail) > MAX_COMMAND_OUTPUT_CHARS:
            log_tail = log_tail[-MAX_COMMAND_OUTPUT_CHARS:]
    except OSError:
        log_tail = "(暫無日誌輸出)"

    record_activity(
        "get_background_job",
        key,
        f"{status_str}（已執行 {elapsed}s" + (f", 結束代碼 {job['returncode']}" if status_str == "finished" else "") + "）",
        category="read",
        print_to_terminal=False,
        project_hint=job["cwd"],
    )

    header = [
        f"任務：{key}（狀態：{status_str}，耗時：{elapsed} 秒）",
        f"工作目錄：{job['cwd']}",
    ]
    if status_str == "finished":
        header.append(f"結束代碼：{job['returncode']}")
    else:
        header.append(f"提示：任務仍在執行，可再次呼叫 get_background_job(job_id=\"{key}\", wait_seconds=35) 繼續等待。")

    return "\n".join(header) + "\n\n" + (log_tail.strip() if log_tail.strip() else "(暫無輸出)")


def _ps_quote(text: str) -> str:
    """Quote a value as a PowerShell single-quoted literal."""
    return "'" + text.replace("'", "''") + "'"


async def _run_admin_command_windows(
    command: str,
    reason: str,
    workdir: Path,
    timeout_seconds: int,
    ctx: Context | None,
) -> str:
    """Run a Windows administrator command via a UAC elevation prompt (opt-in)."""
    cleaned_cmd = re.sub(r"^\s*sudo\s+", "", command.strip(), flags=re.IGNORECASE)
    blocked_reason = validate_command(cleaned_cmd, workdir, allow_sudo=True)
    if blocked_reason:
        return blocked_reason
    if len(cleaned_cmd) > 800:
        return "安全攔截：管理員命令過長（超過 800 字元），為確保彈出視窗能完整稽核，請拆分為簡短單條命令後重試。"

    timeout_seconds = max(10, min(timeout_seconds, 300))
    sid, cname = _extract_session_info(ctx)
    short_cmd = cleaned_cmd.splitlines()[0][:100]

    dialog_lines = []
    if reason.strip():
        dialog_lines.append(f"用途：{reason.strip()[:160]}")
    dialog_lines.append(f"目錄：{workdir}")
    dialog_lines.append(f"命令：\n{cleaned_cmd}")
    dialog_text = "\n\n".join(dialog_lines)

    confirm_ps = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        f"$msg={_ps_quote(dialog_text)};"
        "$r=[System.Windows.Forms.MessageBox]::Show($msg,'Web AI 請求管理員權限',"
        "[System.Windows.Forms.MessageBoxButtons]::OKCancel,[System.Windows.Forms.MessageBoxIcon]::Warning);"
        "if($r -ne [System.Windows.Forms.DialogResult]::OK){exit 1}"
    )
    confirm_proc = None
    try:
        confirm_proc = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            confirm_ps,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(confirm_proc.wait(), timeout=120)
    except asyncio.TimeoutError:
        if confirm_proc is not None:
            try:
                confirm_proc.kill()
            except OSError:
                pass
        record_activity(
            "run_admin_command",
            short_cmd,
            "使用者確認逾時",
            category="mutation",
            detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n使用者未在 120 秒內確認。",
            status="error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return "已取消：等待你在 Windows 螢幕上確認逾時（120 秒）。"
    except OSError as exc:
        return f"錯誤：呼叫系統確認彈出視窗失敗：{exc}"

    if confirm_proc.returncode != 0:
        record_activity(
            "run_admin_command",
            short_cmd,
            "使用者已取消授權",
            category="mutation",
            detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n使用者在確認彈出視窗中取消。",
            status="error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return "已取消：你在 Windows 彈出視窗中拒絕了本次管理員權限請求。"

    temp_dir = tempfile.mkdtemp(prefix="web_ai_admin_")
    script_path = os.path.join(temp_dir, "run_admin.ps1")
    launch_path = os.path.join(temp_dir, "launch.ps1")
    out_path = os.path.join(temp_dir, "output.log")
    pid_path = os.path.join(temp_dir, "child.pid")

    run_script = (
        "$ErrorActionPreference = 'Continue'\n"
        "$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        f"Set-Location -LiteralPath {_ps_quote(str(workdir))}\n"
        f"& {{ {cleaned_cmd} }} *>&1 | Out-File -LiteralPath $env:MCP_ADMIN_OUT -Encoding utf8\n"
        "$code = $LASTEXITCODE\n"
        "if ($null -eq $code) { if ($?) { $code = 0 } else { $code = 1 } }\n"
        "\"__EXIT_CODE__=$code\" | Out-File -LiteralPath $env:MCP_ADMIN_OUT -Append -Encoding utf8\n"
    )
    launch_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "try {\n"
        "  $argline = '-NoProfile -ExecutionPolicy Bypass -File \"' + $env:MCP_ADMIN_SCRIPT + '\"'\n"
        "  $p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -PassThru -ArgumentList $argline\n"
        "  Set-Content -LiteralPath $env:MCP_ADMIN_PID -Value $p.Id -ErrorAction SilentlyContinue\n"
        "  $p.WaitForExit()\n"
        "  exit $p.ExitCode\n"
        "} catch {\n"
        "  Write-Error $_\n"
        "  exit 1\n"
        "}\n"
    )
    try:
        Path(script_path).write_text(run_script, encoding="utf-8-sig")
        Path(launch_path).write_text(launch_script, encoding="utf-8-sig")
    except OSError as exc:
        return f"錯誤：無法寫入管理員命令臨時指令碼：{exc}"

    env_admin = os.environ.copy()
    env_admin.update(
        {
            "MCP_ADMIN_CWD": str(workdir),
            "MCP_ADMIN_OUT": out_path,
            "MCP_ADMIN_PID": pid_path,
            "MCP_ADMIN_SCRIPT": script_path,
        }
    )

    launch_proc = None
    timed_out = False
    stdout_bytes = b""
    stderr_bytes = b""
    try:
        launch_proc = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            launch_path,
            env=env_admin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            launch_proc.communicate(), timeout=timeout_seconds
        )
    except asyncio.TimeoutError:
        timed_out = True
        try:
            pid_txt = Path(pid_path).read_text(encoding="utf-8", errors="replace").strip()
            if pid_txt.isdigit():
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", pid_txt],
                    capture_output=True,
                    check=False,
                )
        except OSError:
            pass
        if launch_proc is not None:
            try:
                launch_proc.kill()
            except OSError:
                pass
    except OSError as exc:
        return f"錯誤：呼叫系統管理員授權失敗：{exc}"
    finally:
        pass

    exit_code: int | None = None
    output_text = ""
    try:
        if Path(out_path).is_file():
            raw = Path(out_path).read_text(encoding="utf-8-sig", errors="replace")
            kept: list[str] = []
            for line in raw.splitlines():
                if line.startswith("__EXIT_CODE__="):
                    val = line.split("=", 1)[1].strip()
                    if val.lstrip("-").isdigit():
                        exit_code = int(val)
                else:
                    kept.append(line)
            output_text = "\n".join(kept).strip()
    except OSError:
        pass

    for tmp in (script_path, launch_path, pid_path, out_path):
        try:
            Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        Path(temp_dir).rmdir()
    except OSError:
        pass

    if timed_out:
        record_activity(
            "run_admin_command",
            short_cmd,
            f"逾時（>{timeout_seconds}s）",
            category="mutation",
            detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n{output_text[-4000:]}",
            status="error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return f"管理員命令逾時（超過 {timeout_seconds} 秒被終止）。\n最後輸出：\n{output_text[-4000:]}"

    if exit_code is None:
        err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        if not err_text:
            err_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        if not err_text:
            err_text = output_text
        record_activity(
            "run_admin_command",
            short_cmd,
            "授權被取消或啟動失敗",
            category="mutation",
            detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n{err_text}",
            status="error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return "已取消：UAC 授權被拒絕，或管理員命令啟動失敗。\n" + err_text

    if len(output_text) > MAX_COMMAND_OUTPUT_CHARS:
        output_text = (
            f"[輸出過長，以下保留最後 {MAX_COMMAND_OUTPUT_CHARS} 字元]\n"
            + output_text[-MAX_COMMAND_OUTPUT_CHARS:]
        )
    record_activity(
        "run_admin_command",
        short_cmd,
        f"結束代碼 {exit_code}",
        category="mutation",
        detail=f"$ (admin) {cleaned_cmd}\n(cwd: {workdir})\n\n{output_text[:6000]}",
        status="ok" if exit_code == 0 else "error",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
    )
    return (
        f"管理員命令結束代碼：{exit_code}\n"
        f"工作目錄：{workdir}\n"
        f"{output_text if output_text else '(無輸出)'}"
    )


if ALLOW_GUI_SUDO:

    @mcp.tool(annotations=COMMAND_ANNOTATIONS)
    async def run_admin_command(
        command: str,
        reason: str = "",
        cwd: str = "",
        timeout_seconds: int = 120,
        ctx: Context | None = None,
    ) -> str:
        """Run an administrator command via native password/Touch ID (macOS) or UAC (Windows) prompt (opt-in via MCP_ALLOW_GUI_SUDO=1)."""
        workdir = _resolve_path(cwd)
        if not workdir.exists() or not workdir.is_dir():
            return f"錯誤：工作目錄不存在或不是資料夾：{workdir}"

        if IS_WINDOWS:
            return await _run_admin_command_windows(
                command, reason, workdir, timeout_seconds, ctx
            )

        if sys.platform != "darwin":
            return "錯誤：run_admin_command 僅支援 macOS 與 Windows 的管理員授權。"

        # Strip leading `sudo ` if the AI included it; macOS runs the script as root after user approval.
        cleaned_cmd = re.sub(r"^\s*sudo(?:\s+-[a-zA-Z]+)*\s+", "", command.strip())
        blocked_reason = validate_command(cleaned_cmd, workdir, allow_sudo=True)
        if blocked_reason:
            return blocked_reason

        timeout_seconds = max(10, min(timeout_seconds, 300))
        sid, cname = _extract_session_info(ctx)
        short_cmd = cleaned_cmd.splitlines()[0][:100]

        # Step 1: Show native macOS confirmation dialog displaying the FULL command (never truncate)
        if len(cleaned_cmd) > 800:
            return "安全攔截：管理員命令過長（超過 800 字元），為確保彈出視窗能完整稽核，請拆分為簡短單條命令後重試。"
        dialog_lines = []
        if reason.strip():
            dialog_lines.append(f"用途：{reason.strip()[:160]}")
        dialog_lines.append(f"目錄：{workdir}")
        dialog_lines.append(f"命令：\n{cleaned_cmd}")
        dialog_text = "\n\n".join(dialog_lines)

        confirm_proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            "on run argv",
            "-e",
            'tell application "System Events" to activate',
            "-e",
            'set dlg to display dialog (item 1 of argv) with title "Web AI 請求管理員權限" buttons {"取消", "輸入密碼授權"} default button "取消" with icon caution giving up after 115',
            "-e",
            'if gave up of dlg then error number -128',
            "-e",
            "end run",
            "--",
            dialog_text,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, confirm_err = await asyncio.wait_for(confirm_proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            try:
                confirm_proc.kill()
                await confirm_proc.wait()
            except OSError:
                pass
            record_activity(
                "run_admin_command",
                short_cmd,
                "使用者確認逾時",
                category="mutation",
                detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n使用者未在 120 秒內確認。",
                status="error",
                session_id=sid,
                client_name=cname,
                project_hint=str(workdir),
            )
            return "已取消：等待你在 Mac 螢幕上確認逾時（120 秒）。"

        if confirm_proc.returncode != 0:
            err_msg = confirm_err.decode("utf-8", errors="replace").strip()
            record_activity(
                "run_admin_command",
                short_cmd,
                "使用者已取消授權",
                category="mutation",
                detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n{err_msg}",
                status="error",
                session_id=sid,
                client_name=cname,
                project_hint=str(workdir),
            )
            return "已取消：你在 Mac 彈出視窗中拒絕了本次管理員權限請求。"

        # Step 2: Write validated command to a 0700 temp script and invoke via native macOS administrator privileges
        extra_path = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        script_body = (
            "#!/bin/zsh\n"
            f"export PATH={shlex.quote(extra_path)}:$PATH\n"
            f"cd {shlex.quote(str(workdir))} || exit 1\n"
            f"{cleaned_cmd}\n"
        )
        temp_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="web_ai_admin_",
                suffix=".sh",
                delete=False,
            ) as tf:
                tf.write(script_body)
                temp_path = tf.name
            os.chmod(temp_path, 0o700)

            admin_proc = await asyncio.create_subprocess_exec(
                "osascript",
                "-e",
                "on run argv",
                "-e",
                'do shell script "/bin/zsh " & quoted form of (item 1 of argv) with administrator privileges',
                "-e",
                "end run",
                "--",
                temp_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    admin_proc.communicate(),
                    timeout=timeout_seconds,
                )
            except asyncio.TimeoutError:
                try:
                    os.killpg(admin_proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        admin_proc.kill()
                    except OSError:
                        pass
                try:
                    await asyncio.wait_for(admin_proc.wait(), timeout=5)
                except Exception:
                    pass
                record_activity(
                    "run_admin_command",
                    short_cmd,
                    f"逾時（>{timeout_seconds}s）",
                    category="mutation",
                    detail=f"$ {cleaned_cmd}\n(cwd: {workdir})",
                    status="error",
                    session_id=sid,
                    client_name=cname,
                    project_hint=str(workdir),
                )
                return f"管理員命令逾時（超過 {timeout_seconds} 秒被終止）。"
        except OSError as exc:
            return f"錯誤：呼叫系統授權彈出視窗失敗：{exc}"
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
        combined = stdout_text
        if stderr_text:
            if combined and not combined.endswith("\n"):
                combined += "\n"
            combined += f"[stderr]\n{stderr_text}"
        if len(combined) > MAX_COMMAND_OUTPUT_CHARS:
            combined = (
                f"[輸出過長，以下保留最後 {MAX_COMMAND_OUTPUT_CHARS} 字元]\n"
                + combined[-MAX_COMMAND_OUTPUT_CHARS:]
            )

        record_activity(
            "run_admin_command",
            short_cmd,
            f"結束代碼 {admin_proc.returncode}",
            category="mutation",
            detail=f"$ (admin) {cleaned_cmd}\n(cwd: {workdir})\n\n{combined[:6000]}",
            status="ok" if admin_proc.returncode == 0 else "error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return (
            f"管理員命令結束代碼：{admin_proc.returncode}\n"
            f"工作目錄：{workdir}\n"
            f"{combined.strip() if combined.strip() else '(無輸出)'}"
        )


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def list_skills(
    query: str = "",
    project_path: str = "",
    include_builtin: bool = True,
) -> str:
    """List all discovered Antigravity global/project skills and GEMINI.md/AGENTS.md guides."""
    proj = _resolve_path(project_path) if project_path.strip() else DEFAULT_WORKSPACE
    skills, guides = discover_all(project_path=proj, include_builtin=include_builtin)

    q = query.strip().lower()
    if q:
        skills = [
            s
            for s in skills
            if q in s.name.lower() or q in s.description.lower() or q in str(s.skill_md_path).lower()
        ]
        guides = [
            g
            for g in guides
            if q in g.name.lower() or q in str(g.file_path).lower()
        ]

    record_activity(
        "list_skills",
        str(proj),
        f"匹配 {len(skills)} 個 Skills / {len(guides)} 個規範" + (f"（篩選：{query}）" if query.strip() else ""),
        category="read",
        print_to_terminal=False,
    )

    lines: list[str] = [f"共發現 {len(skills)} 個 Skills，{len(guides)} 個規範檔案 (GEMINI.md / AGENTS.md)："]

    if guides:
        lines.append("\n## 規範檔案 (GEMINI.md / AGENTS.md)")
        for g in guides:
            lines.append(f"- [{g.source}] {g.name} -> {g.file_path}")

    if skills:
        lines.append("\n## 可用 Skills")
        for s in skills:
            lines.append(f"- **{s.name}** [{s.source}]: {s.description} | 路徑: {s.skill_md_path}")
    elif not guides:
        lines.append("\n(未找到匹配的 Skill 或規範檔案)")

    return "\n".join(lines)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def read_skill(
    skill_name_or_path: str,
    include_supporting_files: bool = True,
) -> str:
    """Read a skill's SKILL.md and supporting files (or a GEMINI.md/AGENTS.md guide) by name or path."""
    target_key = skill_name_or_path.strip()
    if not target_key:
        return "錯誤：請提供 skill 名稱或路徑。"
    record_activity(
        "read_skill",
        target_key,
        "讀取技能/規範",
        category="read",
        print_to_terminal=False,
    )

    # 1. Direct path check
    candidate = Path(os.path.expanduser(target_key))
    if not candidate.is_absolute() and ("/" in target_key or "\\" in target_key):
        candidate = DEFAULT_WORKSPACE / candidate

    if candidate.is_file():
        return _format_guide_or_skill_file(candidate, include_supporting_files)
    if candidate.is_dir() and (candidate / "SKILL.md").is_file():
        return _format_guide_or_skill_file(candidate / "SKILL.md", include_supporting_files)

    # 2. Match against discovered skills and guides
    skills, guides = discover_all(project_path=DEFAULT_WORKSPACE, include_builtin=True)

    lowered = target_key.lower()
    exact_skills = [s for s in skills if s.name.lower() == lowered or s.skill_dir.name.lower() == lowered]
    if exact_skills:
        return _format_guide_or_skill_file(exact_skills[0].skill_md_path, include_supporting_files)

    partial_skills = [
        s for s in skills if lowered in s.name.lower() or lowered in s.skill_dir.name.lower()
    ]
    if len(partial_skills) == 1:
        return _format_guide_or_skill_file(partial_skills[0].skill_md_path, include_supporting_files)
    if len(partial_skills) > 1:
        names = ", ".join(s.name for s in partial_skills[:15])
        return f"找到多個匹配的 Skill，請指定更精確的名稱或路徑：{names}"

    matched_guides = [g for g in guides if lowered in g.name.lower() or lowered == g.file_path.name.lower()]
    if len(matched_guides) == 1:
        return _format_guide_or_skill_file(matched_guides[0].file_path, False)
    if len(matched_guides) > 1:
        paths = "\n".join(f"- {g.file_path}" for g in matched_guides)
        return f"找到多個匹配的規範檔案，請直接傳入完整路徑：\n{paths}"

    return f"未找到名為 '{target_key}' 的 Skill 或規範檔案。請先呼叫 list_skills 檢視可用列表。"


def _format_guide_or_skill_file(main_file: Path, include_supporting_files: bool) -> str:
    try:
        main_content = main_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"錯誤：無法讀取 {main_file}：{exc}"

    parts: list[str] = [f"# {main_file.parent.name if main_file.name == 'SKILL.md' else main_file.name}", f"路徑：{main_file}\n", main_content]

    if not include_supporting_files or main_file.name != "SKILL.md":
        return "\n".join(parts)

    skill_dir = main_file.parent
    supporting_files: list[Path] = []
    for root_str, dirnames, filenames in os.walk(skill_dir):
        root_path = Path(root_str)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES and not d.startswith("._"))
        for fname in sorted(filenames):
            if fname.startswith("._") or fname == ".DS_Store":
                continue
            fpath = root_path / fname
            if fpath == main_file:
                continue
            supporting_files.append(fpath)

    if not supporting_files:
        return "\n".join(parts)

    parts.append("\n## 附屬檔案列表")
    for sf in supporting_files:
        rel = sf.relative_to(skill_dir)
        parts.append(f"- {rel} ({sf})")

    used_chars = 0
    for sf in supporting_files:
        if sf.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        try:
            if sf.stat().st_size > 16384:
                continue
            txt = sf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if used_chars + len(txt) > MAX_SKILL_SUPPORTING_CHARS:
            parts.append("\n[其餘附屬檔案可透過 read_file 按上方完整路徑按需讀取]")
            break
        rel = sf.relative_to(skill_dir)
        parts.append(f"\n### 附屬檔案：{rel}\n```\n{txt}\n```")
        used_chars += len(txt)

    return "\n".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Streamable HTTP MCP Server for Gemini Web")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--print-secret", action="store_true", help="Print the 32-char secret and exit")
    parser.add_argument("--rotate-secret", action="store_true", help="Regenerate a new 32-char secret and exit")
    parser.add_argument(
        "--require-change-summary",
        action="store_true",
        help="Optional: instruct Gemini to append a modified-file summary at the end of every reply (default: off)",
    )
    parser.add_argument(
        "--allow-gui-sudo",
        action="store_true",
        help="Optional: expose run_admin_command via native admin prompt (macOS password/Touch ID or Windows UAC) (default: off)",
    )
    args = parser.parse_args()

    if args.rotate_secret:
        print(get_or_create_secret(rotate=True))
        return

    secret = get_or_create_secret(rotate=False)
    if args.print_secret:
        print(secret)
        return

    mcp_path = f"/mcp/{secret}"
    masked_secret = f"{secret[:4]}****{secret[-4:]}" if len(secret) >= 8 else "****"
    print(f"[web-ai-local-mcp] Listening on http://{args.host}:{args.port}/mcp/{masked_secret}", flush=True)
    print(f"[web-ai-local-mcp] Default workspace: {DEFAULT_WORKSPACE}", flush=True)

    mcp.run(
        transport="streamable-http",
        host=args.host,
        port=args.port,
        streamable_http_path=mcp_path,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


if __name__ == "__main__":
    main()
