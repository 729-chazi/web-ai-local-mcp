"""Local Streamable HTTP MCP bridge for Gemini Web -> Mac iOS development."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import base64
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
import difflib
import fnmatch
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def _load_dotenv_defaults(env_path: Path) -> None:
    """Load KEY=VALUE defaults from .env without overriding existing process env (safe across hot-restart)."""
    if not env_path.is_file():
        return
    try:
        raw_text = env_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            continue
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if key not in os.environ:
            os.environ[key] = val


_load_dotenv_defaults(Path(__file__).resolve().parent / ".env")

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon, ImageContent, TextContent, ToolAnnotations
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from activity_monitor import (
    MAX_ROLLBACK_BYTES,
    activity_group_key,
    get_delegate_lifecycle_view,
    activity_scope_identity,
    combine_activity_groups,
    build_live_summary,
    check_same_origin_request,
    claim_rollback_snapshot,
    clear_swarm_board,
    commit_rollback_snapshot,
    count_unified_diff_lines,
    get_activity_snapshot,
    get_recent_events,
    get_swarm_snapshot,
    init_swarm_board,
    is_local_only_request,
    is_recorded_file_path,
    post_swarm_message,
    record_activity,
    release_rollback_claim,
    rename_session,
    render_activity_html,
    update_swarm_task,
)
from checkpoints import (
    add_steering_note,
    consume_steering_notes,
    delete_steering_note,
    get_checkpoint_diff,
    list_checkpoints,
    list_steering_notes,
    record_checkpoint_file,
    rollback_checkpoint,
)
from code_outline import (
    SUPPORTED_EXTENSIONS,
    detect_language,
    extract_outline,
    format_outline_lines,
    summarize_diff_symbols,
)
from headless_resume import (
    acquire_foreground_resume_lease,
    dispatch_delegate_task,
    format_delegate_mode_tag,
    get_aistudio_doctor_snapshot,
    get_default_headless_lock_model,
    get_watcher_snapshot,
    launch_watcher_login,
    aistudio_close_session,
    aistudio_followup,
    aistudio_failure_activity_suffix,
    register_watched_session,
    release_foreground_resume_lease,
    is_managed_resume_session,
    is_watcher_enabled,
    summarize_session_for_bridge,
    worker_rpc_pending_count,
    try_freeze_worker_rpc,
    unfreeze_worker_rpc,
    restore_watcher_config,
    retire_delegate_task,
    run_aistudio_web_task,
    schedule_delegate_chat_cleanup,
    set_activity_hook,
    toggle_watcher,
    trigger_headless_resume,
)
from hooks_engine import (
    match_action_rules,
    run_post_edit_hooks,
    run_pre_write_syntax_gate,
)
from mcp_server import (
    _MAX_SHA256_READ_BYTES,
    _SHA256_HEX_RE,
    _atomic_write_bytes,
    _atomic_write_text,
    _compute_file_sha256_prefix,
    _find_symlink_in_path,
    _human_size,
    _is_binary_bytes,
    _normalize_expected_sha256,
    _verify_expected_sha256,
    auto_save_compact_handoff,
    build_context_pack as _build_context_pack_impl,
    check_duplicate_read,
    execute_work_gate,
    format_diagnostics_report,
    get_any_handoff_recommendation,
    get_latest_active_gate_sid,
    invalidate_read_cache,
    is_code_mode_available,
    record_read_cache,
    record_session_tool_output,
    reset_read_cache,
    reset_session_budget,
    run_check_diagnostics,
    run_environment_doctor,
    run_readonly_script as _run_readonly_script_impl,
    shutdown_code_mode_pool,
    shutdown_diagnostics_pool,
)
from code_graph import run_codegraph_explore
from orchestrator import (
    build_sibling_radar_hint,
    check_before_command,
    check_before_write,
    consume_commit_bypass,
    extract_changed_symbols_from_diff,
    extract_command_scope_targets,
    format_heartbeat,
    make_project_session_id,
    parse_project_scope,
    record_command_result,
    record_file_mutated,
    record_file_read,
    record_search,
    restore_mutation_state,
    snapshot_mutation_state,
)
from sandbox_mac import (
    get_sandbox_status,
    set_sandbox_enabled,
    wrap_command_argv,
)
from web_capture import capture_web_page_sync
from remote_view import (
    MOBILE_COOKIE_NAME,
    get_mobile_access_info,
    get_or_create_mobile_token,
    is_authorized_lan_editor,
    is_authorized_readonly_viewer,
    is_https_request,
    is_loopback_host,
    is_rate_limited,
    make_session_cookie_value,
    record_auth_failure,
    verify_mobile_token,
)
from interactive_handoff import (
    clear_session_handoff,
    list_session_handoffs,
    load_session_handoff,
    save_session_handoff,
)
from local_subagent import DEFAULT_ACCOUNT_ID as DEFAULT_SUBAGENT_ACCOUNT_ID
from local_subagent import DEFAULT_BACKEND as DEFAULT_SUBAGENT_BACKEND
from local_subagent import run_parallel_web_subagents
from project_memory import (
    discover_project_memories,
    is_memory_write_active,
    read_memory_content,
    save_memory_entry,
)
from safety import (
    HOME_DIR,
    extract_pending_shell_tail,
    fold_shell_line_continuations,
    get_default_workspace,
    has_unclosed_shell_context,
    is_protected_write_path,
    match_high_risk_command,
    set_default_workspace,
    validate_command_async,
)
from secrets_guard import (
    REDACTED_WRITE_ERROR,
    get_secret_env,
    has_new_redacted_placeholder,
    is_protected_secret_file,
    redact_secrets,
    register_runtime_mcp_secret,
)
from skills_scanner import (
    SKIP_DIR_NAMES,
    discover_all,
    discover_global_rule_files,
    find_project_rule_files,
)
from activity_scope import registered_delegate_group

from task_bus import (
    TaskGateContext,
    abort_undispatched_task as bus_abort_undispatched_task,
    cancel_task as bus_cancel_task,
    claim_pending_task as bus_claim_pending_task,
    create_task as bus_create_task,
    format_task_for_agent as bus_format_task_for_agent,
    get_task as bus_get_task,
    get_control_task as bus_get_control_task,
    get_task_gate_context as bus_get_task_gate_context,
    get_task_activity_group as bus_get_task_activity_group,
    list_tasks as bus_list_tasks,
    mark_task_dispatched as bus_mark_task_dispatched,
    mark_task_needs_human as bus_mark_task_needs_human,
    record_wait_ended as bus_record_wait_ended,
    report_task_done as bus_report_task_done,
    summarize_tasks as bus_summarize_tasks,
    wait_for_task as bus_wait_for_task,
)

BASE_DIR = Path(__file__).resolve().parent
SECRET_FILE = BASE_DIR / ".mcp_secret"
SECRET_ALPHABET = string.ascii_letters + string.digits
SECRET_LENGTH = 32

MAX_READ_BYTES = 65536
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_COMMAND_OUTPUT_CHARS = 20000
MAX_SKILL_SUPPORTING_CHARS = 24000

TEXT_EXTENSIONS = {
    ".md",
    ".txt",
    ".py",
    ".sh",
    ".zsh",
    ".bash",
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
        register_runtime_mcp_secret(env_secret)
        return env_secret

    if not rotate and SECRET_FILE.is_file():
        existing = SECRET_FILE.read_text(encoding="utf-8").strip()
        if len(existing) == SECRET_LENGTH and existing.isalnum():
            register_runtime_mcp_secret(existing)
            return existing

    new_secret = "".join(secrets.choice(SECRET_ALPHABET) for _ in range(SECRET_LENGTH))
    fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as sf:
        sf.write(new_secret + "\n")
    register_runtime_mcp_secret(new_secret)
    return new_secret


def _resolve_path(raw_path: str) -> Path:
    """Resolve empty/relative paths against the active default workspace while allowing cross-drive paths."""
    ws = get_default_workspace()
    cleaned = raw_path.strip()
    if not cleaned or cleaned == ".":
        return ws
    expanded = os.path.expanduser(cleaned)
    p = Path(expanded)
    if not p.is_absolute():
        p = ws / p
    return Path(os.path.abspath(str(p)))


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


def _is_delegate_enabled() -> bool:
    if "--enable-delegate" in sys.argv:
        return True
    return os.environ.get("MCP_ENABLE_DELEGATE", "0").strip().lower() in {"1", "true", "yes", "on"}


def _is_swarm_enabled() -> bool:
    for key in ("MCP_ENABLE_SWARM", "MCP_ENABLE_SWARM_TOOLS"):
        if os.environ.get(key, "0").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


def _is_worktree_enabled() -> bool:
    for key in ("MCP_ENABLE_WORKTREE", "MCP_ENABLE_SWARM_TOOLS"):
        if os.environ.get(key, "0").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


REQUIRE_CHANGE_SUMMARY = _is_change_summary_enabled()
ALLOW_GUI_SUDO = _is_gui_sudo_enabled()
ENABLE_DELEGATE = _is_delegate_enabled()
ENABLE_SWARM = _is_swarm_enabled()
ENABLE_WORKTREE = _is_worktree_enabled()

_VALID_PERMISSION_MODES = ("full", "confirm", "edit", "readonly")
_PERMISSION_MODE_LABELS = {
    "full": "全权限",
    "confirm": "高危确认",
    "edit": "仅改代码",
    "readonly": "只读锁",
}
_PERMISSION_LOCK = threading.Lock()
_raw_init_perm = os.environ.get("LOCAL_MCP_PERMISSION_MODE", "").strip().lower()
_raw_init_confirm = os.environ.get("LOCAL_MCP_CONFIRM_HIGH_RISK", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
if not _raw_init_perm:
    _PERMISSION_MODE = "confirm" if _raw_init_confirm else "full"
elif _raw_init_perm in _VALID_PERMISSION_MODES:
    _PERMISSION_MODE = _raw_init_perm
else:
    _PERMISSION_MODE = "readonly"
    print(
        f"[web-ai-local-mcp] 警告：LOCAL_MCP_PERMISSION_MODE={_raw_init_perm!r} 无效，"
        "已按安全降级原则默认锁定为 readonly 模式。",
        file=sys.stderr,
    )


def get_permission_mode() -> str:
    with _PERMISSION_LOCK:
        return _PERMISSION_MODE


def set_permission_mode(mode: str) -> str:
    global _PERMISSION_MODE
    cleaned = str(mode or "").strip().lower()
    if cleaned not in _VALID_PERMISSION_MODES:
        raise ValueError(f"invalid_permission_mode:{mode}")
    with _PERMISSION_LOCK:
        _PERMISSION_MODE = cleaned
    return cleaned


def _check_permission(
    action: str,
    target: str,
    *,
    required: str,
    sid: str = "default",
    cname: str = "",
    detail: str = "",
    project_hint: str = "",
    project_hints: list[str] | None = None,
) -> str | None:
    """Enforce live permission profile ('full' | 'confirm' | 'edit' | 'readonly') and log blocked attempts."""
    mode = get_permission_mode()
    if mode in ("full", "confirm"):
        return None
    if required == "edit" and mode == "edit":
        return None
    mode_label = _PERMISSION_MODE_LABELS.get(mode, mode)
    need_label = "仅改代码、高危确认或全权限" if required == "edit" else "高危确认或全权限"
    record_activity(
        action,
        target,
        f"当前处于「{mode_label}」模式，已拦截",
        category="mutation",
        detail=detail,
        status="blocked",
        print_to_terminal=True,
        session_id=sid,
        client_name=cname,
        project_hint=project_hint,
        project_hints=project_hints,
    )
    return (
        f"权限拦截：当前本机监控页处于「{mode_label}」模式，已禁止执行 {action}。"
        f"如需放行，请用户在本地监控页顶部将权限切换为「{need_label}」。"
    )

SERVER_INSTRUCTIONS = (
    "Local Mac MCP bridge (cross-drive supported). "
    f"Workspace: {get_default_workspace()}. "
    "FAST ROUTING: "
    "1) Orient with `inspect_project(path)` or `build_context_pack(path, query=..., symbols=..., entry_files=...)` (codegraph + callers + AST slices in 1 call). "
    "2) Read up to 10 files/symbols/outlines in 1 call via `read_file(files=[...])` (96 KB default batch budget; unchanged re-reads auto-dedup unless `force=True`). "
    "3) Search concurrently via `search_files(queries=[...])` (up to 8; `mode='files'|'symbols'`); check compiler/syntax fast via `check_diagnostics(paths=[...])`; run multi-step read-only cross-file audits in 1 turn via `run_readonly_script(code=..., path=...)`. "
    "4) Edit up to 16 places atomically via `edit_file(edits=[...])` (+ optional `verify_command`, `rollback_on_verify_fail=True`). "
    "5) Run up to 6 commands via `run_command(commands=[...])`; for >30s builds/tests use `background=True`, then manage with `background_job(action='wait'|'list'|'stop'|'input')`. "
    "6) Use `skills`, `project_memory`, and `handoff` on demand; prefer built-in `invoke_subagent` for text reviews and `ask_local_ai` for local images/PDFs. "
    "7) Auto-Orchestrator (`work_gate`): read before edit; multi-file changes call `submit_plan`, then `mark_review(passed=True)` before `git commit`. "
    "On automated subagent wakeups missing local tools, summarize and end with `[NEED_MCP_RESUME]` on its own line. "
    "Legacy aliases: wait/control_background_job->background_job; read/save_project_memory->project_memory; read/write_handoff->handoff."
    + (
        " Visual inspection enabled via `read_image(path, question=...)` and `capture_simulator(question=..., device='booted')`."
        if os.environ.get("LOCAL_MCP_VISION_CMD", "").strip()
        else " On macOS, call `capture_simulator(device='booted')` for iOS Simulator screenshots."
    )
    + (
        " After `write_file` or `edit_file`, append a concise list of modified files."
        if REQUIRE_CHANGE_SUMMARY
        else ""
    )
)

def _extract_session_info(ctx: Context | None) -> tuple[str, str]:
    """Extract a stable session identifier and optional client name from MCP Context.

    In stateless HTTP mode (``stateless_http=True``), clients may omit
    ``mcp-session-id`` and each HTTP request constructs a fresh ``ctx.session``
    instance. Falling back to ``id(ctx.session)`` would mint a new ephemeral
    session ID on every tool call and break cross-call state (Read-Before-Edit,
    work_gate PLAN/EXECUTE continuity, action-rule deduplication, and background
    job notifications). When ``mcp-session-id`` is absent, fall back to a stable
    key derived from ``client_name`` (or ``"default"``).
    """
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
            cparams = getattr(sess, "client_params", None)
            cinfo = getattr(cparams, "clientInfo", None) if cparams else None
            cname = getattr(cinfo, "name", "") if cinfo else ""
            if cname:
                client_name = str(cname).strip()
    except Exception:
        pass
    if not sid:
        sid = f"client:{client_name}" if client_name else "default"
    return sid, client_name


_PROJECT_VCS_MARKERS = (".git", ".hg", ".svn")
_PROJECT_BUILD_MARKERS = (
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "Package.swift",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "CMakeLists.txt",
)
_LAST_GATE_SCOPE_BY_SID: OrderedDict[str, str] = OrderedDict()
_LAST_GATE_SCOPE_LOCK = threading.Lock()
_MAX_GATE_SCOPE_CACHE = 100


def _resolve_project_scope(path_or_cwd: str | Path) -> Path:
    """Resolve deterministic project root for isolating orchestrator gate state across parallel windows."""
    p = path_or_cwd if isinstance(path_or_cwd, Path) else _resolve_path(str(path_or_cwd or ""))
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    start_dir = resolved if resolved.is_dir() else resolved.parent

    try:
        home_dir = Path.home().resolve()
    except OSError:
        home_dir = Path.home()
    try:
        default_ws = get_default_workspace().resolve()
    except OSError:
        default_ws = get_default_workspace()

    stop_dirs = {Path("/"), Path("/Volumes"), home_dir}
    vcs_root: Path | None = None
    build_root: Path | None = None

    cur = start_dir
    for _ in range(64):
        if cur in stop_dirs or cur == cur.parent:
            break
        try:
            if any((cur / m).exists() for m in _PROJECT_VCS_MARKERS):
                vcs_root = cur
                break
            if build_root is None and any((cur / m).is_file() for m in _PROJECT_BUILD_MARKERS):
                build_root = cur
        except OSError:
            pass
        cur = cur.parent

    if vcs_root is not None:
        return vcs_root
    if build_root is not None:
        return build_root
    if default_ws not in stop_dirs:
        try:
            start_dir.relative_to(default_ws)
            return default_ws
        except ValueError:
            pass
    return start_dir


def _remember_gate_scope(base_sid: str, gate_sid: str) -> None:
    key = (base_sid or "default").strip() or "default"
    with _LAST_GATE_SCOPE_LOCK:
        _LAST_GATE_SCOPE_BY_SID[key] = gate_sid
        _LAST_GATE_SCOPE_BY_SID.move_to_end(key)
        while len(_LAST_GATE_SCOPE_BY_SID) > _MAX_GATE_SCOPE_CACHE:
            _LAST_GATE_SCOPE_BY_SID.popitem(last=False)


def _scope_sid_for_path(base_sid: str, path_or_cwd: str | Path, *, remember: bool = True) -> str:
    scope_root = _resolve_project_scope(path_or_cwd)
    gate_sid = make_project_session_id(base_sid, scope_root)
    if remember:
        _remember_gate_scope(base_sid, gate_sid)
    return gate_sid


def _directory_identity(path: Path) -> tuple[int, int] | None:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        return None
    st = path.stat()
    if not stat.S_ISDIR(st.st_mode):
        return None
    return st.st_dev, st.st_ino


def _capture_delegate_task_gate(cwd: Path) -> TaskGateContext | None:
    """Best-effort capture of both canonical identities, not public task data."""
    try:
        cwd_id = _directory_identity(cwd)
        if cwd_id is None:
            return None
        scope = _resolve_project_scope(cwd)
        scope_id = _directory_identity(scope)
        if scope_id is None:
            return None
        if _directory_identity(cwd) != cwd_id or _directory_identity(scope) != scope_id:
            return None
        return TaskGateContext(cwd, cwd_id, scope, scope_id)
    except (OSError, RuntimeError, ValueError):
        return None


def _command_gate_scopes(
    base_sid: str,
    workdir: Path,
    command: str,
) -> dict[str, Any]:
    """按命令分段归属返回 {commit_sids, test_sids, focus_sids, focus_sid}（不提前写入 _LAST_GATE_SCOPE_BY_SID）。"""
    targets = extract_command_scope_targets(command, workdir)

    def _dirs_to_sids(dirs: list[Path]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for d in dirs:
            gsid = _scope_sid_for_path(base_sid, d, remember=False)
            if gsid not in seen:
                seen.add(gsid)
                out.append(gsid)
        return out

    commit_sids = _dirs_to_sids(targets["commit_dirs"])
    test_sids = _dirs_to_sids(targets["test_dirs"])
    focus_sids = _dirs_to_sids(targets["focus_dirs"]) or [_scope_sid_for_path(base_sid, workdir, remember=False)]
    return {
        "commit_sids": commit_sids,
        "test_sids": test_sids,
        "focus_sids": focus_sids,
        "focus_sid": focus_sids[-1],
    }


def _record_scoped_command_result(
    command: str,
    returncode: int,
    *,
    commit_sids: list[str] | None = None,
    test_sids: list[str] | None = None,
) -> str:
    """按分段归属分别更新 test 作用域与 commit 作用域，避免跨项目伪造测试通过或误清脏态。"""
    c_set = set(commit_sids or [])
    t_set = set(test_sids or [])
    ordered = list(dict.fromkeys([*(test_sids or []), *(commit_sids or [])]))
    notices: list[str] = []
    for gsid in ordered:
        n_msg = record_command_result(
            gsid,
            command,
            returncode,
            apply_test=(gsid in t_set),
            apply_commit=(gsid in c_set),
        )
        if n_msg:
            notices.append(n_msg)
    return "".join(notices)


def _is_tool_error_result(res: str) -> bool:
    return str(res or "").startswith(("错误：", "安全拦截：", "权限拒绝："))


def _get_last_gate_sid(base_sid: str) -> str:
    key = (base_sid or "default").strip() or "default"
    with _LAST_GATE_SCOPE_LOCK:
        return _LAST_GATE_SCOPE_BY_SID.get(key) or key


_ICON_FILE = Path(__file__).resolve().parent / "assets" / "icon.png"
_ICON_PUBLIC_URL = "https://raw.githubusercontent.com/729-chazi/web-ai-local-mcp/main/assets/icon.png"
_MAX_SERVER_ICON_BYTES = 64 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _load_server_icon_bytes() -> bytes:
    try:
        if not _ICON_FILE.is_file():
            return b""
        raw = _ICON_FILE.read_bytes()
        if 0 < len(raw) <= _MAX_SERVER_ICON_BYTES and raw.startswith(_PNG_MAGIC):
            return raw
    except OSError:
        pass
    return b""


_SERVER_ICON_BYTES = _load_server_icon_bytes()


def _build_server_icons() -> list[Icon]:
    icons: list[Icon] = [
        Icon(src=_ICON_PUBLIC_URL, mime_type="image/png", sizes=["128x128"]),
    ]
    if _SERVER_ICON_BYTES:
        b64 = base64.b64encode(_SERVER_ICON_BYTES).decode("ascii")
        icons.append(
            Icon(src=f"data:image/png;base64,{b64}", mime_type="image/png", sizes=["128x128"])
        )
    return icons


SERVER_VERSION = "2.10.0"

mcp = MCPServer(
    name="web-ai-local-mcp",
    title="Web AI Local MCP",
    description="读写本地代码与文件、执行终端与后台任务、按需加载 Skills 与项目记忆。",
    website_url="https://github.com/729-chazi/web-ai-local-mcp",
    icons=_build_server_icons(),
    version=SERVER_VERSION,
    instructions=SERVER_INSTRUCTIONS,
)

_FILE_LOCKS_GUARD = threading.Lock()
_FILE_LOCKS: dict[str, threading.Lock] = {}
_WORKSPACE_SWITCH_LOCK = threading.Lock()
_ACTIVE_WRITE_OPS = 0
_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.Lock] = {}
_REMINDED_RULE_ROOTS_GUARD = threading.Lock()
_REMINDED_RULE_ROOTS: set[str] = set()


class _TrackedFileLock:
    """Wrapper around a per-file threading.Lock that tracks active file write operations."""

    def __init__(self, lock: threading.Lock) -> None:
        self._lock = lock

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        global _ACTIVE_WRITE_OPS
        with _WORKSPACE_SWITCH_LOCK:
            _ACTIVE_WRITE_OPS += 1
        try:
            acquired = self._lock.acquire(blocking, timeout) if timeout >= 0 else self._lock.acquire(blocking)
        except BaseException:
            with _WORKSPACE_SWITCH_LOCK:
                _ACTIVE_WRITE_OPS = max(0, _ACTIVE_WRITE_OPS - 1)
            raise
        if not acquired:
            with _WORKSPACE_SWITCH_LOCK:
                _ACTIVE_WRITE_OPS = max(0, _ACTIVE_WRITE_OPS - 1)
        return acquired

    def release(self) -> None:
        global _ACTIVE_WRITE_OPS
        self._lock.release()
        with _WORKSPACE_SWITCH_LOCK:
            _ACTIVE_WRITE_OPS = max(0, _ACTIVE_WRITE_OPS - 1)

    def locked(self) -> bool:
        return self._lock.locked()

    def __enter__(self) -> _TrackedFileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _get_active_write_ops_count() -> int:
    with _WORKSPACE_SWITCH_LOCK:
        return _ACTIVE_WRITE_OPS


def _get_file_lock(target: Path) -> _TrackedFileLock:
    try:
        key = os.path.normcase(str(target.resolve()))
    except OSError:
        key = os.path.normcase(str(target))
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FILE_LOCKS[key] = lock
        return _TrackedFileLock(lock)


def _get_repo_lock(repo_root: Path) -> _TrackedFileLock:
    try:
        key = os.path.normcase(str(repo_root.resolve()))
    except OSError:
        key = os.path.normcase(str(repo_root))
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[key] = lock
        return _TrackedFileLock(lock)


def _find_project_root_for_rules(target: Path) -> Path | None:
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    ws = get_default_workspace()
    if not resolved.is_relative_to(ws):
        return None
    cur = resolved if resolved.is_dir() else resolved.parent
    while cur != ws and cur.is_relative_to(ws):
        if find_project_rule_files(cur) or (cur / ".git").exists():
            return cur
        cur = cur.parent
    return None


def _build_rule_reminder_if_needed(target: Path) -> str:
    """Emit a one-time rule + memory reminder the first time a project root is accessed."""
    proj_root = _find_project_root_for_rules(target)
    if proj_root is None:
        return ""
    key = str(proj_root)
    with _REMINDED_RULE_ROOTS_GUARD:
        if key in _REMINDED_RULE_ROOTS:
            return ""

    rule_paths: list[str] = [str(g.file_path) for g in discover_global_rule_files()]
    rule_paths.extend(str(p) for p in find_project_rule_files(proj_root))
    hints: list[str] = []
    if rule_paths:
        unique_paths = list(dict.fromkeys(rule_paths))
        hints.append(
            "[规则提醒：检测到全局/项目规范文档，修改代码前请先用 read_file 阅读："
            + ", ".join(unique_paths)
            + "]"
        )
    mem_failed = False
    try:
        _, mem_entries = discover_project_memories(proj_root, include_antigravity=False)
        if mem_entries:
            sources = ", ".join(dict.fromkeys(e.source for e in mem_entries))
            hints.append(
                f"[记忆提醒：该项目检测到 {len(mem_entries)} 条跨会话/多 Agent 本地记忆（来源：{sources}），"
                f"需要查历史踩坑或架构决策时请调用 project_memory(action=\"list\", project_path=\"{proj_root}\", query=\"关键词\") 按需检索]"
            )
    except Exception:
        mem_failed = True
    if not hints:
        return ""
    if not mem_failed:
        with _REMINDED_RULE_ROOTS_GUARD:
            _REMINDED_RULE_ROOTS.add(key)
    return "\n\n" + "\n".join(hints)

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


_SERVER_BOOT_ID = secrets.token_hex(8)
_START_CWD = os.getcwd()
_START_SCRIPT = str(Path(sys.argv[0]).resolve()) if sys.argv and sys.argv[0] else str(Path(__file__).resolve())


from mcp_server.auth_utils import sanitize_log_line
from mcp_server.tool_metrics import (
    get_detailed_metrics as get_tool_metrics_detailed,
    get_health_summary as get_tool_metrics_health_summary,
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "version": SERVER_VERSION,
            "workspace_exists": get_default_workspace().is_dir(),
            "boot_id": _SERVER_BOOT_ID,
            "delegate": {
                "enabled": ENABLE_DELEGATE,
                **bus_summarize_tasks(),
            },
            "tools": get_tool_metrics_health_summary(),
        }
    )


@mcp.custom_route("/activity/metrics", methods=["GET"])
async def activity_metrics(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return JSONResponse(
        {
            "ok": True,
            "version": SERVER_VERSION,
            "boot_id": _SERVER_BOOT_ID,
            "delegate": {
                "enabled": ENABLE_DELEGATE,
                **bus_summarize_tasks(),
            },
            "tools": get_tool_metrics_detailed(),
        }
    )


@mcp.custom_route("/favicon.ico", methods=["GET"])
@mcp.custom_route("/favicon.png", methods=["GET"])
@mcp.custom_route("/apple-touch-icon.png", methods=["GET"])
async def favicon_route(_request: Request) -> Response:
    if not _SERVER_ICON_BYTES:
        return Response(status_code=404)
    return Response(
        content=_SERVER_ICON_BYTES,
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


_SERVER_BIND_HOST = "127.0.0.1"
_SERVER_BIND_PORT = 8765


@mcp.custom_route("/m/{token}", methods=["GET"])
async def mobile_readonly_login(request: Request) -> Response:
    if is_rate_limited(request):
        return HTMLResponse("429 Too Many Requests: 请稍后再试", status_code=429)
    token = str(request.path_params.get("token") or "").strip()
    if not verify_mobile_token(token, request):
        record_auth_failure(request)
        return HTMLResponse("403 Forbidden: 手机监控密钥无效或已重置", status_code=403)
    resp = RedirectResponse(
        url="/activity",
        status_code=302,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
    resp.set_cookie(
        key=MOBILE_COOKIE_NAME,
        value=make_session_cookie_value(request),
        max_age=30 * 86400,
        path="/activity",
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    return resp


@mcp.custom_route("/activity", methods=["GET"])
async def activity_page(request: Request) -> HTMLResponse:
    if not is_local_only_request(request) and not is_authorized_readonly_viewer(request):
        return HTMLResponse(
            "403 Forbidden: 监控页仅限本机访问，或使用电脑端生成的手机只读监控链接登录",
            status_code=403,
        )
    return HTMLResponse(
        render_activity_html(),
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@mcp.custom_route("/scripts/gemini-mcp-auto-resume.user.js", methods=["GET"])
async def userscript_route(request: Request) -> Response:
    if not is_local_only_request(request):
        return Response("403 Forbidden: 脚本仅限本机访问 (127.0.0.1)", status_code=403)
    script_path = BASE_DIR / "scripts" / "gemini-mcp-auto-resume.user.js"
    if not script_path.is_file():
        return Response("404 Not Found: 未找到 gemini-mcp-auto-resume.user.js", status_code=404)
    return Response(
        content=script_path.read_text(encoding="utf-8"),
        media_type="application/javascript; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


_HIGH_RISK_LOCK = threading.Lock()
try:
    _HIGH_RISK_APPROVAL_TIMEOUT = max(15, min(int(os.environ.get("MCP_APPROVAL_TIMEOUT_SECONDS", "90")), 300))
except ValueError:
    _HIGH_RISK_APPROVAL_TIMEOUT = 90
_PENDING_APPROVALS: dict[str, dict[str, Any]] = {}


def get_high_risk_confirm() -> bool:
    return get_permission_mode() == "confirm"


def set_high_risk_confirm(enabled: bool) -> bool:
    if enabled:
        set_permission_mode("confirm")
        return True
    if get_permission_mode() == "confirm":
        set_permission_mode("full")
    return False


def _get_pending_approvals_summary() -> list[dict[str, Any]]:
    now = time.time()
    out: list[dict[str, Any]] = []
    with _HIGH_RISK_LOCK:
        for aid, item in _PENDING_APPROVALS.items():
            if item.get("status") != "pending":
                continue
            rem = max(0, int(float(item.get("expires_at") or now) - now))
            out.append(
                {
                    "id": aid,
                    "tool": item.get("tool", "run_command"),
                    "command": item.get("command_preview", ""),
                    "cwd": item.get("cwd", ""),
                    "reason": item.get("reason", ""),
                    "session_id": item.get("session_id", ""),
                    "remaining_seconds": rem,
                    "created_at": item.get("created_at", now),
                }
            )
    out.sort(key=lambda x: x["created_at"])
    return out


def _resolve_pending_approval(approval_id: str, decision: str) -> tuple[bool, str]:
    cleaned_id = str(approval_id or "").strip()
    dec = str(decision or "").strip().lower()
    if dec not in {"approve", "reject"}:
        return False, "无效的审批决定（仅支持 approve 或 reject）。"
    with _HIGH_RISK_LOCK:
        item = _PENDING_APPROVALS.get(cleaned_id)
        if not item:
            return False, "未找到对应的待审批请求（可能已超时或处理完成）。"
        if item.get("status") != "pending":
            return False, f"该请求已处理（当前状态：{item.get('status')}）。"
        item["status"] = "approved" if dec == "approve" else "rejected"
        loop = item.get("loop")
        ev = item.get("event")
    if loop is not None and ev is not None:
        try:
            loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass
    return True, ("已批准执行该高危命令" if dec == "approve" else "已拒绝执行该高危命令")


async def _wait_high_risk_approval_if_needed(
    tool_name: str,
    command: str,
    workdir: Path,
    sid: str,
    cname: str,
) -> str | None:
    """高危确认开关开启且命令命中高危规则时，挂起等待 /activity 人工批准，超时自动拒绝。"""
    if not get_high_risk_confirm():
        return None
    reason = match_high_risk_command(command)
    if not reason:
        return None

    aid = "apr-" + secrets.token_hex(4)
    now = time.time()
    ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    cmd_preview = _summarize_command(command, 160)
    with _HIGH_RISK_LOCK:
        _PENDING_APPROVALS[aid] = {
            "id": aid,
            "tool": tool_name,
            "command_preview": cmd_preview,
            "cwd": str(workdir),
            "reason": reason,
            "session_id": sid,
            "created_at": now,
            "expires_at": now + _HIGH_RISK_APPROVAL_TIMEOUT,
            "status": "pending",
            "event": ev,
            "loop": loop,
        }

    await asyncio.to_thread(
        record_activity,
        "high_risk_approval",
        cmd_preview,
        f"等待确认：{reason}（超时 {_HIGH_RISK_APPROVAL_TIMEOUT}s）",
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})\napproval_id: {aid}",
        status="pending",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
    )

    try:
        try:
            await asyncio.wait_for(ev.wait(), timeout=_HIGH_RISK_APPROVAL_TIMEOUT)
        except asyncio.TimeoutError:
            with _HIGH_RISK_LOCK:
                item = _PENDING_APPROVALS.get(aid)
                if item and item.get("status") == "pending":
                    item["status"] = "timeout"

        with _HIGH_RISK_LOCK:
            item = _PENDING_APPROVALS.get(aid)
            final_status = str(item.get("status") if item else "timeout")
    finally:
        with _HIGH_RISK_LOCK:
            _PENDING_APPROVALS.pop(aid, None)

    if final_status == "approved":
        await asyncio.to_thread(
            record_activity,
            "high_risk_approval",
            cmd_preview,
            f"已人工批准：{reason}",
            category="mutation",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return None

    if final_status == "rejected":
        msg = f"安全拦截：用户已在 /activity 监控页拒绝执行该高危命令（原因：{reason}）。"
        await asyncio.to_thread(
            record_activity,
            "high_risk_approval",
            cmd_preview,
            f"人工拒绝：{reason}",
            category="mutation",
            detail=f"$ {command}\n(cwd: {workdir})",
            status="blocked",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        return msg

    msg = f"安全拦截：高危命令等待人工确认超时（{_HIGH_RISK_APPROVAL_TIMEOUT}s），已自动拒绝执行（原因：{reason}）。"
    await asyncio.to_thread(
        record_activity,
        "high_risk_approval",
        cmd_preview,
        f"确认超时自动拒绝：{reason}",
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})",
        status="blocked",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
    )
    return msg


def _background_activity_group(job: dict[str, Any]) -> str:
    return str(job.get("activity_group") or activity_group_key(
        "start_background_command", project_hint=str(job.get("cwd") or ""),
    ))


def _background_wait_group(jobs: list[dict[str, Any]]) -> str:
    ids = {
        j["activity_scope"] if "activity_scope" in j else activity_scope_identity(str(j.get("cwd") or ""))
        for j in jobs
    }
    known = {identity for identity in ids if identity}
    if len(known) > 1:
        return "跨范围操作" if "" in ids else "跨项目操作"
    return combine_activity_groups([_background_activity_group(j) for j in jobs], "wait_background_job")


def _get_running_bg_jobs_summary() -> list[dict[str, Any]]:
    now = time.time()
    now_mono = time.monotonic()
    out: list[dict[str, Any]] = []
    for jid, job in reversed(list(_BG_JOBS.items())):
        if job.get("finished_at") is None:
            raw_cmd = str(job.get("command") or "").strip()
            first_line = (raw_cmd.splitlines()[0] if raw_cmd else "")[:60]
            started = float(job.get("started_at") or now)
            idle_secs = int(_refresh_bg_job_output_activity(job, now_mono))
            stall_limit = int(job.get("stall_seconds") or _BG_STALL_SECONDS)
            out.append(
                {
                    "job_id": jid,
                    "elapsed": max(0, int(now - started)),
                    "idle_seconds": idle_secs,
                    "stalled": idle_secs >= stall_limit,
                    "interactive": bool(job.get("interactive", False)),
                    "command": first_line,
                    "cwd": str(job.get("cwd") or ""),
                    "session_id": _background_activity_group(job),
                }
            )
    return out


def _is_activity_admin_request(
    request: Request,
    *,
    require_same_origin_post: bool = False,
    require_same_origin_get: bool = False,
) -> bool:
    """Allow direct localhost OR authenticated direct-LAN mobile sessions (public/Cloudflare stays strictly read-only)."""
    if is_local_only_request(
        request,
        require_same_origin_post=require_same_origin_post,
        require_same_origin_get=require_same_origin_get,
    ):
        return True
    if is_authorized_lan_editor(request):
        return check_same_origin_request(
            request,
            require_same_origin_post=require_same_origin_post,
            require_same_origin_get=require_same_origin_get,
        )
    return False


@mcp.custom_route("/activity/events", methods=["GET"])
async def activity_events(request: Request) -> JSONResponse:
    is_local = is_local_only_request(request)
    is_lan_edit = (not is_local) and is_authorized_lan_editor(request)
    can_edit = is_local or is_lan_edit
    if not can_edit and not is_authorized_readonly_viewer(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    only_mut = request.query_params.get("only_mutations", "1") == "1"
    only_err = request.query_params.get("only_errors", "0") == "1"
    session_id = request.query_params.get("session_id", "all")

    review_events, review_groups, delegate_runs = await asyncio.to_thread(
        get_delegate_lifecycle_view, session_id, only_err
    )
    events, sessions, stats = await asyncio.to_thread(
        get_activity_snapshot, only_mut, session_id, only_err
    )
    # Lifecycle rows are view-only additions from the local durable receipts.
    # Keep the original activity journal/metrics intact.
    if review_events:
        events = sorted([*events, *review_events], key=lambda e: (e.get("iso_time", ""), e.get("delegate_phase_order", 0), e.get("id", 0)), reverse=True)
    if review_groups:
        by_group = {g["session_id"]: dict(g) for g in sessions}
        for g in review_groups:
            if g["session_id"] in by_group:
                by_group[g["session_id"]]["count"] += g["count"]
            else:
                by_group[g["session_id"]] = g
        sessions = list(by_group.values())
    if not can_edit:
        redacted_events = []
        for ev in events:
            item = dict(ev, can_rollback=False)
            if isinstance(item.get("run_id"), str) and len(item["run_id"]) > 12:
                item["run_id"] = item["run_id"][:12]
            redacted_events.append(item)
        events = redacted_events
    running_jobs = _get_running_bg_jobs_summary() if can_edit else []
    pending_approvals = _get_pending_approvals_summary() if can_edit else []
    swarm_snap = get_swarm_snapshot()
    live_summary = await asyncio.to_thread(
        build_live_summary,
        session_id,
        running_jobs,
        pending_approvals,
        swarm_snap,
    )
    watcher_snap = get_watcher_snapshot()
    if not can_edit:
        watcher_snap = {
            "connected": bool(watcher_snap.get("connected")),
            "paused": bool(watcher_snap.get("paused")),
        }
    access_mode = "local" if is_local else ("lan_edit" if is_lan_edit else "readonly")
    return JSONResponse(
        {
            "read_only_view": not can_edit,
            "access_mode": access_mode,
            "events": events,
            "sessions": sessions,
            "stats": stats,
            "delegate_runs": delegate_runs,
            "delegate_io_active": _delegate_io_active(),
            "delegate_worker_rpc_pending": worker_rpc_pending_count(),
            "running_jobs": running_jobs if session_id in ("", "all") else [
                j for j in running_jobs if j.get("session_id") == session_id
            ],
            "pending_approvals": pending_approvals,
            "watcher": watcher_snap,
            "high_risk_confirm": get_high_risk_confirm(),
            "live_summary": live_summary,
            "permission_mode": get_permission_mode(),
            "version": SERVER_VERSION,
            "boot_id": _SERVER_BOOT_ID,
            "swarm": swarm_snap,
            "checkpoints": list_checkpoints(session_id=session_id, limit=20, allow_rollback=can_edit),
            "steering_notes": list_steering_notes(session_id=session_id) if can_edit else {"pending": [], "delivered": []},
            "sandbox": get_sandbox_status() if can_edit else {"supported": False, "enabled": False},
            "workspace": str(get_default_workspace()) if is_local else "",
        },
        headers={"Cache-Control": "no-store"},
    )


@mcp.custom_route("/activity/mobile-access", methods=["GET"])
async def activity_mobile_access(request: Request) -> JSONResponse:
    if not is_local_only_request(request, require_same_origin_get=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    info = await asyncio.to_thread(
        get_mobile_access_info,
        port=_SERVER_BIND_PORT,
        lan_bound=_SERVER_BIND_HOST in ("0.0.0.0", "::"),
    )
    return JSONResponse({"ok": True, **info}, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/activity/mobile-access/rotate", methods=["POST"])
async def activity_mobile_access_rotate(request: Request) -> JSONResponse:
    if not is_local_only_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    await asyncio.to_thread(get_or_create_mobile_token, True)
    info = await asyncio.to_thread(
        get_mobile_access_info,
        port=_SERVER_BIND_PORT,
        lan_bound=_SERVER_BIND_HOST in ("0.0.0.0", "::"),
    )
    return JSONResponse({"ok": True, **info}, headers={"Cache-Control": "no-store"})


def _is_allowed_watcher_bridge_request(request: Request) -> bool:
    if not is_local_only_request(request):
        return False
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return False
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        try:
            parsed = urlparse(origin)
        except Exception:
            return False
        if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return False
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        allowed = (
            (scheme == "http" and host in ("127.0.0.1", "localhost"))
            or (scheme == "https" and host == "gemini.google.com" and parsed.port in (None, 443))
        )
        if not allowed:
            return False
    return True


@mcp.custom_route("/activity/watcher/toggle", methods=["POST"])
async def activity_watcher_toggle(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
        return JSONResponse({"ok": False, "error": "invalid_enabled"}, status_code=400)
    acct = payload.get("default_account_id")
    if not isinstance(acct, str) or not acct.strip():
        acct = payload.get("account_id")
    acct_str = acct.strip() if isinstance(acct, str) and acct.strip() else None
    try:
        snap = await asyncio.to_thread(toggle_watcher, bool(payload["enabled"]), acct_str)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=400)
    return JSONResponse({"ok": True, "watcher": snap})


@mcp.custom_route("/activity/watcher/login", methods=["POST"])
async def activity_watcher_login(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    acct = payload.get("account_id") if isinstance(payload.get("account_id"), str) else ""
    try:
        res = await asyncio.to_thread(launch_watcher_login, acct.strip() or None)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=400)
    return JSONResponse(res)


@mcp.custom_route("/activity/watcher/register", methods=["POST"])
async def activity_watcher_register(request: Request) -> JSONResponse:
    if not _is_allowed_watcher_bridge_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    url = payload.get("url") if isinstance(payload.get("url"), str) else ""
    title = payload.get("title") if isinstance(payload.get("title"), str) else ""
    acct = payload.get("account_id") if isinstance(payload.get("account_id"), str) else ""
    acct_email = payload.get("account_email") if isinstance(payload.get("account_email"), str) else ""
    reset_backoff = bool(payload.get("reset_backoff", False))
    lock_model = payload.get("lock_model") if isinstance(payload.get("lock_model"), str) else None
    fg_raw = payload.get("foreground_visible")
    foreground_visible = fg_raw if isinstance(fg_raw, bool) else None
    auto_resume_raw = payload.get("auto_resume_enabled")
    auto_resume_enabled = auto_resume_raw if isinstance(auto_resume_raw, bool) else None
    try:
        sess = await asyncio.to_thread(
            register_watched_session,
            url,
            title,
            acct,
            acct_email,
            reset_backoff=reset_backoff,
            lock_model=lock_model,
            foreground_visible=foreground_visible,
            auto_resume_enabled=auto_resume_enabled,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if sess.get("ok") is False and sess.get("reason") == "watcher_capacity":
        return JSONResponse({"ok": False, "reason": "watcher_capacity"}, status_code=409)
    # The page bridge needs only acknowledgement and minimal headless phase,
    # never local workspace names, account identities, errors, paths, or raw text.
    budget_rec = get_any_handoff_recommendation()
    return JSONResponse({
        "ok": True,
        "session": summarize_session_for_bridge(sess),
        "watcher_enabled": is_watcher_enabled(),
        "handoff_recommended": bool(budget_rec.get("handoff_recommended")),
        "session_kb": int(budget_rec.get("session_kb") or 0),
        "default_lock_model": get_default_headless_lock_model(),
    })


@mcp.custom_route("/activity/watcher/handoff_prepare", methods=["POST"])
async def activity_watcher_handoff_prepare(request: Request) -> JSONResponse:
    if not _is_allowed_watcher_bridge_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    title = str(payload.get("title") or "").strip()[:120]
    req_sid = str(payload.get("session_id") or "").strip()[:120]
    gate_sid = req_sid or get_latest_active_gate_sid()
    saved_proj = await asyncio.to_thread(
        auto_save_compact_handoff,
        gate_sid=gate_sid,
        title_hint=title,
        reason="一键换新窗自动保存接力快照",
    )
    if gate_sid:
        reset_session_budget(gate_sid)
        reset_read_cache(gate_sid)
    return JSONResponse({
        "ok": True,
        "saved": bool(saved_proj),
        "default_lock_model": get_default_headless_lock_model(),
    })


@mcp.custom_route("/activity/watcher/defaults", methods=["POST"])
async def activity_watcher_defaults(request: Request) -> JSONResponse:
    if not _is_allowed_watcher_bridge_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    budget_rec = get_any_handoff_recommendation()
    return JSONResponse({
        "ok": True,
        "watcher_enabled": is_watcher_enabled(),
        "handoff_recommended": bool(budget_rec.get("handoff_recommended")),
        "session_kb": int(budget_rec.get("session_kb") or 0),
        "default_lock_model": get_default_headless_lock_model(),
    })


@mcp.custom_route("/activity/watcher/lease", methods=["POST"])
async def activity_watcher_lease(request: Request) -> JSONResponse:
    if not _is_allowed_watcher_bridge_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    url = payload.get("url") if isinstance(payload.get("url"), str) else ""
    action = str(payload.get("action") or "acquire").strip().lower()
    try:
        if action == "release":
            lease_id = payload.get("lease_id") if isinstance(payload.get("lease_id"), str) else ""
            sent = bool(payload.get("sent", False))
            res = await asyncio.to_thread(
                release_foreground_resume_lease,
                url,
                lease_id=lease_id,
                sent=sent,
            )
            return JSONResponse({k: res[k] for k in ("ok", "released", "session") if k in res})
        if action != "acquire":
            return JSONResponse({"ok": False, "reason": "invalid_action"}, status_code=400)
        title = payload.get("title") if isinstance(payload.get("title"), str) else ""
        acct = payload.get("account_id") if isinstance(payload.get("account_id"), str) else ""
        acct_email = payload.get("account_email") if isinstance(payload.get("account_email"), str) else ""
        lock_model = payload.get("lock_model") if isinstance(payload.get("lock_model"), str) else None
        raw_sec = payload.get("lease_seconds")
        lease_seconds = float(raw_sec) if isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool) else 75.0
        res = await asyncio.to_thread(
            acquire_foreground_resume_lease,
            url,
            title=title,
            account_id=acct,
            account_email=acct_email,
            lock_model=lock_model,
            lease_seconds=lease_seconds,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({k: res[k] for k in ("ok", "reason", "lease_id", "expires_in", "session") if k in res})


@mcp.custom_route("/activity/watcher/trigger", methods=["POST"])
async def activity_watcher_trigger(request: Request) -> JSONResponse:
    if not _is_allowed_watcher_bridge_request(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    url = payload.get("url") if isinstance(payload.get("url"), str) else ""
    title = payload.get("title") if isinstance(payload.get("title"), str) else ""
    acct = payload.get("account_id") if isinstance(payload.get("account_id"), str) else ""
    acct_email = payload.get("account_email") if isinstance(payload.get("account_email"), str) else ""
    fp = payload.get("fingerprint") if isinstance(payload.get("fingerprint"), str) else ""
    lock_model = payload.get("lock_model") if isinstance(payload.get("lock_model"), str) else None
    managed = is_managed_resume_session(url)
    try:
        res = await asyncio.to_thread(
            trigger_headless_resume,
            url,
            title=title,
            account_id=acct,
            account_email=acct_email,
            fingerprint=fp,
            lock_model=lock_model,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    # Older hidden-tab userscripts already treat in_progress as a hard stop
    # (never fall back to local Enter). Do not expose internal attempt hashes.
    reason = res.get("reason")
    if (reason in ("submit_observation_pending", "delegate_binding_mismatch", "conversation_changed",
                   "still_generating", "approved_permission") or
            ((managed or is_managed_resume_session(url)) and reason not in
             ("resumed", "delegate_nudged", "resume_observed", "already_resumed", "model_lock_blocked"))):
        return JSONResponse({"ok": False, "reason": "in_progress"})
    return JSONResponse({k: res[k] for k in ("ok", "reason", "status") if k in res})


@mcp.custom_route("/activity/confirm-mode", methods=["POST"])
async def activity_set_confirm_mode(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
        return JSONResponse({"ok": False, "error": "invalid_enabled"}, status_code=400)
    enabled = set_high_risk_confirm(bool(payload["enabled"]))
    await asyncio.to_thread(
        record_activity,
        "permission_change",
        "高危命令确认开关",
        "已开启高危命令交互确认" if enabled else "已关闭高危命令交互确认",
        category="mutation",
        print_to_terminal=True,
    )
    return JSONResponse({"ok": True, "enabled": enabled})


@mcp.custom_route("/activity/approval", methods=["POST"])
async def activity_decide_approval(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    aid = str(payload.get("approval_id") or payload.get("id") or "").strip()
    decision = str(payload.get("decision") or "").strip().lower()
    ok, msg = _resolve_pending_approval(aid, decision)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 409)


@mcp.custom_route("/activity/permission", methods=["POST"])
async def activity_set_permission(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    raw_mode = str(payload.get("mode") or "").strip().lower()
    if raw_mode not in _VALID_PERMISSION_MODES:
        return JSONResponse({"ok": False, "error": "invalid_mode", "message": "无效的权限模式"}, status_code=400)
    prev = get_permission_mode()
    updated = set_permission_mode(raw_mode)
    if updated != prev:
        record_activity(
            "permission_change",
            f"{_PERMISSION_MODE_LABELS[prev]} → {_PERMISSION_MODE_LABELS[updated]}",
            f"当前权限：{_PERMISSION_MODE_LABELS[updated]}",
            category="mutation",
            print_to_terminal=True,
        )
    return JSONResponse({"ok": True, "mode": updated, "label": _PERMISSION_MODE_LABELS[updated]})


@mcp.custom_route("/activity/rename", methods=["POST"])
async def activity_rename(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    sid = str(payload.get("session_id") or "").strip()
    new_name = str(payload.get("name") or "")
    if not sid:
        return JSONResponse({"error": "missing_session_id"}, status_code=400)
    updated = await asyncio.to_thread(rename_session, sid, new_name)
    return JSONResponse({"ok": True, "session": updated})


@mcp.custom_route("/activity/bg-jobs/stop", methods=["POST"])
async def activity_stop_bg_job(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    jid = str(payload.get("job_id") or "").strip()
    if not jid:
        return JSONResponse({"error": "missing_job_id"}, status_code=400)
    try:
        msg = await _stop_background_job_impl(jid, ctx=None)
    except Exception as e:
        return JSONResponse({"ok": False, "message": f"停止任务异常：{e}"}, status_code=500)
    ok = not msg.startswith("错误") and not msg.startswith("警告")
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


# _atomic_write_bytes & _find_symlink_in_path 已迁至 mcp_server/file_utils.py


def _perform_rollback_sync(event_id: int, force: bool = False) -> tuple[int, dict[str, Any]]:
    t0 = time.monotonic()
    claim_state, snap = claim_rollback_snapshot(event_id)
    if claim_state == "already_rolled_back":
        return 409, {"ok": False, "error": "already_rolled_back", "message": "该改动已经撤销过了。"}
    if claim_state == "in_progress":
        return 409, {"ok": False, "error": "in_progress", "message": "该改动正在撤销中，请稍候。"}
    if claim_state != "claimed" or snap is None:
        return 404, {"ok": False, "error": "not_found", "message": "未找到该改动的回滚快照（可能服务已重启或超出近期快照缓存）。"}

    committed = False
    try:
        raw_target = Path(str(snap["target_path"]))
        before_existed = bool(snap.get("before_existed"))
        before_bytes = snap.get("before_bytes")
        expected_sha = str(snap.get("after_sha256") or "")

        with _get_file_lock(raw_target):
            bad_link = _find_symlink_in_path(raw_target)
            if bad_link is not None:
                return 409, {
                    "ok": False,
                    "error": "symlink_blocked",
                    "message": f"目标路径或祖先目录包含符号链接（{bad_link}），已拒绝回滚以防误改链接目标。",
                }
            if raw_target.exists() and raw_target.is_dir():
                return 409, {"ok": False, "error": "is_directory", "message": "目标路径当前是目录而非文件，无法回滚。"}

            target = _resolve_path(str(raw_target))
            if is_protected_write_path(target) or is_protected_secret_file(target):
                return 403, {"ok": False, "error": "forbidden", "message": f"安全拦截：禁止回滚受保护路径 {target}"}

            if target.is_file():
                try:
                    cur_bytes = target.read_bytes()
                except OSError as exc:
                    return 500, {"ok": False, "error": "read_failed", "message": f"读取当前文件失败：{exc}"}
                cur_sha = hashlib.sha256(cur_bytes).hexdigest()
                if not force and (not expected_sha or cur_sha != expected_sha):
                    return 409, {
                        "ok": False,
                        "conflict": True,
                        "message": "该文件在这次改动之后又被修改过，强制撤销会覆盖后续改动。",
                    }
            else:
                if not force:
                    return 409, {
                        "ok": False,
                        "conflict": True,
                        "message": "目标文件当前已不存在，确认仍要恢复回滚前的状态吗？",
                    }

            try:
                if before_existed:
                    if not isinstance(before_bytes, (bytes, bytearray)):
                        return 500, {"ok": False, "error": "missing_snapshot", "message": "快照内容缺失，无法恢复。"}
                    _atomic_write_bytes(target, bytes(before_bytes))
                    invalidate_read_cache([target])
                    action_desc = f"已恢复到事件 #{event_id} 修改前的版本"
                else:
                    target.unlink(missing_ok=True)
                    invalidate_read_cache([target])
                    action_desc = f"已删除事件 #{event_id} 新建的文件"
            except OSError as exc:
                return 500, {"ok": False, "error": "write_failed", "message": f"回滚写入失败：{exc}"}

            commit_rollback_snapshot(event_id)
            committed = True

        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "rollback_file",
            str(target),
            action_desc,
            category="mutation",
            duration_ms=dur_ms,
        )
        return 200, {"ok": True, "message": action_desc, "event_id": event_id}
    finally:
        if not committed:
            release_rollback_claim(event_id)


@mcp.custom_route("/activity/rollback", methods=["POST"])
async def activity_rollback_file(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    raw_eid = payload.get("event_id")
    if isinstance(raw_eid, bool) or raw_eid is None:
        return JSONResponse({"error": "invalid_event_id"}, status_code=400)
    try:
        event_id = int(raw_eid)
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid_event_id"}, status_code=400)
    if event_id <= 0:
        return JSONResponse({"error": "invalid_event_id"}, status_code=400)
    force = bool(payload.get("force", False))
    status_code, body = await asyncio.to_thread(_perform_rollback_sync, event_id, force)
    return JSONResponse(body, status_code=status_code)


@mcp.custom_route("/activity/checkpoints/diff", methods=["GET"])
async def activity_checkpoint_diff(request: Request) -> JSONResponse:
    is_local = is_local_only_request(request)
    if not is_local and not is_authorized_readonly_viewer(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    cid = (request.query_params.get("id") or "").strip()
    fpath = (request.query_params.get("path") or "").strip() or None
    try:
        max_lines = int(request.query_params.get("max_lines", "400"))
    except ValueError:
        max_lines = 400
    status_code, body = await asyncio.to_thread(get_checkpoint_diff, cid, fpath, max_lines)
    return JSONResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/activity/checkpoints/rollback", methods=["POST"])
async def activity_checkpoint_rollback(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    cid = str(payload.get("checkpoint_id") or "").strip()
    if not cid:
        return JSONResponse({"error": "invalid_checkpoint_id"}, status_code=400)
    force = bool(payload.get("force", False))
    t0 = time.monotonic()
    status_code, body = await asyncio.to_thread(
        rollback_checkpoint,
        cid,
        force=force,
        get_file_lock=_get_file_lock,
        atomic_write_bytes=_atomic_write_bytes,
        find_symlink_in_path=_find_symlink_in_path,
        resolve_path=_resolve_path,
        is_protected_write_path=is_protected_write_path,
        is_protected_secret_file=is_protected_secret_file,
    )
    if (
        (status_code == 200 and body.get("ok"))
        or bool(body.get("recovery_failed"))
        or (status_code == 500 and body.get("error") == "write_failed")
    ):
        reset_read_cache()
    if status_code == 200 and body.get("ok"):
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "rollback_checkpoint",
            cid,
            str(body.get("message") or f"整组回滚 {cid}"),
            category="mutation",
            duration_ms=dur_ms,
        )
    return JSONResponse(body, status_code=status_code)


@mcp.custom_route("/activity/steering-note", methods=["POST"])
async def activity_steering_note(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    action = str(payload.get("action") or "add").strip().lower()
    if action == "add":
        text = str(payload.get("text") or "")
        sid = str(payload.get("session_id") or "all").strip() or "all"
        status_code, body = await asyncio.to_thread(add_steering_note, text, sid)
        return JSONResponse(body, status_code=status_code)
    if action == "delete":
        nid = str(payload.get("note_id") or "").strip()
        status_code, body = await asyncio.to_thread(delete_steering_note, nid)
        return JSONResponse(body, status_code=status_code)
    return JSONResponse({"ok": False, "error": "invalid_action", "message": "action 必须是 add 或 delete"}, status_code=400)


@mcp.custom_route("/activity/sandbox/toggle", methods=["POST"])
async def activity_sandbox_toggle(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
        return JSONResponse({"ok": False, "error": "invalid_enabled", "message": "enabled 必须是布尔值"}, status_code=400)
    status = await asyncio.to_thread(set_sandbox_enabled, payload["enabled"])
    return JSONResponse({"ok": True, "sandbox": status}, headers={"Cache-Control": "no-store"})


_ARTIFACT_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MAX_ARTIFACT_PREVIEW_BYTES = 10 * 1024 * 1024


def _matches_image_magic(data: bytes, mime: str) -> bool:
    """Verify raw bytes match the expected image format magic header."""
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/gif":
        return data.startswith(b"GIF87a") or data.startswith(b"GIF89a")
    if mime == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _read_artifact_image_safe(raw_path: str) -> tuple[int, bytes, str]:
    """Read a recorded image artifact safely (no symlinks, regular file, 10MB cap, magic-byte verified)."""
    p = (raw_path or "").strip()
    if not p:
        return 400, b"", ""
    try:
        target = _resolve_path(p)
    except (ValueError, PermissionError, OSError):
        return 403, b"", ""
    mime = _ARTIFACT_IMAGE_MIMES.get(target.suffix.lower())
    if not mime:
        return 415, b"", ""
    if is_protected_secret_file(target) or not is_recorded_file_path(str(target)):
        return 403, b"", ""
    try:
        dir_fd = os.open(str(target.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(target.name, flags, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_ARTIFACT_PREVIEW_BYTES:
                    return 413 if st.st_size > _MAX_ARTIFACT_PREVIEW_BYTES else 404, b"", ""
                f = os.fdopen(fd, "rb")
                fd = -1
                with f:
                    data = f.read(_MAX_ARTIFACT_PREVIEW_BYTES + 1)
                if len(data) > _MAX_ARTIFACT_PREVIEW_BYTES:
                    return 413, b"", ""
                if not _matches_image_magic(data, mime):
                    return 415, b"", ""
                return 200, data, mime
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(dir_fd)
    except OSError:
        return 404, b"", ""


@mcp.custom_route("/activity/artifact-preview", methods=["GET"])
async def activity_artifact_preview(request: Request) -> Response:
    is_local = is_local_only_request(request)
    if not is_local and not is_authorized_readonly_viewer(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    raw_path = request.query_params.get("path", "")
    code, data, mime = await asyncio.to_thread(_read_artifact_image_safe, raw_path)
    if code != 200:
        return JSONResponse({"error": "unavailable"}, status_code=code)
    return Response(
        content=data,
        media_type=mime,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "no-store",
        },
    )


_RESTART_LOCK = threading.Lock()
_RESTART_PENDING = False

_DELEGATE_IO_ACTIVE = 0


def _delegate_io_active() -> int:
    with _RESTART_LOCK:
        return _DELEGATE_IO_ACTIVE


def _tracked_delegate_io(fn, **kwargs):
    """Count the actual worker even if an HTTP client gives up or disconnects."""
    global _DELEGATE_IO_ACTIVE
    with _RESTART_LOCK:
        if _RESTART_PENDING:
            return {"ok": False, "reason": "runtime_restarting", "submission_state": "not_sent"}
        _DELEGATE_IO_ACTIVE += 1
    try:
        return fn(**kwargs)
    finally:
        with _RESTART_LOCK:
            _DELEGATE_IO_ACTIVE -= 1



def _perform_hot_restart() -> None:
    """Cleanly terminate tracked child processes and exec-replace the current Python server in-place."""
    global _RESTART_PENDING
    try:
        _cleanup_bg_jobs_on_exit()
    except Exception:
        pass
    try:
        shutdown_diagnostics_pool()
    except Exception:
        pass
    try:
        shutdown_code_mode_pool()
    except Exception:
        pass
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    try:
        os.chdir(_START_CWD)
    except OSError:
        pass
    try:
        os.execv(sys.executable, [sys.executable, _START_SCRIPT, *sys.argv[1:]])
    except Exception as exc:
        with _RESTART_LOCK:
            _RESTART_PENDING = False
            unfreeze_worker_rpc()
        try:
            sys.stderr.write(f"[hot_restart] os.execv 失败：{exc}\n")
            sys.stderr.flush()
        except Exception:
            pass


@mcp.custom_route("/activity/restart", methods=["POST"])
async def activity_restart_server(request: Request) -> JSONResponse:
    global _RESTART_PENDING
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    force = payload.get("force") is True
    running = _get_running_bg_jobs_summary()
    if running and not force:
        return JSONResponse(
            {
                "ok": False,
                "has_running_jobs": True,
                "running_count": len(running),
                "message": f"当前还有 {len(running)} 个后台任务正在运行，热重启会终止这些后台任务。",
            },
            status_code=409,
        )

    if not force and (_delegate_io_active() or worker_rpc_pending_count()):
        return JSONResponse({"ok": False, "error": "delegate_io_active",
            "running_count": max(_delegate_io_active(),worker_rpc_pending_count()), "message": "网页委派仍在执行或收尾，暂不能安全热重启。"}, status_code=409)

    # Syntax preflight across all allowlisted runtime Python modules before execv
    # so a broken file never kills the live server.
    try:
        import py_compile
        from mcp_server.runtime_sync import iter_runtime_python_files

        preflight_paths: list[str] = [_START_SCRIPT]
        seen_preflight = {str(Path(_START_SCRIPT).resolve())} if Path(_START_SCRIPT).exists() else set()
        for p in iter_runtime_python_files(BASE_DIR):
            key = str(p.resolve())
            if key not in seen_preflight:
                seen_preflight.add(key)
                preflight_paths.append(str(p))
        for mod_path in preflight_paths:
            if Path(mod_path).is_file():
                py_compile.compile(mod_path, doraise=True)
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "error": "syntax_error", "message": f"重启前语法检查未通过，已保留当前服务在线：{exc}"},
            status_code=400,
        )

    with _RESTART_LOCK:
        if _DELEGATE_IO_ACTIVE and not force:
            return JSONResponse({"ok": False, "error": "delegate_io_active",
                "running_count": _DELEGATE_IO_ACTIVE,
                "message": "网页委派仍在执行或收尾，暂不能安全热重启。"}, status_code=409)
        if _RESTART_PENDING:
            return JSONResponse(
                {"ok": True, "previous_boot_id": _SERVER_BOOT_ID, "message": "服务已在重启中"}
            )
        if not force and not try_freeze_worker_rpc():
            return JSONResponse({"ok": False, "error": "delegate_io_active", "running_count": worker_rpc_pending_count(),
                "message": "无头工作进程尚有未回执请求，暂不能安全热重启。"}, status_code=409)
        _RESTART_PENDING = True

    record_activity(
        "hot_restart",
        "server.py",
        "本机监控页触发不断隧道热重启",
        category="mutation",
    )
    timer = threading.Timer(0.25, _perform_hot_restart)
    timer.daemon = True
    timer.start()
    return JSONResponse(
        {
            "ok": True,
            "previous_boot_id": _SERVER_BOOT_ID,
            "message": "正在原地热重启 MCP 服务，隧道保持在线",
        }
    )


_RUNTIME_SYNC_LOCK = threading.Lock()


@mcp.custom_route("/activity/sync-runtime", methods=["POST"])
async def activity_sync_runtime(request: Request) -> JSONResponse:
    """Minimal-privilege local-only sync from LOCAL_MCP_SYNC_SOURCE_DIR into BASE_DIR."""
    global _RESTART_PENDING
    if not is_local_only_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    req_files = payload.get("files")
    if req_files is not None and (not isinstance(req_files, list) or not all(isinstance(x, str) for x in req_files)):
        return JSONResponse({"ok": False, "error": "invalid_file", "message": "files 必须是相对路径字符串数组。"}, status_code=400)
    dry_run = payload.get("dry_run") is True
    want_restart = payload.get("restart") is True
    restart_if_unchanged = payload.get("restart_if_unchanged") is True
    force = payload.get("force") is True

    from mcp_server.runtime_sync import resolve_sync_source_dir, sync_runtime_files

    # Fail-closed before leaking busy state when runtime sync is not enabled.
    _, src_err, src_msg = resolve_sync_source_dir(BASE_DIR)
    if src_err == "sync_source_not_configured":
        return JSONResponse({"ok": False, "error": src_err, "message": src_msg}, status_code=403)

    if not _RUNTIME_SYNC_LOCK.acquire(blocking=False):
        return JSONResponse(
            {"ok": False, "error": "sync_in_progress", "message": "已有运行目录同步任务正在执行，请稍后再试。"},
            status_code=409,
        )

    try:
        if not dry_run and not force:
            running = _get_running_bg_jobs_summary()
            if running:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "running_jobs_active",
                        "running_count": len(running),
                        "message": f"当前还有 {len(running)} 个后台任务正在运行，暂不能安全同步运行目录。",
                    },
                    status_code=409,
                )
            if _delegate_io_active() or worker_rpc_pending_count():
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "delegate_io_active",
                        "running_count": max(_delegate_io_active(), worker_rpc_pending_count()),
                        "message": "网页委派仍在执行或收尾，暂不能安全同步运行目录。",
                    },
                    status_code=409,
                )
            active_writes = _get_active_write_ops_count()
            if active_writes:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "write_ops_active",
                        "running_count": active_writes,
                        "message": f"当前有 {active_writes} 个活跃写入操作，暂不能安全同步运行目录。",
                    },
                    status_code=409,
                )
            with _RESTART_LOCK:
                if _RESTART_PENDING:
                    return JSONResponse(
                        {"ok": False, "error": "restart_pending", "message": "服务正在热重启中，请稍后再试。"},
                        status_code=409,
                    )

        result = await asyncio.to_thread(
            sync_runtime_files,
            BASE_DIR,
            requested_files=req_files,
            dry_run=dry_run,
        )
        if not result.get("ok"):
            err_code = str(result.get("error") or "sync_failed")
            status = 403 if err_code == "sync_source_not_configured" else 400
            return JSONResponse(result, status_code=status)

        updated = result.get("updated") or []
        if not dry_run and updated:
            record_activity(
                "sync_runtime",
                ", ".join(updated[:6]) + (" ..." if len(updated) > 6 else ""),
                f"本机白名单同步运行目录：更新 {len(updated)} 个文件",
                category="mutation",
            )

        restarting = False
        if want_restart and not dry_run and (updated or restart_if_unchanged):
            if not force:
                running_after = _get_running_bg_jobs_summary()
                if running_after:
                    result["restarting"] = False
                    result["restart_error"] = "running_jobs_active"
                    return JSONResponse(result, status_code=200)
                if _get_active_write_ops_count():
                    result["restarting"] = False
                    result["restart_error"] = "write_ops_active"
                    return JSONResponse(result, status_code=200)
            try:
                import py_compile
                from mcp_server.runtime_sync import iter_runtime_python_files

                py_files = [Path(_START_SCRIPT), *iter_runtime_python_files(BASE_DIR)]
                seen_py: set[str] = set()
                for mod_path in py_files:
                    key = str(mod_path.resolve())
                    if key in seen_py:
                        continue
                    seen_py.add(key)
                    if mod_path.is_file():
                        py_compile.compile(str(mod_path), doraise=True)
            except Exception as exc:
                result["restarting"] = False
                result["restart_error"] = f"重启前语法检查未通过：{exc}"
                return JSONResponse(result, status_code=200)

            with _RESTART_LOCK:
                if not force and _DELEGATE_IO_ACTIVE:
                    result["restarting"] = False
                    result["restart_error"] = "delegate_io_active"
                    return JSONResponse(result, status_code=200)
                if not _RESTART_PENDING and (force or try_freeze_worker_rpc()):
                    _RESTART_PENDING = True
                    restarting = True
            if restarting:
                record_activity(
                    "hot_restart",
                    "server.py",
                    "本机白名单同步后触发不断隧道热重启",
                    category="mutation",
                )
                timer = threading.Timer(0.25, _perform_hot_restart)
                timer.daemon = True
                timer.start()

        result["restarting"] = restarting
        result["previous_boot_id"] = _SERVER_BOOT_ID
        return JSONResponse(result)
    finally:
        _RUNTIME_SYNC_LOCK.release()


def _run_environment_doctor() -> dict[str, Any]:
    """Run fast, zero-shell deterministic environment health checks for /activity Doctor."""
    report = run_environment_doctor(
        base_dir=BASE_DIR,
        server_version=SERVER_VERSION,
        bind_host=_SERVER_BIND_HOST,
        bind_port=_SERVER_BIND_PORT,
        restart_pending=_RESTART_PENDING,
        get_default_workspace_fn=get_default_workspace,
        get_sandbox_status_fn=get_sandbox_status,
        get_running_bg_jobs_fn=_get_running_bg_jobs_summary,
        get_pending_approvals_fn=_get_pending_approvals_summary,
        get_active_write_ops_fn=_get_active_write_ops_count,
        get_permission_mode_fn=get_permission_mode,
        get_watcher_snapshot_fn=get_watcher_snapshot,
        get_delegate_snapshot_fn=get_aistudio_doctor_snapshot,
    )
    pending_delegate_io = _delegate_io_active()
    report["delegate_io_active"] = pending_delegate_io
    pending_worker_rpc = worker_rpc_pending_count()
    report["delegate_worker_rpc_pending"] = pending_worker_rpc
    if pending_delegate_io or pending_worker_rpc:
        report["can_hot_switch"] = False
        for check in report.get("checks", []):
            if check.get("id") == "runtime_state":
                check["status"] = "warn"
                check["summary"] = "网页委派仍在执行或收尾，不能安全热切换"
    return report


@mcp.custom_route("/activity/doctor", methods=["GET"])
async def activity_doctor(request: Request) -> JSONResponse:
    if not is_local_only_request(request, require_same_origin_get=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    report = await asyncio.to_thread(_run_environment_doctor)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


def _is_forbidden_workspace_dir(candidate: Path) -> str | None:
    """Reject root, server BASE_DIR, system dirs, mount roots, HOME root, and sensitive dotfiles."""
    if candidate == Path(candidate.anchor) or str(candidate) == "/":
        return "安全拦截：禁止将文件系统根目录设为默认工作区。"
    base_resolved = BASE_DIR.resolve()
    if (
        candidate == base_resolved
        or candidate.is_relative_to(base_resolved)
        or base_resolved.is_relative_to(candidate)
    ):
        return f"安全拦截：禁止将 MCP 服务运行目录或其父/子目录设为默认工作区：{candidate}"
    if is_protected_write_path(candidate) or is_protected_secret_file(candidate):
        return f"安全拦截：禁止将系统或密钥敏感目录设为默认工作区：{candidate}"
    forbidden_exact = {HOME_DIR, Path("/Users"), Path("/Volumes")}
    if candidate in forbidden_exact:
        return f"安全拦截：禁止将过宽的顶层目录设为默认工作区：{candidate}"
    parts = candidate.parts
    if len(parts) == 3 and parts[0] == "/" and parts[1] == "Volumes":
        return f"安全拦截：禁止将整个磁盘卷根目录设为默认工作区：{candidate}"
    sensitive_home_dirs = (
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".config",
        ".claude",
        ".gemini-local-mcp",
    )
    for rel_name in sensitive_home_dirs:
        sec_dir = (HOME_DIR / rel_name).resolve()
        if candidate == sec_dir or candidate.is_relative_to(sec_dir):
            return f"安全拦截：禁止将敏感凭据/配置目录设为默认工作区：{candidate}"
    return None


def _switch_workspace_sync(raw_path: str) -> tuple[int, dict[str, Any]]:
    cleaned = raw_path.strip()
    expanded = os.path.expanduser(cleaned)
    if not Path(expanded).is_absolute():
        return 400, {"ok": False, "error": "relative_path", "message": "请提供绝对路径（支持 ~ 开头），不支持相对路径。"}

    try:
        candidate = Path(expanded).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return 400, {"ok": False, "error": "invalid_path", "message": f"无法解析目标路径：{exc}"}

    if not candidate.exists() or not candidate.is_dir():
        return 400, {"ok": False, "error": "not_a_directory", "message": f"目标目录不存在或不是文件夹：{candidate}"}

    forbidden_msg = _is_forbidden_workspace_dir(candidate)
    if forbidden_msg:
        return 403, {"ok": False, "error": "protected_path", "message": forbidden_msg}

    if not os.access(candidate, os.R_OK | os.X_OK):
        return 403, {"ok": False, "error": "permission_denied", "message": f"当前进程无权访问目标目录：{candidate}"}

    is_writable = os.access(candidate, os.W_OK)

    with _RESTART_LOCK:
        if _RESTART_PENDING:
            return 409, {
                "ok": False,
                "conflict": True,
                "reason": "restart_pending",
                "message": "服务正在热重启中，暂不允许切换默认工作区。",
            }
        with _WORKSPACE_SWITCH_LOCK:
            memory_writing = is_memory_write_active()
            if _ACTIVE_WRITE_OPS > 0 or memory_writing:
                total_writes = _ACTIVE_WRITE_OPS + (1 if memory_writing else 0)
                return 409, {
                    "ok": False,
                    "conflict": True,
                    "reason": "active_writes",
                    "active_writes": total_writes,
                    "message": f"当前有 {total_writes} 个文件写入/回滚、记忆保存或仓库操作正在进行，为避免冲突已拒绝切换工作区，请稍后再试。",
                }
            running = _get_running_bg_jobs_summary()
            if running:
                return 409, {
                    "ok": False,
                    "conflict": True,
                    "reason": "running_jobs",
                    "running_jobs": len(running),
                    "message": f"当前有 {len(running)} 个后台任务正在运行，请等待任务结束或停止后再热切默认工作区。",
                }
            old_ws, new_ws = set_default_workspace(candidate)

    changed = old_ws != new_ws
    if changed:
        record_activity(
            "workspace_switch",
            str(new_ws),
            f"免重启热切默认工作区：{old_ws} -> {new_ws}",
            category="mutation",
        )
    ro_note = "（注意：该目录当前仅可读不可写）" if not is_writable else ""
    msg = (f"已免重启热切默认工作区至 {new_ws}" if changed else f"默认工作区已是 {new_ws}") + ro_note
    return 200, {
        "ok": True,
        "workspace": str(new_ws),
        "previous_workspace": str(old_ws),
        "changed": changed,
        "readonly_workspace": not is_writable,
        "message": msg,
    }


@mcp.custom_route("/activity/workspace", methods=["POST"])
async def activity_workspace_switch(request: Request) -> JSONResponse:
    if not is_local_only_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse(
            {"ok": False, "error": "unsupported_media_type", "message": "Content-Type 必须为 application/json。"},
            status_code=415,
        )
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体不是合法 JSON。"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体必须是 JSON 对象。"}, status_code=400)

    raw_path = payload.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return JSONResponse({"ok": False, "error": "missing_path", "message": "请提供目标工作区路径。"}, status_code=400)
    if any(ch in raw_path for ch in ("\x00", "\r", "\n")):
        return JSONResponse({"ok": False, "error": "invalid_path", "message": "目标路径包含非法控制字符。"}, status_code=400)

    status_code, body = await asyncio.to_thread(_switch_workspace_sync, raw_path)
    return JSONResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})


def _is_delegate_authorized(
    request: Request,
    *,
    require_same_origin_post: bool = False,
    require_same_origin_get: bool = False,
) -> bool:
    """Require strict loopback + same-origin + constant-time .mcp_secret header for delegate control plane."""
    if not is_local_only_request(
        request,
        require_same_origin_post=require_same_origin_post,
        require_same_origin_get=require_same_origin_get,
    ):
        return False
    expected = get_or_create_secret(rotate=False)
    supplied = (request.headers.get("x-mcp-secret") or "").strip()
    if not supplied:
        auth = (request.headers.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
    if not supplied or not expected:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _redact_dispatch_result(res: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(res, dict):
        return res
    cleaned = dict(res)
    for key in ("error", "message", "reason"):
        if key in cleaned and isinstance(cleaned[key], str):
            cleaned[key] = redact_secrets(cleaned[key])
    return cleaned


@mcp.custom_route("/activity/delegate/tasks", methods=["GET"])
async def activity_delegate_list_tasks(request: Request) -> JSONResponse:
    if not _is_delegate_authorized(request, require_same_origin_get=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    raw_limit = request.query_params.get("limit", "20")
    try:
        limit = max(1, min(int(raw_limit), 50))
    except ValueError:
        limit = 20
    tasks = bus_list_tasks(limit=limit)
    return JSONResponse(
        {"ok": True, "enabled": ENABLE_DELEGATE, "tasks": tasks},
        headers={"Cache-Control": "no-store"},
    )


_DELEGATE_TASK_META: dict[str, dict[str, str]] = {}
_AISTUDIO_SESSION_META: dict[str, dict[str, str]] = {}


def _sanitize_delegate_run_id(raw: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", str(raw or "").strip())[:32]


def _remember_bounded_meta(store: dict[str, dict[str, str]], key: str, value: dict[str, str], cap: int = 200) -> None:
    if not key:
        return
    store[key] = value
    while len(store) > cap:
        oldest = next(iter(store))
        store.pop(oldest, None)


@mcp.custom_route("/activity/delegate/tasks", methods=["POST"])
async def activity_delegate_create_task(request: Request) -> JSONResponse:
    if not _is_delegate_authorized(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse(
            {"ok": False, "error": "unsupported_media_type", "message": "Content-Type 必须为 application/json。"},
            status_code=415,
        )
    if not ENABLE_DELEGATE:
        return JSONResponse(
            {
                "ok": False,
                "error": "delegate_disabled",
                "message": "委派模式未开启。请在 .env 中设置 MCP_ENABLE_DELEGATE=1（或启动时传 --enable-delegate）后重启服务。",
            },
            status_code=503,
        )
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体不是合法 JSON。"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体必须是 JSON 对象。"}, status_code=400)

    control_token = payload.get("control_request_token", "")
    if not isinstance(control_token, str) or (control_token and not re.fullmatch(r"[0-9a-f]{32}", control_token)):
        return JSONResponse({"ok": False, "error": "invalid_control_request_token"}, status_code=400)
    do_dispatch = _parse_bool_flag(payload.get("dispatch", False))

    def _create() -> dict[str, Any]:
        return bus_create_task(
            mode=str(payload.get("mode") or "verify-and-review"),
            prompt=str(payload.get("prompt") or ""),
            cwd=str(payload.get("cwd") or ""),
            test_cmd=str(payload.get("test_cmd") or ""),
            attachments=payload.get("attachments"),
            account_id=str(payload.get("account_id") or ""),
            mention=str(payload.get("mention") or "Web AI Local MCP"),
            initial_state="dispatching" if do_dispatch else "pending",
            gate_context_factory=_capture_delegate_task_gate,
            control_request_token=control_token,
            run_id=_sanitize_delegate_run_id(payload.get("run_id")),
        )

    try:
        task = await asyncio.to_thread(_create)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": "invalid_task", "message": str(exc)}, status_code=400)

    run_id = _sanitize_delegate_run_id(payload.get("run_id")) or task["task_id"][-4:]
    _remember_bounded_meta(
        _DELEGATE_TASK_META,
        task["task_id"],
        {"mode": task["mode"], "run_id": run_id, "project_hint": task["cwd"]},
    )
    activity_group = bus_get_task_activity_group(task["task_id"])
    mode_tag = format_delegate_mode_tag(task["mode"], run_id)
    record_activity(
        "delegate_task",
        task["task_id"],
        f"{mode_tag}外部 Agent 派发委派任务（附件={len(task['attachments'])}）",
        category="mutation",
        project_hint=task["cwd"],
        group_key=activity_group,
        activity_phase="running",
        task_id=task["task_id"],
        run_id=run_id,
    )

    def _control_envelope(current: dict[str, Any], *, group: bool = False) -> dict[str, Any]:
        # Legacy callers see their unchanged old envelope. New callers receive
        # a private sideband only if the same registry record still matches.
        if control_token:
            bound = bus_get_control_task(current["task_id"], expected_token=control_token)
            if bound is None:
                return {"task": {}}
            return {**bound, "task": {**bound["task"], **({"activity_group_key": activity_group} if group else {})}}
        return {"task": {**current, **({"activity_group_key": activity_group} if group else {})}}

    dispatch_res: dict[str, Any] | None = None
    if do_dispatch:
        kick_prompt = (
            f"请调用 get_pending_task(task_id=\"{task['task_id']}\") 领取委派任务并严格按要求执行，"
            f"完成后调用 report_task_done 回传完整结构化 JSON 报告，包含所有问题和未查项；不得为精简而省略。"
        )
        raw_dispatch = await asyncio.to_thread(
            dispatch_delegate_task,
            task_id=task["task_id"],
            prompt_text=kick_prompt,
            mention=task["mention"],
            attachments=task["attachments"],
            account_id=task["account_id"],
            lock_model=payload.get("lock_model") if "lock_model" in payload else None,
            mode=task["mode"],
            run_id=run_id,
            project_hint=task["cwd"],
            group_key=activity_group,
        )
        dispatch_res = _redact_dispatch_result(raw_dispatch)
        if not (dispatch_res and dispatch_res.get("ok")):
            err_msg = redact_secrets(
                str((dispatch_res or {}).get("error") or (dispatch_res or {}).get("reason") or "CDP 投递失败")
            )
            is_human = bool(
                (dispatch_res or {}).get("needs_human")
                or (dispatch_res or {}).get("reason") in ("auth_required", "login_in_progress")
            )
            updated = (
                bus_abort_undispatched_task(
                    task["task_id"],
                    state="needs_human" if is_human else "cancelled",
                    reason=err_msg,
                )
                or task
            )
            # If Gemini already claimed or finished the task despite CDP timeout/unconfirmed, do NOT report 502!
            if updated["state"] in ("running", "passed", "failed"):
                return JSONResponse(
                    {"ok": True, **_control_envelope(updated, group=True), "dispatch": dispatch_res},
                    status_code=201,
                    headers={"Cache-Control": "no-store"},
                )
            if updated["state"] == "needs_human":
                human_msg = (
                    (updated.get("report") or {}).get("summary")
                    or updated.get("cancel_reason")
                    or err_msg
                )
                return JSONResponse(
                    {"ok": False, "needs_human": True, **_control_envelope(updated), "dispatch": dispatch_res, "message": human_msg},
                    status_code=200,
                    headers={"Cache-Control": "no-store"},
                )
            return JSONResponse(
                {"ok": False, "error": "dispatch_failed", **_control_envelope(updated), "dispatch": dispatch_res, "message": err_msg},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        task = bus_mark_task_dispatched(task["task_id"]) or task

    latest_task = bus_get_task(task["task_id"]) or task
    return JSONResponse(
        {"ok": True, **_control_envelope(latest_task, group=True), "dispatch": dispatch_res},
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@mcp.custom_route("/activity/delegate/tasks/{task_id}", methods=["GET"])
async def activity_delegate_get_task(request: Request) -> JSONResponse:
    if not _is_delegate_authorized(request, require_same_origin_get=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not ENABLE_DELEGATE:
        return JSONResponse(
            {"ok": False, "error": "delegate_disabled", "message": "委派模式未开启。"},
            status_code=503,
        )
    task_id = str(request.path_params.get("task_id") or "").strip()
    raw_wait = request.query_params.get("wait", "0")
    try:
        wait_sec = max(0.0, min(float(raw_wait), 60.0))
    except ValueError:
        wait_sec = 0.0
    control_token = request.headers.get("x-delegate-control-request", "")
    if control_token:
        bound = await asyncio.to_thread(bus_get_control_task, task_id, wait_sec, expected_token=control_token)
        if bound is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        return JSONResponse({"ok": True, **bound}, headers={"Cache-Control": "no-store"})
    if wait_sec > 0.0:
        task = await asyncio.to_thread(bus_wait_for_task, task_id, wait_sec)
    else:
        task = bus_get_task(task_id)
    if task is None:
        return JSONResponse({"ok": False, "error": "not_found", "message": f"未找到任务：{task_id}"}, status_code=404)
    return JSONResponse({"ok": True, "task": task}, headers={"Cache-Control": "no-store"})


def _resolve_delegate_cwd(raw: Any) -> tuple[Path | None, JSONResponse | None]:
    """首轮与追问共用的 cwd 检查：拒控制字符，相对路径按默认工作区解析，必须是已存在的目录。"""
    raw_cwd = str(raw or "").strip()
    if not raw_cwd:
        return get_default_workspace(), None
    if "\x00" in raw_cwd or "\r" in raw_cwd or "\n" in raw_cwd:
        return None, JSONResponse({"ok": False, "error": "invalid_cwd", "message": "cwd 包含非法控制字符。"}, status_code=400)
    try:
        cand = Path(os.path.expanduser(raw_cwd))
        if not cand.is_absolute():
            cand = get_default_workspace() / cand
        cwd_path = cand.resolve()
    except (ValueError, OSError):
        return None, JSONResponse({"ok": False, "error": "invalid_cwd", "message": "cwd 路径无效。"}, status_code=400)
    if not cwd_path.is_dir():
        return None, JSONResponse({"ok": False, "error": "invalid_cwd", "message": f"cwd 目录不存在：{raw_cwd}"}, status_code=400)
    return cwd_path, None


@mcp.custom_route("/activity/delegate/aistudio-web", methods=["POST"])
async def activity_delegate_aistudio_web(request: Request) -> JSONResponse:
    if not _is_delegate_authorized(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse(
            {"ok": False, "error": "unsupported_media_type", "message": "Content-Type 必须为 application/json。"},
            status_code=415,
        )
    if not ENABLE_DELEGATE:
        return JSONResponse(
            {
                "ok": False,
                "error": "delegate_disabled",
                "message": "委派模式未开启，请通过 --enable-delegate 或 MCP_ENABLE_DELEGATE=1 启动服务。",
            },
            status_code=503,
        )
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体必须为合法 JSON。"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体必须为 JSON 对象。"}, status_code=400)

    prompt_text = redact_secrets(str(payload.get("prompt") or "").strip())
    if not prompt_text:
        return JSONResponse({"ok": False, "error": "empty_prompt", "message": "prompt 不能为空。"}, status_code=400)
    if len(prompt_text.encode("utf-8")) > 512 * 1024:
        return JSONResponse(
            {"ok": False, "error": "prompt_too_large", "message": "prompt 超过 512 KiB 上限。"},
            status_code=400,
        )

    cwd_path, cwd_err = _resolve_delegate_cwd(payload.get("cwd"))
    if cwd_err is not None:
        return cwd_err

    raw_attachments = payload.get("attachments") or []
    if not isinstance(raw_attachments, list):
        return JSONResponse({"ok": False, "error": "invalid_attachments", "message": "attachments 必须为路径列表。"}, status_code=400)
    try:
        from task_bus import validate_attachment_paths as _bus_validate_attachments

        validated_attachments = _bus_validate_attachments(raw_attachments, cwd_path)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": "invalid_attachments", "message": redact_secrets(str(exc))}, status_code=400)

    default_model = os.environ.get("AI_STUDIO_MODEL", "").strip() or "Pro"
    model = str(payload.get("model") or default_model).strip()[:48] or default_model
    thinking = str(payload.get("thinking") or "high").strip().lower()
    if thinking not in {"low", "medium", "high", "xhigh"}:
        thinking = "high"
    account_id = str(payload.get("account_id") or "").strip()
    try:
        timeout_seconds = max(30.0, min(float(payload.get("timeout_seconds") or 180.0), 1200.0))
    except (TypeError, ValueError):
        timeout_seconds = 180.0

    mode_raw = str(payload.get("mode") or "").strip()
    run_id = _sanitize_delegate_run_id(payload.get("run_id"))
    mode_tag = format_delegate_mode_tag(mode_raw, run_id)
    activity_group = registered_delegate_group(get_default_workspace(), cwd_path, "未归属 · AI Studio")
    record_activity(
        "delegate_aistudio_web",
        f"{model}/{thinking}",
        f"{mode_tag}开始 AI Studio 网页端复审（附件={len(validated_attachments)}）",
        status="ok",
        category="mutation",
        project_hint=str(cwd_path),
        group_key=activity_group,
    )
    t0 = time.monotonic()
    res = await asyncio.to_thread(
        _tracked_delegate_io, run_aistudio_web_task,
        prompt_text=prompt_text,
        attachments=validated_attachments,
        account_id=account_id,
        model=model,
        thinking=thinking,
        timeout_seconds=timeout_seconds,
        keep_session=bool(payload.get("keep_session")),
        project_hint=str(cwd_path),
        group_key=activity_group,
        mode=mode_raw,
        run_id=run_id,
    )
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    ok = bool(res.get("ok"))
    if ok and res.get("session_id"):
        _remember_bounded_meta(
            _AISTUDIO_SESSION_META,
            str(res.get("session_id") or "").strip(),
            {"mode": mode_raw, "run_id": run_id,
             "project_hint": str(cwd_path), "group_key": activity_group},
        )
    attempts_list = res.get("attempts") or []
    attempts_brief = ", ".join(
        f"{a.get('account_id')}:{'quota_cooldown' if a.get('reason') == 'quota_exhausted_today' else (a.get('reason') or a.get('status'))}"
        for a in attempts_list
        if isinstance(a, dict)
    )
    summary_text = (
        f"{mode_tag}AI Studio 网页端完成（账号={res.get('account_id') or '-'}，耗时={dur_ms // 1000}s）"
        if ok
        else f"{mode_tag}AI Studio 网页端失败（原因={res.get('reason') or 'error'}，尝试={attempts_brief or '-'}{aistudio_failure_activity_suffix(res)}）"
    )
    record_activity(
        "delegate_aistudio_web",
        f"{model}/{thinking}",
        summary_text,
        status="ok" if ok else "error",
        category="mutation",
        project_hint=str(cwd_path),
        group_key=activity_group,
        duration_ms=dur_ms,
    )
    status_code = 200 if ok else (200 if res.get("needs_human") else 502)
    res["activity_group_key"] = activity_group
    return JSONResponse(res, status_code=status_code, headers={"Cache-Control": "no-store"})


async def _read_delegate_json(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    if not _is_delegate_authorized(request, require_same_origin_post=True):
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return None, JSONResponse(
            {"ok": False, "error": "unsupported_media_type", "message": "Content-Type 必须为 application/json。"},
            status_code=415,
        )
    if not ENABLE_DELEGATE:
        return None, JSONResponse({"ok": False, "error": "delegate_disabled", "message": "委派模式未开启。"}, status_code=503)
    try:
        payload = await request.json()
    except Exception:
        return None, JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体必须为合法 JSON。"}, status_code=400)
    if not isinstance(payload, dict):
        return None, JSONResponse({"ok": False, "error": "invalid_json", "message": "请求体必须为 JSON 对象。"}, status_code=400)
    return payload, None


@mcp.custom_route("/activity/delegate/aistudio-web/followup", methods=["POST"])
async def activity_delegate_aistudio_followup(request: Request) -> JSONResponse:
    """在留着的 AI Studio 对话里追问一轮（委派方的多轮查证：要文件内容、搜索结果后接着审）。"""
    payload, err = await _read_delegate_json(request)
    if err is not None:
        return err
    assert payload is not None
    prompt_text = redact_secrets(str(payload.get("prompt") or "").strip())
    if not prompt_text:
        return JSONResponse({"ok": False, "error": "empty_prompt", "message": "prompt 不能为空。"}, status_code=400)
    if len(prompt_text.encode("utf-8")) > 512 * 1024:
        return JSONResponse({"ok": False, "error": "prompt_too_large", "message": "prompt 超过 512 KiB 上限。"}, status_code=400)
    try:
        timeout_seconds = max(15.0, min(float(payload.get("timeout_seconds") or 600.0), 1200.0))
    except (TypeError, ValueError):
        timeout_seconds = 600.0
    raw_attachments = payload.get("attachments") or []
    validated: list[str] = []
    if raw_attachments:
        # 复审方中途要看的图片：和首轮一样只收项目目录或临时目录里的非敏感文件
        cwd_path, cwd_err = _resolve_delegate_cwd(payload.get("cwd"))
        if cwd_err is not None:
            return cwd_err
        if not isinstance(raw_attachments, list):
            return JSONResponse({"ok": False, "error": "invalid_attachments", "message": "attachments 必须为路径列表。"}, status_code=400)
        try:
            from task_bus import validate_attachment_paths as _bus_validate_attachments

            validated = _bus_validate_attachments(raw_attachments, cwd_path)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": "invalid_attachments", "message": redact_secrets(str(exc))}, status_code=400)
    sid = str(payload.get("session_id") or "")
    sess_meta = _AISTUDIO_SESSION_META.get(sid) or {}
    hint_cwd = sess_meta.get("project_hint", "")
    if not hint_cwd and str(payload.get("cwd") or "").strip():
        # Old callers may have no session metadata. Only use a valid directory,
        # without letting optional display grouping change follow-up semantics.
        try:
            hint, hint_err = _resolve_delegate_cwd(payload.get("cwd"))
            if hint_err is None and hint is not None:
                hint_cwd = str(hint)
        except (OSError, RuntimeError, ValueError):
            pass
    activity_group = sess_meta.get("group_key") or activity_group_key(
        "delegate_aistudio_followup", project_hint=hint_cwd,
    )
    fu_mode = str(payload.get("mode") or "").strip() or sess_meta.get("mode", "")
    fu_run_id = _sanitize_delegate_run_id(payload.get("run_id")) or sess_meta.get("run_id", "")
    mode_tag = format_delegate_mode_tag(fu_mode, fu_run_id)
    round_info = redact_secrets(str(payload.get("round_info") or "").strip())[:160]
    start_summary = (
        f"{mode_tag}开始 AI Studio 追问 · {round_info}（附件={len(validated)}）"
        if round_info
        else f"{mode_tag}开始 AI Studio 追问（会话={sid or '-'}，附件={len(validated)}）"
    )
    record_activity(
        "delegate_aistudio_followup",
        sid or "aistudio",
        start_summary,
        status="ok",
        category="mutation",
        project_hint=hint_cwd,
        group_key=activity_group,
    )
    t0 = time.monotonic()
    res = await asyncio.to_thread(
        _tracked_delegate_io, aistudio_followup,
        session_id=sid,
        prompt_text=prompt_text,
        timeout_seconds=timeout_seconds,
        attachments=validated,
    )
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    ok_f = bool(res.get("ok"))
    detail_prefix = f"{round_info}，" if round_info else ""
    record_activity(
        "delegate_aistudio_followup",
        sid or "aistudio",
        f"{mode_tag}AI Studio 追问{'完成' if ok_f else '失败'}（{detail_prefix}耗时={dur_ms // 1000}s，状态={res.get('reason') or ('ok' if ok_f else 'error')}{'' if ok_f else aistudio_failure_activity_suffix(res)}）",
        status="ok" if ok_f else "error",
        category="mutation",
        project_hint=hint_cwd,
        group_key=activity_group,
        duration_ms=dur_ms,
    )
    res["activity_group_key"] = activity_group
    return JSONResponse(res, status_code=200 if ok_f else 502, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/activity/delegate/aistudio-web/close", methods=["POST"])
async def activity_delegate_aistudio_close(request: Request) -> JSONResponse:
    payload, err = await _read_delegate_json(request)
    if err is not None:
        return err
    assert payload is not None
    res = await asyncio.to_thread(_tracked_delegate_io, aistudio_close_session, session_id=str(payload.get("session_id") or ""))
    return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/activity/delegate/tasks/{task_id}/wait-ended", methods=["POST"])
async def activity_delegate_wait_ended(request: Request) -> JSONResponse:
    if not _is_delegate_authorized(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse(
            {"ok": False, "error": "unsupported_media_type", "message": "Content-Type 必须为 application/json。"},
            status_code=415,
        )
    if not ENABLE_DELEGATE:
        return JSONResponse(
            {"ok": False, "error": "delegate_disabled", "message": "委派模式未开启。"},
            status_code=503,
        )
    control_token = (request.headers.get("x-delegate-control-request") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", control_token):
        return JSONResponse(
            {"ok": False, "error": "invalid_control_request_token", "message": "缺少合法控制令牌。"},
            status_code=400,
        )
    task_id = str(request.path_params.get("task_id") or "").strip()
    reason = "timeout"
    elapsed_sec: float | None = None
    followups: int | None = None
    req_run_id = ""
    try:
        payload = await request.json()
        if isinstance(payload, dict):
            if payload.get("reason"):
                reason = sanitize_log_line(payload["reason"], max_len=120, default="timeout")
            raw_elapsed = payload.get("elapsed_sec")
            if isinstance(raw_elapsed, (int, float)) and not isinstance(raw_elapsed, bool) and raw_elapsed >= 0:
                elapsed_sec = round(float(raw_elapsed), 1)
            raw_fu = payload.get("delegate_followups")
            if isinstance(raw_fu, int) and not isinstance(raw_fu, bool) and raw_fu >= 0:
                followups = raw_fu
            if payload.get("run_id"):
                req_run_id = _sanitize_delegate_run_id(payload.get("run_id"))
    except Exception:
        pass

    task, newly_recorded = bus_record_wait_ended(task_id, expected_token=control_token, reason=reason)
    if task is None:
        return JSONResponse({"ok": False, "error": "not_found", "message": f"未找到匹配任务：{task_id}"}, status_code=404)

    if newly_recorded:
        meta = _DELEGATE_TASK_META.get(task["task_id"]) or {}
        run_id = task.get("run_id") or meta.get("run_id") or req_run_id or task["task_id"][-4:]
        mode = meta.get("mode") or task.get("mode") or "review"
        mode_tag = format_delegate_mode_tag(mode, run_id)
        detail_parts = [
            f"reason={task.get('wait_ended_reason') or reason}",
            f"bus_state={task.get('state') or 'unknown'}",
            f"claimed={'yes' if task.get('claimed_at') else 'no'}",
            "cancel_attempted=false",
        ]
        if elapsed_sec is not None:
            detail_parts.append(f"elapsed_sec={elapsed_sec}")
        if followups is not None:
            detail_parts.append(f"followups={followups}")
        record_activity(
            "delegate_task",
            task["task_id"],
            f"{mode_tag}本地等待结束（原因={task.get('wait_ended_reason') or reason}，总线状态={task['state']}，未自动取消网页会话）",
            category="mutation",
            status="error",
            detail=" | ".join(detail_parts),
            project_hint=task["cwd"],
            group_key=bus_get_task_activity_group(task["task_id"]),
            activity_phase="failed",
            task_id=task["task_id"],
            run_id=run_id,
        )
    return JSONResponse(
        {"ok": True, "recorded": newly_recorded, "task": task},
        headers={"Cache-Control": "no-store"},
    )


@mcp.custom_route("/activity/delegate/tasks/{task_id}/cancel", methods=["POST"])
async def activity_delegate_cancel_task(request: Request) -> JSONResponse:
    if not _is_delegate_authorized(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse(
            {"ok": False, "error": "unsupported_media_type", "message": "Content-Type 必须为 application/json。"},
            status_code=415,
        )
    if not ENABLE_DELEGATE:
        return JSONResponse(
            {"ok": False, "error": "delegate_disabled", "message": "委派模式未开启。"},
            status_code=503,
        )
    task_id = str(request.path_params.get("task_id") or "").strip()
    reason = "cancelled by caller"
    try:
        payload = await request.json()
        if isinstance(payload, dict) and payload.get("reason"):
            reason = str(payload["reason"])
    except Exception:
        pass
    task = bus_cancel_task(task_id, reason=reason)
    if task is None:
        return JSONResponse({"ok": False, "error": "not_found", "message": f"未找到任务：{task_id}"}, status_code=404)
    try:
        retire_delegate_task(task["task_id"])
    except Exception:
        pass
    cancel_meta = _DELEGATE_TASK_META.get(task["task_id"]) or {}
    cancel_run_id = task.get("run_id") or cancel_meta.get("run_id") or task["task_id"][-4:]
    record_activity(
        "delegate_task",
        task["task_id"],
        f"取消委派任务（状态={task['state']}，原因={task.get('cancel_reason') or reason}）",
        category="mutation",
        project_hint=task["cwd"],
        group_key=bus_get_task_activity_group(task["task_id"]),
        activity_phase="failed",
        task_id=task["task_id"],
        run_id=cancel_run_id,
    )
    return JSONResponse({"ok": True, "task": task}, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/activity/reveal", methods=["POST"])
async def activity_reveal_file(request: Request) -> JSONResponse:
    if not _is_activity_admin_request(request, require_same_origin_post=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    raw_path = str(payload.get("path") or "").strip()
    if not raw_path:
        return JSONResponse({"error": "missing_path"}, status_code=400)

    verified = await asyncio.to_thread(is_recorded_file_path, raw_path)
    if verified is None or not verified.is_absolute():
        return JSONResponse({"ok": False, "message": "安全拦截：仅允许定位近期操作记录中的绝对路径文件。"}, status_code=403)
    try:
        if verified.is_symlink():
            return JSONResponse({"ok": False, "message": f"安全拦截：拒绝定位符号链接：{verified}"}, status_code=403)
        # Reject unexpected symlink ancestors (allowing macOS system links like /var -> /private/var)
        resolved = verified.resolve(strict=True)
        if not (resolved.is_file() or resolved.is_dir()):
            return JSONResponse({"ok": False, "message": f"不支持的文件类型：{verified}"}, status_code=400)
        parent = verified.parent
        if parent.is_symlink():
            return JSONResponse({"ok": False, "message": f"安全拦截：父目录为符号链接：{parent}"}, status_code=403)
    except FileNotFoundError:
        return JSONResponse({"ok": False, "message": f"文件不存在：{verified}"}, status_code=404)
    except OSError as exc:
        return JSONResponse({"ok": False, "message": f"无法访问文件：{exc}"}, status_code=400)

    if sys.platform == "darwin":
        cmd = ["open", "-R", str(resolved)]
    elif sys.platform == "win32":
        resolved_str = str(resolved)
        if "," in resolved_str:
            try:
                os.startfile(str(resolved.parent if resolved.is_file() else resolved))  # type: ignore[attr-defined]
                return JSONResponse({"ok": True, "path": resolved_str})
            except OSError as exc:
                return JSONResponse({"ok": False, "message": f"打开文件夹异常：{exc}"}, status_code=500)
        cmd = ["explorer", "/select,", resolved_str]
    else:
        target_dir = resolved if resolved.is_dir() else resolved.parent
        cmd = ["xdg-open", str(target_dir)]

    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(sys.platform != "win32"),
        )
        _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=5)
        if proc.returncode not in (0, None) and sys.platform != "win32":
            err_txt = (stderr_b or b"").decode("utf-8", errors="replace").strip()
            return JSONResponse({"ok": False, "message": f"打开文件夹失败：{err_txt or proc.returncode}"}, status_code=500)
    except asyncio.TimeoutError:
        if proc is not None:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                pass
        return JSONResponse({"ok": False, "message": "打开文件夹超时（>5s）"}, status_code=504)
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"打开文件夹异常：{exc}"}, status_code=500)
    return JSONResponse({"ok": True, "path": str(resolved)})


def _list_files_sync(
    path: str = "",
    recursive: bool = False,
    max_depth: int = 3,
    include_hidden: bool = False,
    max_entries: int = 300,
    sid: str = "",
    cname: str = "",
) -> str:
    target = _resolve_path(path)
    record_activity(
        "list_files",
        str(target),
        "递归列出" if recursive else "查看目录",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
    )
    if not target.exists():
        return f"错误：路径不存在：{target}"
    if target.is_file():
        stat = target.stat()
        return f"[FILE] {target} ({_human_size(stat.st_size)})"

    max_depth = max(1, min(max_depth, 10))
    max_entries = max(1, min(max_entries, 1000))
    lines: list[str] = [f"目录：{target}"]
    count = 0
    truncated = False

    if not recursive:
        try:
            entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            return f"错误：无法读取目录 {target}：{exc}"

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
        lines.append(f"\n[已截断：仅显示前 {max_entries} 项，请指定更具体的子目录。]")
    elif count == 0:
        lines.append("(空目录)")
    return "\n".join(lines) + _build_rule_reminder_if_needed(target)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def list_files(
    path: str = "",
    recursive: bool = False,
    max_depth: int = 3,
    include_hidden: bool = False,
    max_entries: int = 300,
    ctx: Context | None = None,
) -> str:
    """List files and folders. Defaults to the configured workspace (LOCAL_MCP_WORKSPACE); supports cross-drive paths."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_list_files_sync, path, recursive, max_depth, include_hidden, max_entries, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _classify_result_status(result_text: str) -> str:
    """根据返回文本前缀判定活动日志状态，避免失败与拦截被误记为正常。"""
    s = (result_text or "").lstrip()
    if s.startswith(("安全拦截", "⛔")):
        return "blocked"
    if s.startswith(("错误", "❌")):
        return "error"
    return "ok"


def _build_qualified_symbols(symbols: list[Any]) -> list[tuple[str, Any]]:
    """Build (qualified_name, OutlineSymbol) pairs using nesting depth."""
    stack: list[tuple[int, str]] = []
    out: list[tuple[str, Any]] = []
    for sym in symbols:
        while stack and stack[-1][0] >= sym.depth:
            stack.pop()
        qname = ".".join([name for _, name in stack] + [sym.name]) if stack else sym.name
        out.append((qname, sym))
        stack.append((sym.depth, sym.name))
    return out


def _resolve_symbol_range(
    target: Path,
    symbol: str,
    *,
    source: str | None = None,
    strict: bool = False,
) -> tuple[int | None, int | None, str]:
    """Resolve `symbol` inside `target` via code_outline.py -> (start_line, end_line, error_or_candidates)."""
    sym_query = str(symbol or "").strip()
    if not sym_query:
        return None, None, ""
    if source is None:
        if not target.exists():
            return None, None, f"错误：文件不存在：{target}"
        if not target.is_file():
            return None, None, f"错误：路径不是文件：{target}"
        if is_protected_secret_file(target):
            return None, None, f"安全拦截：禁止直接读取隔离密钥文件：{target}"
    lang = detect_language(target)
    if not lang:
        return None, None, f"错误：暂不支持对 {target.suffix or target.name} 按 symbol 定位，请改用 start_line/end_line 或 search_files。"
    try:
        if source is None:
            st = target.stat()
            if st.st_size > _MAX_OUTLINE_BYTES:
                return None, None, f"错误：文件过大（{_human_size(st.st_size)}），超过 symbol 解析上限（{_human_size(_MAX_OUTLINE_BYTES)}），请改用 search_files 定位行号。"
            raw_b = target.read_bytes()
            if _is_binary_bytes(raw_b[:4096]):
                return None, None, f"错误：检测到二进制文件，无法解析 symbol：{target}"
            source_text = raw_b.decode("utf-8", errors="replace")
        else:
            if len(source.encode("utf-8")) > _MAX_OUTLINE_BYTES:
                return None, None, f"错误：文件过大，超过 symbol 解析上限（{_human_size(_MAX_OUTLINE_BYTES)}），请改用 start_line/end_line。"
            source_text = source
        _, symbols, outline_truncated = extract_outline(target, source_text, max_symbols=500)
    except Exception as exc:
        return None, None, f"错误：解析文件符号大纲失败：{exc}"

    if not symbols:
        return None, None, f"错误：{target.name} 中未提取到任何符号，请改用 search_files 定位。"

    qpairs = _build_qualified_symbols(symbols)
    q_lower = sym_query.lower()

    exact = [(qn, s) for qn, s in qpairs if qn == sym_query]
    if not exact:
        exact = [(qn, s) for qn, s in qpairs if s.name == sym_query]
    if not strict:
        if not exact:
            exact = [(qn, s) for qn, s in qpairs if qn.lower() == q_lower]
        if not exact:
            exact = [(qn, s) for qn, s in qpairs if s.name.lower() == q_lower]
        if not exact:
            exact = [(qn, s) for qn, s in qpairs if q_lower in qn.lower()]

    if len(exact) == 1:
        _, chosen = exact[0]
        return chosen.start_line, chosen.end_line, ""
    if len(exact) > 1:
        lines = [f"在 {target} 中找到 {len(exact)} 个匹配 `{sym_query}` 的符号，请指定完整限定名（如 Class.method）或行号："]
        for qn, s in exact[:15]:
            lines.append(f"- {s.kind} {qn}{s.signature} (L{s.start_line}-L{s.end_line})")
        if len(exact) > 15:
            lines.append(f"... 其余 {len(exact) - 15} 个匹配已省略")
        return None, None, redact_secrets("\n".join(lines))

    all_qnames = [qn for qn, _ in qpairs]
    fuzzy = difflib.get_close_matches(sym_query, all_qnames, n=5, cutoff=0.5)
    fuzzy_block = ""
    if fuzzy:
        qmap = {qn: s for qn, s in qpairs}
        fuzzy_lines = [f"{qmap[f].kind} {f} (L{qmap[f].start_line}-L{qmap[f].end_line})" for f in fuzzy if f in qmap]
        if fuzzy_lines:
            fuzzy_block = "\n相近符号建议：\n- " + "\n- ".join(fuzzy_lines)
    top_hints = [f"{s.kind} {qn} (L{s.start_line}-L{s.end_line})" for qn, s in qpairs if s.depth == 0][:15]
    hint_block = ("\n顶层符号参考：\n- " + "\n- ".join(top_hints)) if top_hints else ""
    trunc_note = "（注：该文件符号数超过 500 上限，大纲已截断，建议改用 search_files 定位）" if outline_truncated else ""
    return None, None, redact_secrets(f"错误：在 {target} 中未找到符号 `{sym_query}`。{trunc_note}{fuzzy_block}{hint_block}")


def _format_unread_outline_hint(target: Path, last_shown: int) -> str:
    """Return a compact, capped outline of symbols starting after `last_shown`."""
    if not detect_language(target):
        return ""
    try:
        if target.stat().st_size > _MAX_OUTLINE_BYTES:
            return ""
        source = target.read_text(encoding="utf-8", errors="replace")
        _, symbols, _ = extract_outline(target, source, max_symbols=500)
    except Exception:
        return ""
    unread = [s for s in symbols if s.start_line > last_shown]
    if not unread:
        return ""
    display = unread
    top_only = False
    if len(unread) > 40:
        top = [s for s in unread if s.depth == 0]
        if top:
            display = top
            top_only = True
    lines = ["[未读部分符号大纲" + ("（仅列顶层）" if top_only else "") + "]"]
    used = len(lines[0].encode("utf-8"))
    shown = 0
    for s in display[:40]:
        indent = "  " * min(s.depth, 3)
        entry = f"{indent}{s.kind} {s.name} (L{s.start_line}-L{s.end_line})"
        elen = len(entry.encode("utf-8")) + 1
        if used + elen > 2500:
            break
        lines.append(entry)
        used += elen
        shown += 1
    rem = len(unread) - shown
    if rem > 0:
        lines.append(f"... 其余 {rem} 个未读符号，可用 read_file(path=..., mode='outline') 或 read_file(symbol=...) 查看")
    return "\n" + "\n".join(lines)


def _read_file_sync(
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    max_bytes: int = MAX_READ_BYTES,
    sid: str = "",
    cname: str = "",
    symbol: str = "",
    force: bool = False,
) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    sym_clean = str(symbol or "").strip()
    if sym_clean:
        line_hint = f"符号 {sym_clean}"
    elif start_line < 0:
        line_hint = f"末尾 {abs(start_line)} 行"
    elif end_line:
        line_hint = f"第 {start_line}–{end_line} 行"
    elif start_line > 1:
        line_hint = f"从第 {start_line} 行起"
    else:
        line_hint = "全文"
    status = "error"
    detail = ""
    try:
        if sym_clean:
            s_lo, s_hi, sym_err = _resolve_symbol_range(target, sym_clean)
            if sym_err:
                res = sym_err
                status = _classify_result_status(res)
                if status != "ok":
                    detail = res[:500]
                return res
            start_line, end_line = s_lo or 1, s_hi
        if not sym_clean and not force and start_line >= 1:
            dup_msg = check_duplicate_read(sid, target, start_line, end_line, force=force)
            if dup_msg is not None:
                status = "ok"
                gate_sid = _scope_sid_for_path(sid, target)
                record_file_read(gate_sid, target, start_line, end_line or 0)
                line_hint = f"{line_hint} (去重跳过)"
                return dup_msg
        read_meta: dict[str, Any] = {}
        res = _read_file_body(target, start_line, end_line, max_bytes, meta_out=read_meta)
        status = _classify_result_status(res)
        if status != "ok":
            detail = res[:500]
        else:
            gate_sid = _scope_sid_for_path(sid, target)
            record_file_read(gate_sid, target, start_line if start_line > 0 else 1, end_line or 0)
            if read_meta.get("last_shown"):
                record_read_cache(
                    sid,
                    target,
                    int(read_meta.get("start_line") or 1),
                    int(read_meta["last_shown"]),
                    reached_eof=bool(read_meta.get("reached_eof")),
                    sha16=str(read_meta.get("sha16") or ""),
                    mtime_ns=read_meta.get("mtime_ns"),
                    size=read_meta.get("size"),
                )
            if sym_clean:
                res += build_sibling_radar_hint(target, [sym_clean])
        return res
    finally:
        record_activity(
            "read_file",
            str(target),
            line_hint,
            category="read",
            detail=detail,
            status=status,
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )


# SHA-256 乐观锁辅助函数已迁至 mcp_server/file_utils.py


def _read_file_body(
    target: Path,
    start_line: int = 1,
    end_line: int | None = None,
    max_bytes: int = MAX_READ_BYTES,
    meta_out: dict[str, Any] | None = None,
) -> str:
    if not target.exists():
        return f"错误：文件不存在：{target}"
    if not target.is_file():
        return f"错误：路径不是文件：{target}"
    if is_protected_secret_file(target):
        return f"安全拦截：禁止直接读取隔离密钥文件：{target}"

    max_bytes = max(1024, min(max_bytes, 262144))

    try:
        with target.open("rb") as f:
            sample = f.read(4096)
            if _is_binary_bytes(sample):
                size = target.stat().st_size
                return f"错误：检测到二进制文件，无法作为文本读取：{target} ({_human_size(size)})"
    except OSError as exc:
        return f"错误：读取文件失败 {target}：{exc}"

    sha16 = _compute_file_sha256_prefix(target)
    sha_meta = f"sha256:{sha16}" if sha16 else ""
    sha_suffix = f"，{sha_meta}" if sha_meta else ""

    max_line_chars = max(4096, max_bytes)

    def _read_bounded_line(fh) -> tuple[str, bool, bool]:
        """Return (line_text_without_eol, reached_eof, line_was_truncated)."""
        chunk = fh.readline(max_line_chars)
        if not chunk:
            return "", True, False
        if chunk.endswith("\n") or chunk.endswith("\r"):
            return chunk.rstrip("\r\n"), False, False
        # Drain remainder of an overly long single line in bounded chunks without storing it
        line_cut = False
        while True:
            extra = fh.readline(65536)
            if not extra:
                break
            line_cut = True
            if extra.endswith("\n") or extra.endswith("\r"):
                break
        return chunk.rstrip("\r\n"), False, line_cut

    # 负数 start_line：倒序读取末尾 N 行（使用有界 deque 避免大文件内存尖峰）
    if start_line < 0:
        tail_count = min(abs(start_line), 20000)
        tail_buf: deque[tuple[int, str]] = deque(maxlen=tail_count)
        line_count = 0
        try:
            with target.open("r", encoding="utf-8", errors="replace") as f:
                while True:
                    line_text, eof, line_cut = _read_bounded_line(f)
                    if eof:
                        break
                    line_count += 1
                    if line_cut:
                        line_text = line_text + " ... [单行过长已截断]"
                    tail_buf.append((line_count, line_text))
        except OSError as exc:
            return f"错误：读取文件失败 {target}：{exc}"

        if line_count == 0:
            return f"文件：{target} (空文件，0 行{sha_suffix})"

        # 从末尾向前装填，确保在 max_bytes 内优先保留最靠后的行
        kept_rev: list[tuple[int, str]] = []
        used_bytes = 0
        truncated_tail = False
        for ln_no, ln_text in reversed(tail_buf):
            formatted = f"{ln_no:5d} | {ln_text}"
            encoded = formatted.encode("utf-8")
            encoded_len = len(encoded) + 1
            if used_bytes + encoded_len > max_bytes:
                if kept_rev:
                    truncated_tail = True
                    break
                budget = max(256, max_bytes - 48)
                trimmed = encoded[:budget].decode("utf-8", errors="ignore") + " ... [单行过长已截断]"
                kept_rev.append((ln_no, trimmed))
                used_bytes += len(trimmed.encode("utf-8")) + 1
                truncated_tail = True
                break
            kept_rev.append((ln_no, formatted))
            used_bytes += encoded_len

        kept = list(reversed(kept_rev))
        first_shown = kept[0][0]
        last_shown = kept[-1][0]
        header = f"文件：{target} (末尾倒序：显示第 {first_shown}-{last_shown} 行，共 {line_count} 行{sha_suffix})"
        result_lines = [header] + [item[1] for item in kept]
        if truncated_tail:
            if first_shown > 1:
                prev_start: int | None = max(1, first_shown - 80)
                prev_end: int | None = first_shown - 1
                result_lines.append(
                    f"\n[已按字节上限截断：仅保留末尾第 {first_shown}-{last_shown} 行；"
                    f"如需向前查看请传 start_line={prev_start}, end_line={prev_end}]"
                )
            else:
                prev_start = None
                prev_end = None
                result_lines.append(
                    f"\n[已按字节上限截断：已到达第 1 行（单行超长被截断），当前显示第 {first_shown}-{last_shown} 行]"
                )
            cont_payload = {
                "truncated": True,
                "direction": "tail",
                "first_output_line": first_shown,
                "last_output_line": last_shown,
                "remaining_start_line": prev_start,
                "remaining_end_line": prev_end,
                "total_lines": line_count,
            }
            result_lines.append(
                f"[CONTINUATION] {json.dumps(cont_payload, ensure_ascii=False, separators=(',', ':'))}"
            )
        return redact_secrets("\n".join(result_lines)) + _build_rule_reminder_if_needed(target)

    start_line = max(1, start_line)
    out_lines: list[str] = []
    used_bytes = 0
    last_shown = start_line - 1
    truncated = False
    has_more = False
    any_line_truncated = False
    line_count = 0
    captured_mtime_ns: int | None = None
    captured_size: int | None = None

    try:
        with target.open("r", encoding="utf-8", errors="replace") as f:
            st_before = os.fstat(f.fileno())
            line_no = 0
            while True:
                line_text, eof, line_cut = _read_bounded_line(f)
                if eof:
                    break
                line_no += 1
                line_count = line_no
                if line_no < start_line:
                    continue
                if end_line is not None and line_no > max(start_line, end_line):
                    has_more = True
                    break
                if line_cut:
                    any_line_truncated = True
                    line_text = line_text + " ... [单行过长已截断]"
                formatted = f"{line_no:5d} | {line_text}"
                encoded = formatted.encode("utf-8")
                encoded_len = len(encoded) + 1
                if used_bytes + encoded_len > max_bytes:
                    if last_shown >= start_line:
                        truncated = True
                        has_more = True
                        break
                    # First requested line alone exceeds max_bytes: trim safely at UTF-8 boundary
                    budget = max(256, max_bytes - 48)
                    trimmed = encoded[:budget].decode("utf-8", errors="ignore") + " ... [单行过长已截断]"
                    out_lines.append(trimmed)
                    used_bytes += len(trimmed.encode("utf-8")) + 1
                    last_shown = line_no
                    truncated = True
                    has_more = True
                    any_line_truncated = True
                    break
                out_lines.append(formatted)
                used_bytes += encoded_len
                last_shown = line_no
            st_after = os.fstat(f.fileno())
            if st_before.st_mtime_ns == st_after.st_mtime_ns and st_before.st_size == st_after.st_size:
                captured_mtime_ns = st_after.st_mtime_ns
                captured_size = st_after.st_size
    except OSError as exc:
        return f"错误：读取文件失败 {target}：{exc}"

    if line_count == 0:
        return f"文件：{target} (空文件，0 行{sha_suffix})"

    if not out_lines and start_line > line_count:
        sha_paren = f"（{sha_meta}）" if sha_meta else ""
        return f"文件：{target} 共 {line_count} 行{sha_paren}，请求的起始行 {start_line} 超出范围。"

    total_lines_known: int | None = None
    total_bytes_known: int | None = None
    if truncated:
        try:
            total_bytes_known = target.stat().st_size
            if total_bytes_known <= 8 * 1024 * 1024:
                with target.open("rb") as fb_cnt:
                    cnt = 0
                    last_b = b""
                    while True:
                        blk = fb_cnt.read(65536)
                        if not blk:
                            break
                        cnt += blk.count(b"\n")
                        last_b = blk[-1:]
                    if last_b and last_b != b"\n":
                        cnt += 1
                    total_lines_known = cnt
        except OSError:
            pass

    if has_more:
        meta_parts = [f"显示第 {start_line}-{last_shown} 行"]
        if total_lines_known is not None:
            meta_parts.append(f"共 {total_lines_known} 行")
        if total_bytes_known is not None:
            meta_parts.append(_human_size(total_bytes_known))
        else:
            meta_parts.append("文件仍有后续内容")
        if sha_meta:
            meta_parts.append(sha_meta)
        header = f"文件：{target} ({'，'.join(meta_parts)})"
    else:
        header = f"文件：{target} (共 {line_count} 行{sha_suffix})"
    result_lines = [header] + out_lines
    if truncated:
        total_desc = f" / 共 {total_lines_known} 行" if total_lines_known is not None else ""
        next_start: int | None = (
            None
            if (total_lines_known is not None and last_shown >= total_lines_known)
            else (last_shown + 1)
        )
        if next_start is not None:
            result_lines.append(
                f"\n[已截断：显示第 {start_line}-{last_shown} 行{total_desc}。"
                f"继续读取请传 start_line={next_start}]"
            )
        else:
            result_lines.append(
                f"\n[已截断：显示第 {start_line}-{last_shown} 行{total_desc}（已在末行内截断）]"
            )
        outline_hint = _format_unread_outline_hint(target, last_shown)
        if outline_hint:
            result_lines.append(outline_hint)
        cont_payload = {
            "truncated": True,
            "last_output_line": last_shown,
            "remaining_start_line": next_start,
            "total_lines": total_lines_known,
        }
        result_lines.append(
            f"[CONTINUATION] {json.dumps(cont_payload, ensure_ascii=False, separators=(',', ':'))}"
        )
    if (
        meta_out is not None
        and last_shown >= start_line
        and not any_line_truncated
        and captured_mtime_ns is not None
        and captured_size is not None
    ):
        meta_out["start_line"] = start_line
        meta_out["last_shown"] = last_shown
        meta_out["reached_eof"] = not has_more
        meta_out["sha16"] = sha16
        meta_out["mtime_ns"] = captured_mtime_ns
        meta_out["size"] = captured_size
    return redact_secrets("\n".join(result_lines)) + _build_rule_reminder_if_needed(target)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def read_file(
    path: str = "",
    files: list[str | dict[str, Any]] | None = None,
    mode: str = "content",
    start_line: int = 1,
    end_line: int | None = None,
    symbol: str = "",
    max_bytes: int | None = None,
    force: bool = False,
    ctx: Context | None = None,
) -> str:
    """Read 1 or up to 10 text files (water-filling budget: 64 KB single / 96 KB batch default). Unchanged re-reads (>=2 KB) auto-dedup unless `force=True`.
    - Single: `path` + optional `start_line` (negative=tail), `end_line`, `symbol` (e.g. `Class.method`), `mode='content'|'outline'|'info'`.
    - Batch: `files=[path_or_dict, ...]` (`{path, start_line?, end_line?, symbol?, mode?, force?}`).
    """
    sid, cname = _extract_session_info(ctx)
    m = str(mode or "content").strip().lower()
    if m not in {"content", "outline", "info"}:
        return f"错误：不支持的 mode='{mode}'，仅支持 'content'、'outline' 或 'info'。" + _collect_bg_job_notifications(sid, include_heartbeat=False)
    if files is not None:
        batch_budget = _DEFAULT_BATCH_READ_BYTES if max_bytes is None else max_bytes
        res = await asyncio.to_thread(_batch_read_files_sync, files, batch_budget, sid, cname, m, force)
        if _is_tool_error_result(res):
            return res + _collect_bg_job_notifications(sid, include_heartbeat=False)
        first_p = ""
        for item in files:
            if isinstance(item, str) and item.strip():
                first_p = item.strip()
                break
            if isinstance(item, dict) and str(item.get("path") or "").strip():
                first_p = str(item.get("path") or "").strip()
                break
        gate_sid = _scope_sid_for_path(sid, first_p) if first_p else ""
        return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, output_bytes=len(res.encode("utf-8", errors="ignore")))
    if not str(path or "").strip():
        return f"错误：请提供 `path`（单文件）或 `files`（批量最多 {_MAX_BATCH_READ_FILES} 个文件）。" + _collect_bg_job_notifications(sid, include_heartbeat=False)
    single_budget = MAX_READ_BYTES if max_bytes is None else max_bytes
    if m == "outline":
        res = await asyncio.to_thread(_get_file_outline_sync, path, 120, sid, cname)
    elif m == "info":
        res = await asyncio.to_thread(_get_file_info_sync, path, sid, cname)
    else:
        res = await asyncio.to_thread(_read_file_sync, path, start_line, end_line, single_budget, sid, cname, symbol, force)
    if _is_tool_error_result(res):
        return res + _collect_bg_job_notifications(sid, include_heartbeat=False)
    gate_sid = _scope_sid_for_path(sid, path)
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, output_bytes=len(res.encode("utf-8", errors="ignore")))


_MAX_INFO_SCAN_BYTES = 16 * 1024 * 1024
_MAX_OUTLINE_BYTES = 2 * 1024 * 1024


def _detect_encoding_label(sample: bytes, is_binary: bool) -> str:
    if sample.startswith(b"\xef\xbb\xbf"):
        return "UTF-8-SIG (BOM)"
    if sample.startswith(b"\xff\xfe"):
        return "UTF-16-LE"
    if sample.startswith(b"\xfe\xff"):
        return "UTF-16-BE"
    if is_binary:
        return "Binary"
    try:
        sample.decode("ascii")
        return "ASCII / UTF-8"
    except UnicodeDecodeError:
        pass
    try:
        sample.decode("utf-8")
        return "UTF-8"
    except UnicodeDecodeError:
        return "非 UTF-8 文本"


def _get_file_info_sync(path: str, sid: str = "", cname: str = "") -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    status = "error"
    detail = ""
    try:
        if not target.exists() and not target.is_symlink():
            res = f"错误：路径不存在：{target}"
            detail = res
            return res
        if is_protected_secret_file(target):
            res = f"安全拦截：禁止读取隔离密钥文件信息：{target}"
            status = "blocked"
            detail = res
            return res
        is_link = target.is_symlink()
        st = target.stat()
        mtime_str = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
        if target.is_dir():
            status = "ok"
            return (
                f"路径：{target}\n"
                f"类型：目录{'（符号链接）' if is_link else ''}\n"
                f"修改时间：{mtime_str}"
            )
        size = st.st_size
        with target.open("rb") as fb:
            sample = fb.read(8192)
        is_binary = _is_binary_bytes(sample)
        encoding_label = _detect_encoding_label(sample, is_binary)
        line_count_str = "不适用（二进制文件）"
        newline_style = "不适用（二进制文件）"
        if not is_binary:
            if size == 0:
                line_count_str = "0"
                newline_style = "无（空文件）"
            elif size > _MAX_INFO_SCAN_BYTES:
                line_count_str = f"未统计（文件超过 {_human_size(_MAX_INFO_SCAN_BYTES)} 上限）"
                crlf = sample.count(b"\r\n")
                lf = sample.count(b"\n") - crlf
                cr = sample.count(b"\r") - crlf
                styles = [lbl for lbl, cnt in (("CRLF", crlf), ("LF", lf), ("CR", cr)) if cnt > 0]
                newline_style = ("/".join(styles) + "（按前 8KB 采样）") if styles else "无换行（采样）"
            else:
                crlf_cnt = 0
                lf_cnt = 0
                cr_cnt = 0
                prev_cr = False
                last_byte = b""
                with target.open("rb") as fb:
                    while True:
                        chunk = fb.read(65536)
                        if not chunk:
                            break
                        last_byte = chunk[-1:]
                        if prev_cr:
                            if chunk.startswith(b"\n"):
                                crlf_cnt += 1
                                chunk = chunk[1:]
                            else:
                                cr_cnt += 1
                            prev_cr = False
                        if chunk.endswith(b"\r"):
                            prev_cr = True
                            chunk = chunk[:-1]
                        c_crlf = chunk.count(b"\r\n")
                        crlf_cnt += c_crlf
                        lf_cnt += chunk.count(b"\n") - c_crlf
                        cr_cnt += chunk.count(b"\r") - c_crlf
                if prev_cr:
                    cr_cnt += 1
                total_breaks = crlf_cnt + lf_cnt + cr_cnt
                total_lines = total_breaks + (0 if last_byte in (b"\n", b"\r") else 1)
                line_count_str = str(total_lines)
                styles = [lbl for lbl, cnt in (("CRLF", crlf_cnt), ("LF", lf_cnt), ("CR", cr_cnt)) if cnt > 0]
                if not styles:
                    newline_style = "无换行（单行）"
                elif len(styles) == 1:
                    newline_style = styles[0]
                else:
                    newline_style = f"混合 ({', '.join(styles)})"
        status = "ok"
        sha16 = _compute_file_sha256_prefix(target)
        sha_line = f"\nSHA-256：sha256:{sha16}" if sha16 else ""
        return (
            f"文件：{target}\n"
            f"类型：{'二进制文件' if is_binary else '文本文件'}{'（符号链接）' if is_link else ''}\n"
            f"体积：{_human_size(size)} ({size} bytes)\n"
            f"修改时间：{mtime_str}\n"
            f"总行数：{line_count_str}\n"
            f"换行符风格：{newline_style}\n"
            f"编码判定：{encoding_label}\n"
            f"二进制判定：{'是' if is_binary else '否'}{sha_line}"
        )
    except OSError as exc:
        res = f"错误：读取文件信息失败 {target}：{exc}"
        detail = res
        return res
    finally:
        record_activity(
            "get_file_info",
            str(target),
            "读取文件元信息",
            category="read",
            detail=detail,
            status=status,
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )


def _get_file_info_body(target: Path) -> str:
    if not target.exists() and not target.is_symlink():
        return f"错误：路径不存在：{target}"
    if is_protected_secret_file(target):
        return f"安全拦截：禁止读取隔离密钥文件信息：{target}"
    is_link = target.is_symlink()
    st = target.stat()
    mtime_str = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
    if target.is_dir():
        return (
            f"路径：{target}\n"
            f"类型：目录{'（符号链接）' if is_link else ''}\n"
            f"修改时间：{mtime_str}"
        )
    size = st.st_size
    with target.open("rb") as fb:
        sample = fb.read(8192)
    is_binary = _is_binary_bytes(sample)
    encoding_label = _detect_encoding_label(sample, is_binary)
    line_count_str = "不适用（二进制文件）"
    newline_style = "不适用（二进制文件）"
    if not is_binary:
        if size == 0:
            line_count_str = "0"
            newline_style = "无（空文件）"
        elif size > _MAX_INFO_SCAN_BYTES:
            line_count_str = f"未统计（文件超过 {_human_size(_MAX_INFO_SCAN_BYTES)} 上限）"
            crlf = sample.count(b"\r\n")
            lf = sample.count(b"\n") - crlf
            cr = sample.count(b"\r") - crlf
            styles = [lbl for lbl, cnt in (("CRLF", crlf), ("LF", lf), ("CR", cr)) if cnt > 0]
            newline_style = ("/".join(styles) + "（按前 8KB 采样）") if styles else "无换行（采样）"
        else:
            crlf_cnt = 0
            lf_cnt = 0
            cr_cnt = 0
            prev_cr = False
            last_byte = b""
            with target.open("rb") as fb:
                while True:
                    chunk = fb.read(65536)
                    if not chunk:
                        break
                    last_byte = chunk[-1:]
                    if prev_cr:
                        if chunk.startswith(b"\n"):
                            crlf_cnt += 1
                            chunk = chunk[1:]
                        else:
                            cr_cnt += 1
                        prev_cr = False
                    if chunk.endswith(b"\r"):
                        prev_cr = True
                        chunk = chunk[:-1]
                    c_crlf = chunk.count(b"\r\n")
                    crlf_cnt += c_crlf
                    lf_cnt += chunk.count(b"\n") - c_crlf
                    cr_cnt += chunk.count(b"\r") - c_crlf
            if prev_cr:
                cr_cnt += 1
            total_breaks = crlf_cnt + lf_cnt + cr_cnt
            total_lines = total_breaks + (0 if last_byte in (b"\n", b"\r") else 1)
            line_count_str = str(total_lines)
            styles = [lbl for lbl, cnt in (("CRLF", crlf_cnt), ("LF", lf_cnt), ("CR", cr_cnt)) if cnt > 0]
            if not styles:
                newline_style = "无换行（单行）"
            elif len(styles) == 1:
                newline_style = styles[0]
            else:
                newline_style = f"混合 ({', '.join(styles)})"
    sha16 = _compute_file_sha256_prefix(target)
    sha_line = f"\nSHA-256：sha256:{sha16}" if sha16 else ""
    return (
        f"文件：{target}\n"
        f"类型：{'二进制文件' if is_binary else '文本文件'}{'（符号链接）' if is_link else ''}\n"
        f"体积：{_human_size(size)} ({size} bytes)\n"
        f"修改时间：{mtime_str}\n"
        f"总行数：{line_count_str}\n"
        f"换行符风格：{newline_style}\n"
        f"编码判定：{encoding_label}\n"
        f"二进制判定：{'是' if is_binary else '否'}{sha_line}"
    )


def _get_file_outline_body(target: Path, max_symbols: int = 120) -> str:
    if not target.exists():
        return f"错误：文件不存在：{target}"
    if not target.is_file():
        return f"错误：路径不是文件：{target}"
    if is_protected_secret_file(target):
        return f"安全拦截：禁止读取隔离密钥文件大纲：{target}"
    lang = detect_language(target)
    if not lang:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS.keys()))
        return f"错误：暂不支持该文件扩展名（{target.suffix or '无后缀'}）的大纲提取。当前支持：{supported}"
    fsize = target.stat().st_size
    if fsize > _MAX_OUTLINE_BYTES:
        return f"错误：文件过大（{_human_size(fsize)} > {_human_size(_MAX_OUTLINE_BYTES)}），请先用 search_files 定位后再分段 read_file。"
    raw_b = target.read_bytes()
    if _is_binary_bytes(raw_b[:4096]):
        return f"错误：检测到二进制文件，无法提取代码大纲：{target}"
    source = raw_b.decode("utf-8", errors="replace")
    try:
        lang, symbols, total = extract_outline(target, source, max_symbols=max_symbols)
    except SyntaxError as exc:
        return f"错误：Python 语法解析失败（第 {exc.lineno or '?'} 行）：{exc.msg}"
    total_lines = len(source.splitlines())
    header = f"文件大纲：{target}（语言：{lang}，共 {total_lines} 行，识别 {total} 个符号）"
    if not symbols:
        return header + "\n（未提取到顶层类/函数/标题符号）"
    out_lines = [header] + format_outline_lines(symbols)
    if total > len(symbols):
        out_lines.append(f"\n[已截断：显示前 {len(symbols)} / {total} 个符号]")
    return redact_secrets("\n".join(out_lines))


async def get_file_info(path: str, ctx: Context | None = None) -> str:
    """Internal compatibility helper (merged into read_file(mode='info') in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_get_file_info_sync, path, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _get_file_outline_sync(path: str, max_symbols: int = 120, sid: str = "", cname: str = "") -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    status = "error"
    detail = ""
    try:
        if not target.exists():
            res = f"错误：文件不存在：{target}"
            detail = res
            return res
        if not target.is_file():
            res = f"错误：路径不是文件：{target}"
            detail = res
            return res
        if is_protected_secret_file(target):
            res = f"安全拦截：禁止读取隔离密钥文件大纲：{target}"
            status = "blocked"
            detail = res
            return res
        lang = detect_language(target)
        if not lang:
            supported = ", ".join(sorted(SUPPORTED_EXTENSIONS.keys()))
            res = f"错误：暂不支持该文件扩展名（{target.suffix or '无后缀'}）的大纲提取。当前支持：{supported}"
            detail = res
            return res
        fsize = target.stat().st_size
        if fsize > _MAX_OUTLINE_BYTES:
            res = f"错误：文件过大（{_human_size(fsize)} > {_human_size(_MAX_OUTLINE_BYTES)}），请先用 search_files 定位后再分段 read_file。"
            detail = res
            return res
        raw_b = target.read_bytes()
        if _is_binary_bytes(raw_b[:4096]):
            res = f"错误：检测到二进制文件，无法提取代码大纲：{target}"
            detail = res
            return res
        source = raw_b.decode("utf-8", errors="replace")
        try:
            lang, symbols, total = extract_outline(target, source, max_symbols=max_symbols)
        except SyntaxError as exc:
            res = f"错误：Python 语法解析失败（第 {exc.lineno or '?'} 行）：{exc.msg}"
            detail = res
            return res
        status = "ok"
        total_lines = len(source.splitlines())
        header = f"文件大纲：{target}（语言：{lang}，共 {total_lines} 行，识别 {total} 个符号）"
        if not symbols:
            return header + "\n（未提取到顶层类/函数/标题符号）"
        out_lines = [header] + format_outline_lines(symbols)
        if total > len(symbols):
            out_lines.append(f"\n[已截断：显示前 {len(symbols)} / {total} 个符号，可调大 max_symbols 查看更多]")
        return redact_secrets("\n".join(out_lines))
    except OSError as exc:
        res = f"错误：读取文件失败 {target}：{exc}"
        detail = res
        return res
    finally:
        record_activity(
            "get_file_outline",
            str(target),
            f"提取大纲 (max={max_symbols})",
            category="read",
            detail=detail,
            status=status,
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )


async def get_file_outline(
    path: str,
    max_symbols: int = 120,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into read_file(mode='outline') in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_get_file_outline_sync, path, max_symbols, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


_IMAGE_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_IMAGE_SUFFIX_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_DEFAULT_VISION_QUESTION = (
    "请客观描述这张图片中的主要内容、界面布局、文字内容、元素对齐，"
    "以及是否存在重叠、遮挡、截断或对比度问题。"
)
_VISION_PLACEHOLDER_RE = re.compile(r"\{image\}|\{prompt\}")
_VISION_SEMAPHORE = threading.Semaphore(1)
_VISION_BLOCKED_SHELLS = {"sh", "bash", "zsh", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"}


def _get_vision_timeout_seconds() -> int:
    try:
        return max(15, min(int(os.environ.get("LOCAL_MCP_VISION_TIMEOUT", "120")), 300))
    except ValueError:
        return 120


def _split_vision_template(template: str) -> list[str]:
    """Split LOCAL_MCP_VISION_CMD safely on both POSIX and Windows (preserving Windows backslashes)."""
    if os.name == "nt":
        raw_tokens = shlex.split(template, posix=False)
        cleaned: list[str] = []
        for tok in raw_tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
                tok = tok[1:-1]
            cleaned.append(tok)
        return cleaned
    return shlex.split(template)


def _run_local_vision_bridge(image_path: Path, question: str = "") -> tuple[bool, str]:
    """Invoke the optional LOCAL_MCP_VISION_CMD (shell=False) to visually inspect an image."""
    template = os.environ.get("LOCAL_MCP_VISION_CMD", "").strip()
    if not template:
        return False, ""
    try:
        tokens = _split_vision_template(template)
    except ValueError as exc:
        return False, redact_secrets(f"LOCAL_MCP_VISION_CMD 语法无效：{exc}")[:2000]
    if not tokens:
        return False, "LOCAL_MCP_VISION_CMD 为空。"
    if "{image}" in tokens[0] or "{prompt}" in tokens[0]:
        return False, "LOCAL_MCP_VISION_CMD 的可执行程序名不允许包含占位符。"
    exe_name = Path(tokens[0]).name.lower()
    if exe_name in _VISION_BLOCKED_SHELLS and any(
        t.lower() in {"-c", "/c", "-command"} for t in tokens[1:]
    ):
        return False, "出于安全原因，LOCAL_MCP_VISION_CMD 不允许通过 shell -c / cmd /c 包装执行，请直接指定视觉 CLI 可执行文件。"
    if not any("{image}" in tok for tok in tokens[1:]):
        return False, "LOCAL_MCP_VISION_CMD 缺少必需的 {image} 占位符。"

    cleaned_q = (question or "").replace("\x00", "").strip()[:4000]
    effective_question = cleaned_q or _DEFAULT_VISION_QUESTION
    image_str = str(image_path)
    argv = [tokens[0]] + [
        _VISION_PLACEHOLDER_RE.sub(
            lambda m: image_str if m.group(0) == "{image}" else effective_question,
            tok,
        )
        for tok in tokens[1:]
    ]
    timeout_sec = _get_vision_timeout_seconds()
    acquired = _VISION_SEMAPHORE.acquire(timeout=timeout_sec)
    if not acquired:
        return False, f"本地视觉代理排队超时（>{timeout_sec}s）。"
    try:
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                env=_build_dev_env(),
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return False, f"本地视觉代理超时（>{timeout_sec}s）。"
        except (OSError, ValueError) as exc:
            return False, redact_secrets(f"启动本地视觉代理失败：{exc}")[:2000]
    finally:
        _VISION_SEMAPHORE.release()

    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()
    if raw_out:
        try:
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                if parsed.get("ok") is False or proc.returncode != 0:
                    err_msg = str(parsed.get("error") or parsed.get("message") or raw_err or raw_out)
                    return False, redact_secrets(err_msg)[:2000]
                text_val = parsed.get("text")
                if isinstance(text_val, str):
                    if text_val.strip():
                        return True, redact_secrets(text_val.strip())[:8000]
                    return False, "本地视觉代理返回空文本。"
        except json.JSONDecodeError:
            pass
    if proc.returncode == 0 and raw_out:
        return True, redact_secrets(raw_out)[:8000]
    err_detail = raw_err or raw_out or f"退出码 {proc.returncode}"
    return False, redact_secrets(err_detail)[:2000]


def _read_image_sync(
    path: str,
    max_dimension: int = 2560,
    question: str = "",
    sid: str = "default",
    cname: str = "",
    action_name: str = "read_image",
    started_monotonic: float | None = None,
) -> list[TextContent | ImageContent]:
    t0 = started_monotonic if started_monotonic is not None else time.monotonic()
    target = _resolve_path(path)
    if is_protected_secret_file(target):
        return [TextContent(type="text", text=f"安全拦截：禁止读取隔离密钥文件：{target}")]
    if not target.exists():
        return [TextContent(type="text", text=f"错误：图片文件不存在：{target}")]
    if not target.is_file():
        return [TextContent(type="text", text=f"错误：路径不是文件：{target}")]

    suffix = target.suffix.lower()
    mime = _IMAGE_MIME_BY_SUFFIX.get(suffix)
    if not mime:
        return [
            TextContent(
                type="text",
                text=f"错误：不支持的图片格式 '{suffix}'（支持 .png/.jpg/.jpeg/.webp/.gif）。",
            )
        ]

    max_dimension = max(256, min(max_dimension, 4096))
    try:
        orig_size = target.stat().st_size
    except OSError as exc:
        return [TextContent(type="text", text=f"错误：无法读取图片元数据：{exc}")]

    data: bytes = b""
    out_mime = mime
    note = f"{_human_size(orig_size)}"
    was_resized = False
    width = height = 0

    # Inspect dimensions & alpha on macOS via `sips`; only resize when needed, preserving alpha PNGs
    if sys.platform == "darwin" and suffix in {".png", ".jpg", ".jpeg"}:
        has_alpha = False
        try:
            info_proc = subprocess.run(
                ["sips", "-g", "pixelWidth", "-g", "pixelHeight", "-g", "hasAlpha", str(target)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if info_proc.returncode == 0:
                for ln in info_proc.stdout.splitlines():
                    if "pixelWidth:" in ln:
                        width = int(ln.split(":", 1)[1].strip())
                    elif "pixelHeight:" in ln:
                        height = int(ln.split(":", 1)[1].strip())
                    elif "hasAlpha:" in ln:
                        has_alpha = ln.split(":", 1)[1].strip().lower() == "yes"
        except Exception:
            pass

        dim_unknown = width == 0 and height == 0
        need_downscale = max(width, height) > max_dimension or (dim_unknown and orig_size > _MAX_IMAGE_BYTES)
        need_resize = need_downscale or orig_size > _MAX_IMAGE_BYTES
        if need_resize:
            # Preserve PNG if image has alpha and is being downscaled; otherwise fall back to stepped JPEG quality
            attempts: list[tuple[str, str, str, int | None]] = []
            if suffix == ".png" and has_alpha and need_downscale:
                attempts.append(("png", ".png", "image/png", None))
            attempts.extend(
                [
                    ("jpeg", ".jpg", "image/jpeg", 82),
                    ("jpeg", ".jpg", "image/jpeg", 65),
                    ("jpeg", ".jpg", "image/jpeg", 50),
                ]
            )
            for fmt, ext, fmt_mime, quality in attempts:
                tmp_out = ""
                try:
                    with tempfile.NamedTemporaryFile(prefix="web_ai_img_", suffix=ext, delete=False) as tf:
                        tmp_out = tf.name
                    cmd = ["sips"]
                    if need_downscale:
                        cmd.extend(["-Z", str(max_dimension)])
                    cmd.extend(["-s", "format", fmt])
                    if fmt == "jpeg" and quality is not None:
                        cmd.extend(["-s", "formatOptions", str(quality)])
                    cmd.extend([str(target), "--out", tmp_out])
                    proc = subprocess.run(cmd, capture_output=True, timeout=15)
                    if proc.returncode == 0 and Path(tmp_out).is_file():
                        resized = Path(tmp_out).read_bytes()
                        if 0 < len(resized) <= _MAX_IMAGE_BYTES:
                            data = resized
                            out_mime = fmt_mime
                            was_resized = True
                            action_label = "缩放" if need_downscale else "压缩"
                            note = f"原图 {_human_size(orig_size)} -> {action_label} {_human_size(len(data))}"
                            break
                except Exception:
                    pass
                finally:
                    if tmp_out:
                        try:
                            Path(tmp_out).unlink(missing_ok=True)
                        except OSError:
                            pass

    if not data:
        if orig_size > _MAX_IMAGE_BYTES:
            return [
                TextContent(
                    type="text",
                    text=f"错误：图片体积过大（{_human_size(orig_size)}，上限 2 MB），请缩小尺寸后重试。",
                )
            ]
        try:
            data = target.read_bytes()
        except OSError as exc:
            return [TextContent(type="text", text=f"错误：读取图片失败：{exc}")]

    vision_block = ""
    vision_detail = ""
    vision_status = "ok"
    if os.environ.get("LOCAL_MCP_VISION_CMD", "").strip():
        vis_tmp = ""
        try:
            vis_path = target
            # On macOS, convert PNG screenshots to JPEG for the vision bridge (faster & avoids Web UI PNG upload quirks)
            if sys.platform == "darwin" and suffix == ".png":
                try:
                    with tempfile.NamedTemporaryFile(prefix="web_ai_vis_", suffix=".jpg", delete=False) as vtf:
                        vis_tmp = vtf.name
                    sips_cmd = ["sips"]
                    if max(width, height) > max_dimension:
                        sips_cmd.extend(["-Z", str(max_dimension)])
                    sips_cmd.extend(["-s", "format", "jpeg", "-s", "formatOptions", "85", str(target), "--out", vis_tmp])
                    conv = subprocess.run(sips_cmd, capture_output=True, timeout=15)
                    if conv.returncode == 0 and Path(vis_tmp).is_file() and Path(vis_tmp).stat().st_size > 0:
                        vis_path = Path(vis_tmp)
                    else:
                        try:
                            Path(vis_tmp).unlink(missing_ok=True)
                        except OSError:
                            pass
                        vis_tmp = ""
                except (OSError, subprocess.TimeoutExpired):
                    if vis_tmp:
                        try:
                            Path(vis_tmp).unlink(missing_ok=True)
                        except OSError:
                            pass
                        vis_tmp = ""
            if not vis_tmp and was_resized:
                ext = _IMAGE_SUFFIX_BY_MIME.get(out_mime, ".jpg")
                with tempfile.NamedTemporaryFile(prefix="web_ai_vis_", suffix=ext, delete=False) as vtf:
                    vis_tmp = vtf.name
                    vtf.write(data)
                vis_path = Path(vis_tmp)
            ok_vis, vis_text = _run_local_vision_bridge(vis_path, question)
            if ok_vis and vis_text:
                vision_block = f"\n\n[本地视觉核验结果]\n{vis_text}"
                vision_detail = vis_text
                note += " · 视觉桥接"
            elif vis_text:
                vision_block = f"\n\n[本地视觉桥接失败]\n{vis_text}"
                vision_detail = vis_text
                vision_status = "error"
                note += " · 视觉桥接失败"
        finally:
            if vis_tmp:
                try:
                    Path(vis_tmp).unlink(missing_ok=True)
                except OSError:
                    pass

    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    record_activity(
        action_name,
        str(target),
        note,
        category="read",
        detail=vision_detail,
        status=vision_status,
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        duration_ms=dur_ms,
    )
    encoded = base64.b64encode(data).decode("ascii")
    prefix = "已完成模拟器截图" if action_name == "capture_simulator" else "已读取图片"
    return [
        TextContent(type="text", text=f"{prefix}：{target}（{note}）{vision_block}"),
        ImageContent(type="image", data=encoded, mimeType=out_mime),
    ]


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def read_image(
    path: str,
    max_dimension: int = 2560,
    question: str = "",
    ctx: Context | None = None,
) -> list[TextContent | ImageContent]:
    """Read a local image (PNG/JPG/WebP/GIF) and return standard MCP ImageContent. When LOCAL_MCP_VISION_CMD is configured, also runs the local vision bridge with optional `question` and embeds the visual inspection report in TextContent so web clients that strip ImageContent (such as Gemini Web) can still inspect screenshots."""
    sid, cname = _extract_session_info(ctx)
    items = await asyncio.to_thread(_read_image_sync, path, max_dimension, question, sid, cname)
    is_err = bool(items and isinstance(items[0], TextContent) and _is_tool_error_result(items[0].text))
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    extra = _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)
    if extra and items and isinstance(items[0], TextContent):
        items[0] = TextContent(type="text", text=items[0].text + extra)
    return items


_SIM_SCREENSHOT_DIR = Path(tempfile.gettempdir()) / "web-ai-local-mcp-sim"
_MAX_SIM_SCREENSHOTS = 20


def _capture_simulator_sync(
    question: str = "",
    device: str = "booted",
    max_dimension: int = 2560,
    sid: str = "default",
    cname: str = "",
) -> list[TextContent | ImageContent]:
    t0 = time.monotonic()
    if sys.platform != "darwin":
        return [TextContent(type="text", text="错误：capture_simulator 仅支持 macOS + Xcode iOS 模拟器。")]
    dev = str(device or "booted").strip()
    if not dev or len(dev) > 128 or dev.startswith("-") or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in dev):
        return [TextContent(type="text", text="错误：device 参数无效，请传 'booted' 或有效的模拟器 UDID。")]

    try:
        _SIM_SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        st = os.lstat(_SIM_SCREENSHOT_DIR)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return [TextContent(type="text", text="安全拦截：模拟器临时截图目录权限或类型异常。")]
        try:
            os.chmod(_SIM_SCREENSHOT_DIR, 0o700)
        except OSError:
            pass
        now_ts = time.time()
        existing = []
        for p in _SIM_SCREENSHOT_DIR.glob("sim-*.png"):
            try:
                pst = p.stat()
                existing.append((pst.st_mtime, p))
            except OSError:
                continue
        existing.sort(key=lambda item: item[0], reverse=True)
        for mtime, old_png in existing[_MAX_SIM_SCREENSHOTS:]:
            if (now_ts - mtime) < 10:
                continue
            try:
                old_png.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError as exc:
        return [TextContent(type="text", text=f"错误：创建模拟器截图目录失败：{exc}")]

    out_path = _SIM_SCREENSHOT_DIR / f"sim-{int(time.time())}-{secrets.token_hex(3)}.png"
    try:
        proc = subprocess.run(
            ["xcrun", "simctl", "io", dev, "screenshot", "--type=png", str(out_path)],
            capture_output=True,
            text=True,
            timeout=20,
            shell=False,
        )
    except FileNotFoundError:
        out_path.unlink(missing_ok=True)
        return [TextContent(type="text", text="错误：未找到 xcrun，请确认已安装 Xcode Command Line Tools。")]
    except subprocess.TimeoutExpired:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "capture_simulator",
            dev,
            "模拟器截图超时",
            category="read",
            status="error",
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return [TextContent(type="text", text="错误：模拟器截图超时（>20s），请确认 iOS 模拟器响应正常。")]
    except OSError as exc:
        return [TextContent(type="text", text=f"错误：调用 xcrun simctl 失败：{exc}")]

    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err_msg = (proc.stderr or proc.stdout or "").strip() or f"退出码 {proc.returncode}"
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "capture_simulator",
            dev,
            f"截图失败：{err_msg[:80]}",
            category="read",
            detail=err_msg,
            status="error",
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return [TextContent(type="text", text=f"错误：模拟器截图失败（设备：{dev}）：{err_msg}")]

    return _read_image_sync(
        str(out_path),
        max_dimension=max_dimension,
        question=question,
        sid=sid,
        cname=cname,
        action_name="capture_simulator",
        started_monotonic=t0,
    )


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def capture_simulator(
    question: str = "",
    device: str = "booted",
    max_dimension: int = 2560,
    ctx: Context | None = None,
) -> list[TextContent | ImageContent]:
    """Capture a screenshot of the booted macOS iOS Simulator (via xcrun simctl) and immediately run visual inspection (ImageContent + optional LOCAL_MCP_VISION_CMD report) in a single call."""
    sid, cname = _extract_session_info(ctx)
    items = await asyncio.to_thread(_capture_simulator_sync, question, device, max_dimension, sid, cname)
    is_err = bool(items and isinstance(items[0], TextContent) and _is_tool_error_result(items[0].text))
    extra = _collect_bg_job_notifications(sid, include_heartbeat=not is_err)
    if extra and items and isinstance(items[0], TextContent):
        items[0] = TextContent(type="text", text=items[0].text + extra)
    return items


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def capture_web_page(
    url: str,
    width: int = 1280,
    height: int = 800,
    wait_ms: int = 800,
    full_page: bool = False,
    ctx: Context | None = None,
) -> list[TextContent | ImageContent]:
    """Capture a headless Chrome screenshot of a local or public web page and collect console/network errors in one call."""
    t0 = time.monotonic()
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(capture_web_page_sync, url, width, height, wait_ms, full_page)
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    if not res.get("ok"):
        err_msg = f"网页截图失败：{res.get('error', '未知错误')}"
        record_activity(
            "capture_web_page",
            url[:120],
            err_msg[:120],
            category="read",
            status="error",
            detail=err_msg,
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return [TextContent(type="text", text=err_msg + _collect_bg_job_notifications(sid, include_heartbeat=False))]

    extra = _collect_bg_job_notifications(sid)

    c_errs = res.get("console_errors") or []
    n_errs = res.get("network_errors") or []
    summary_lines = [
        f"已截取页面：{res.get('title') or res.get('final_url')}（{res.get('width')}x{res.get('height')}，控制台 {len(c_errs)} 错误，网络 {len(n_errs)} 失败）"
    ]
    if c_errs:
        summary_lines.append("控制台错误：\n- " + "\n- ".join(c_errs))
    if n_errs:
        summary_lines.append("网络失败：\n- " + "\n- ".join(n_errs))

    record_activity(
        "capture_web_page",
        str(res.get("final_url") or url)[:120],
        summary_lines[0],
        category="read",
        status="ok",
        detail="\n".join(summary_lines),
        session_id=sid,
        client_name=cname,
        duration_ms=dur_ms,
    )
    items: list[TextContent | ImageContent] = [
        TextContent(type="text", text="\n".join(summary_lines) + extra),
    ]
    png_b64 = str(res.get("png_base64") or "")
    if png_b64:
        items.append(ImageContent(type="image", data=png_b64, mimeType="image/png"))
    return items


def _search_files_sync(
    query: str,
    path: str = "",
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    max_results: int = 100,
    sid: str = "",
    cname: str = "",
    context_lines: int = 0,
) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    if not query:
        err = "错误：query 不能为空。"
        record_activity(
            "search_files",
            str(target),
            "关键词为空",
            category="read",
            detail=err,
            status="error",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )
        return err

    status = "error"
    detail = ""
    try:
        res = _search_files_body(query, target, is_regex, case_sensitive, file_glob, max_results, context_lines=context_lines)
        status = _classify_result_status(res)
        if status != "ok":
            detail = res[:500]
        return res
    finally:
        record_activity(
            "search_files",
            str(target),
            f"关键词：{query[:60]}",
            category="read",
            detail=detail,
            status=status,
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )


_MAX_SEARCH_OUTPUT_BYTES = 24 * 1024


def _search_files_body(
    query: str,
    target: Path,
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    max_results: int = 100,
    context_lines: int = 0,
    max_output_bytes: int = _MAX_SEARCH_OUTPUT_BYTES,
) -> str:
    if not target.exists():
        return f"错误：路径不存在：{target}"

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if is_regex else re.escape(query), flags)
    except re.error as exc:
        return f"错误：正则表达式无效：{exc}"

    max_results = max(1, min(max_results, 500))
    ctx_lines = max(0, min(_safe_int(context_lines, 0), 5))
    byte_limit = max(2048, min(_safe_int(max_output_bytes, _MAX_SEARCH_OUTPUT_BYTES), _MAX_SEARCH_OUTPUT_BYTES))
    matches: list[str] = []
    match_count = 0
    used_bytes = 0
    byte_capped = False
    limit_reached = False
    has_emitted_any = False

    def _iter_candidate_files():
        if target.is_file():
            if not is_protected_secret_file(target):
                yield target
            return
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
                if is_protected_secret_file(fpath):
                    continue
                try:
                    if fpath.stat().st_size > MAX_SEARCH_FILE_BYTES:
                        continue
                except OSError:
                    continue
                yield fpath

    def _clean_snippet(raw: str, strip_ws: bool = True) -> str:
        s = redact_secrets(raw.strip() if strip_ws else raw.rstrip())
        return (s[:300] + "...") if len(s) > 300 else s

    def _append_block(block_lines: list[str]) -> bool:
        nonlocal used_bytes, byte_capped, has_emitted_any
        blen = sum(len(t.encode("utf-8")) + 1 for t in block_lines)
        if used_bytes + blen > byte_limit and matches:
            byte_capped = True
            return False
        matches.extend(block_lines)
        used_bytes += blen
        has_emitted_any = True
        return True

    max_search_line_chars = 8192
    is_target_dir = target.is_dir()
    for fpath in _iter_candidate_files():
        if byte_capped or limit_reached:
            break
        try:
            with fpath.open("rb") as fb:
                if _is_binary_bytes(fb.read(4096)):
                    continue
            display_path = str(fpath)
            if is_target_dir:
                try:
                    display_path = str(fpath.relative_to(target))
                except ValueError:
                    pass
            with fpath.open("r", encoding="utf-8", errors="replace") as ft:
                idx = 0
                prev_buf: deque[tuple[int, str]] = deque(maxlen=ctx_lines) if ctx_lines > 0 else deque(maxlen=0)
                last_emitted_line = 0
                after_remaining = 0
                while True:
                    raw_line = ft.readline(max_search_line_chars)
                    if not raw_line:
                        break
                    idx += 1
                    if not (raw_line.endswith("\n") or raw_line.endswith("\r")):
                        # Drain remainder of ultra-long minified line to avoid ReDoS / RAM spikes
                        while True:
                            extra = ft.readline(65536)
                            if not extra or extra.endswith("\n") or extra.endswith("\r"):
                                break
                    line = raw_line.rstrip("\r\n")
                    is_hit = bool(pattern.search(line))
                    if limit_reached:
                        if is_hit or after_remaining <= 0:
                            break
                        if not _append_block([f"{display_path}-{idx}- {_clean_snippet(line, strip_ws=False)}"]):
                            break
                        last_emitted_line = idx
                        after_remaining -= 1
                        if after_remaining <= 0:
                            break
                        continue
                    if is_hit:
                        if ctx_lines > 0:
                            pending_before = [(ln, txt) for ln, txt in prev_buf if ln > last_emitted_line]
                            first_block_line = pending_before[0][0] if pending_before else idx
                            hunk: list[str] = []
                            need_sep = (
                                (last_emitted_line == 0 and has_emitted_any)
                                or (last_emitted_line > 0 and first_block_line > last_emitted_line + 1)
                            )
                            if need_sep:
                                hunk.append("--")
                            for b_ln, b_txt in pending_before:
                                hunk.append(f"{display_path}-{b_ln}- {_clean_snippet(b_txt, strip_ws=False)}")
                            hunk.append(f"{display_path}:{idx}: {_clean_snippet(line, strip_ws=False)}")
                            if not _append_block(hunk):
                                break
                            last_emitted_line = idx
                            after_remaining = ctx_lines
                            prev_buf.clear()
                        else:
                            if not _append_block([f"{display_path}:{idx}: {_clean_snippet(line, strip_ws=True)}"]):
                                break
                        match_count += 1
                        if match_count >= max_results:
                            limit_reached = True
                            if ctx_lines == 0:
                                break
                    elif ctx_lines > 0:
                        if after_remaining > 0:
                            if not _append_block([f"{display_path}-{idx}- {_clean_snippet(line, strip_ws=False)}"]):
                                break
                            last_emitted_line = idx
                            after_remaining -= 1
                        else:
                            prev_buf.append((idx, line))
        except OSError:
            continue

    if not matches:
        return f"未找到匹配内容：{query}（目录：{target}）"
    if limit_reached:
        matches.append(
            f"\n[已达到最大返回条数 {max_results}，请缩小搜索范围或提供 file_glob。]"
        )
    elif byte_capped:
        matches.append(
            f"\n[搜索输出已达 {_human_size(byte_limit)} 上限，后续匹配已省略；可缩小范围或设 context_lines=0。]"
        )
    ctx_note = f"，前后各 {ctx_lines} 行上下文" if ctx_lines > 0 else ""
    return f"搜索：{query}（目录：{target}，共 {match_count} 条匹配{ctx_note}）\n" + "\n".join(matches)


def _search_files_only_body(
    query: str,
    target: Path,
    is_regex: bool,
    case_sensitive: bool,
    file_glob: str,
    max_results: int,
) -> str:
    """Fast `rg -l`-style file-only search returning matching file paths with hit counts."""
    if not query:
        return "错误：query 不能为空。"
    if not target.exists():
        return f"错误：路径不存在：{target}"
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if is_regex else re.escape(query), flags)
    except re.error as exc:
        return f"错误：正则表达式无效：{exc}"

    cap = max(1, min(_safe_int(max_results, 100), 500))
    if target.is_file():
        candidates = [target]
    else:
        candidates = []
        for root, dirs, files in os.walk(target, followlinks=False):
            root_path = Path(root)
            dirs[:] = sorted(d for d in dirs if not _should_skip_dir(root_path / d, target))
            for fname in sorted(files):
                if fname.startswith("._"):
                    continue
                if file_glob and not fnmatch.fnmatch(fname, file_glob):
                    continue
                candidates.append(root_path / fname)

    hits: list[tuple[str, int]] = []
    truncated = False
    for fp in candidates:
        if len(hits) >= cap:
            truncated = True
            break
        if fp.is_symlink() or is_protected_secret_file(fp):
            continue
        try:
            if is_protected_secret_file(fp.resolve()):
                continue
        except OSError:
            continue
        try:
            if fp.stat().st_size > MAX_SEARCH_FILE_BYTES:
                continue
            raw = fp.read_bytes()
            if _is_binary_bytes(raw[:4096]):
                continue
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        cnt = sum(1 for ln in text.splitlines() if pattern.search(ln))
        if cnt > 0:
            rel = str(fp.relative_to(target)) if target.is_dir() else fp.name
            hits.append((rel, cnt))

    if not hits:
        return f"未找到匹配文件：{query}（目录：{target}）"
    lines = [f"匹配文件：{query}（目录：{target}，共 {len(hits)} 个文件）"]
    for rel, cnt in hits:
        lines.append(f"- {rel} ({cnt} 处匹配)")
    if truncated:
        lines.append(f"\n[已达到最大返回文件数 {cap}，请缩小搜索范围或提供 file_glob。]")
    return redact_secrets("\n".join(lines))


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def search_files(
    query: str = "",
    queries: list[str | dict[str, Any]] | None = None,
    path: str = "",
    mode: str = "matches",
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    context_lines: int = 0,
    max_results: int | None = None,
    ctx: Context | None = None,
) -> str:
    """Search text or regex across files (single `query` or up to 8 concurrent `queries`).
    - `mode='matches'` (default): matching lines with optional `context_lines` (0-5).
    - `mode='files'`: fast file-only list with match counts (`rg -l` style, saves context).
    - `mode='symbols'`: directly return complete enclosing AST/outline symbol bodies for top deduplicated matches in 1 round-trip.
    - `queries`: up to 8 concurrent searches (string or `{query, path?, is_regex?, case_sensitive?, file_glob?, context_lines?}`).
    """
    sid, cname = _extract_session_info(ctx)
    m = str(mode or "matches").strip().lower()
    if m not in {"matches", "files", "symbols"}:
        return f"错误：不支持的 mode='{mode}'，仅支持 'matches'、'files' 或 'symbols'。" + _collect_bg_job_notifications(sid, include_heartbeat=False)

    if queries is not None:
        eff_max = max_results if max_results is not None else (4 if m == "symbols" else 20)
        res = await asyncio.to_thread(
            _batch_search_files_sync,
            queries,
            path,
            is_regex,
            case_sensitive,
            file_glob,
            eff_max,
            sid,
            cname,
            context_lines,
            m,
        )
        if _is_tool_error_result(res):
            return res + _collect_bg_job_notifications(sid, include_heartbeat=False)
        last_q_gate_sid = ""
        for q_item in queries[:8]:
            q_str = q_item.get("query", "") if isinstance(q_item, dict) else str(q_item or "")
            q_path = q_item.get("path", path) if isinstance(q_item, dict) else path
            if q_str:
                q_gate_sid = _scope_sid_for_path(sid, q_path or path)
                record_search(q_gate_sid, q_str)
                last_q_gate_sid = q_gate_sid
        gate_sid = _scope_sid_for_path(sid, path) if str(path or "").strip() else last_q_gate_sid
        return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, output_bytes=len(res.encode("utf-8", errors="ignore")))

    if not str(query or "").strip():
        return "错误：请提供 `query`（单条搜索）或 `queries`（批量最多 8 组并发搜索）。" + _collect_bg_job_notifications(sid, include_heartbeat=False)

    if m == "symbols":
        eff_syms = max_results if max_results is not None else 5
        res = await asyncio.to_thread(
            _search_and_read_sync,
            query,
            path,
            is_regex,
            case_sensitive,
            file_glob,
            eff_syms,
            4000,
            20,
            sid,
            cname,
        )
    elif m == "files":
        eff_max = max_results if max_results is not None else 100
        def _run_files_mode() -> str:
            t0 = time.monotonic()
            tgt = _resolve_path(path)
            out = _search_files_only_body(query, tgt, is_regex, case_sensitive, file_glob, eff_max)
            record_activity(
                "search_files",
                str(tgt),
                f"[files] {query[:60]}",
                category="read",
                print_to_terminal=False,
                session_id=sid,
                client_name=cname,
                project_hint=str(tgt),
                duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
            )
            return out
        res = await asyncio.to_thread(_run_files_mode)
    else:
        eff_max = max_results if max_results is not None else 100
        res = await asyncio.to_thread(
            _search_files_sync, query, path, is_regex, case_sensitive, file_glob, eff_max, sid, cname, context_lines
        )
    if _is_tool_error_result(res):
        return res + _collect_bg_job_notifications(sid, include_heartbeat=False)
    gate_sid = _scope_sid_for_path(sid, path)
    record_search(gate_sid, query)
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid)


_MAX_BATCH_SEARCH_QUERIES = 8
_MAX_BATCH_SEARCH_BYTES = 48 * 1024
_MAX_BATCH_READ_FILES = 10
_DEFAULT_BATCH_READ_BYTES = 98304
_MAX_BATCH_READ_BYTES = 262144
_STACK_MARKERS = (
    "Package.swift",
    "Podfile",
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "Cargo.toml",
    "go.mod",
    "Makefile",
    "Dockerfile",
)


_MAX_INSPECT_BYTES = 32 * 1024


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _run_git_probe(cwd: Path, args: list[str], *, strip_leading: bool = True) -> str:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=5,
            shell=False,
        )
        if proc.returncode == 0:
            raw = (proc.stdout or "")[:16384]
            cleaned = raw.strip() if strip_leading else raw.rstrip("\r\n")
            return redact_secrets(cleaned)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


_PREFLIGHT_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        "bun.lock",
        "poetry.lock",
        "uv.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "go.sum",
        "Package.resolved",
        "Podfile.lock",
        "Gemfile.lock",
        "composer.lock",
        "flake.lock",
    }
)
_PREFLIGHT_MANIFESTS = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "setup.py",
        "setup.cfg",
        "Cargo.toml",
        "go.mod",
        "Package.swift",
        "Podfile",
        "Gemfile",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "CMakeLists.txt",
        "Makefile",
        "Dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
    }
)


def _resolve_git_dir_no_shell(target: Path) -> Path | None:
    """Resolve .git directory for normal repos and git worktrees/submodules without invoking a shell."""
    dot_git = target / ".git"
    try:
        if dot_git.is_symlink():
            return None
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            with dot_git.open("rb") as fb:
                raw = fb.read(4096).decode("utf-8", errors="ignore").strip()
            if raw.lower().startswith("gitdir:"):
                rel = raw[len("gitdir:") :].strip()
                if rel:
                    cand = Path(rel)
                    if not cand.is_absolute():
                        cand = (target / cand).resolve()
                    if cand.is_dir() and not cand.is_symlink():
                        return cand
    except OSError:
        return None
    return None


def _collect_deterministic_preflight(
    target: Path,
    root_children: list[Path],
    git_branch: str,
    git_status_rows: list[str],
) -> list[str]:
    """零 Shell 确定性预检：锁文件/清单、.github/workflows、Git 脏状态。"""
    manifests: list[str] = []
    lockfiles: list[str] = []
    for child in root_children:
        if child.is_symlink() or not child.is_file():
            continue
        if child.name in _PREFLIGHT_LOCKFILES:
            lockfiles.append(child.name)
        elif child.name in _PREFLIGHT_MANIFESTS:
            manifests.append(child.name)

    workflows: list[str] = []
    gh_dir = target / ".github"
    wf_dir = gh_dir / "workflows"
    try:
        if gh_dir.is_dir() and not gh_dir.is_symlink() and wf_dir.is_dir() and not wf_dir.is_symlink():
            for wf in sorted(wf_dir.iterdir(), key=lambda p: p.name.lower()):
                if wf.is_symlink() or not wf.is_file():
                    continue
                if wf.suffix.lower() in {".yml", ".yaml"}:
                    workflows.append(wf.name)
                    if len(workflows) >= 20:
                        break
    except OSError:
        pass

    lines: list[str] = []
    if manifests or lockfiles:
        m_txt = ", ".join(manifests) if manifests else "无"
        l_txt = ", ".join(lockfiles) if lockfiles else "无"
        lines.append(f"- 清单/锁文件：清单 [{m_txt}] · 锁文件 [{l_txt}]")
    else:
        lines.append("- 清单/锁文件：未检测到常见清单或锁文件")

    if workflows:
        lines.append(f"- CI 工作流（.github/workflows）：{', '.join(workflows)}")
    else:
        lines.append("- CI 工作流（.github/workflows）：无")

    git_dir = _resolve_git_dir_no_shell(target)
    if git_branch:
        staged = 0
        unstaged = 0
        untracked = 0
        conflicts = 0
        for row in git_status_rows:
            if len(row) < 2:
                continue
            x, y = row[0], row[1]
            if x == "?" and y == "?":
                untracked += 1
            elif x == "U" or y == "U" or (x, y) in {("A", "A"), ("D", "D")}:
                conflicts += 1
            else:
                if x not in (" ", "?"):
                    staged += 1
                if y not in (" ", "?"):
                    unstaged += 1
        git_ops: list[str] = []
        if git_dir is not None:
            for marker, label in (
                ("MERGE_HEAD", "MERGE"),
                ("REBASE_HEAD", "REBASE"),
                ("rebase-merge", "REBASE"),
                ("rebase-apply", "REBASE"),
                ("CHERRY_PICK_HEAD", "CHERRY-PICK"),
                ("REVERT_HEAD", "REVERT"),
            ):
                if (git_dir / marker).exists() and label not in git_ops:
                    git_ops.append(label)
        op_note = f" · 进行中：{'/'.join(git_ops)}" if git_ops else ""
        conflict_note = f" / 冲突 {conflicts}" if conflicts else ""
        if git_status_rows:
            lines.append(
                f"- Git 脏状态：脏（共 {len(git_status_rows)} 项：暂存 {staged} / 未暂存 {unstaged} / 未跟踪 {untracked}{conflict_note}{op_note}）"
            )
        else:
            lines.append(f"- Git 脏状态：干净（0 暂存 / 0 未暂存 / 0 未跟踪{op_note}）")
    elif git_dir is not None:
        lines.append("- Git 脏状态：空 Git 仓库（尚无提交）")
    else:
        lines.append("- Git 脏状态：非 Git 仓库")
    return lines


def _inspect_project_sync(path: str, max_depth: int, max_entries: int, sid: str, cname: str) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    if not target.exists():
        return f"错误：路径不存在：{target}"
    if not target.is_dir():
        return f"错误：路径不是目录：{target}"

    depth_cap = max(1, min(_safe_int(max_depth, 2), 4))
    entry_cap = max(20, min(_safe_int(max_entries, 120), 250))

    # 1. Detect tech stack markers at root
    stack_hits: list[str] = []
    try:
        root_children = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        return f"错误：无法读取目录 {target}：{exc}"

    for child in root_children:
        if child.name.endswith((".xcodeproj", ".xcworkspace")):
            stack_hits.append(child.name)
        elif child.name in _STACK_MARKERS:
            stack_hits.append(child.name)

    # 2. Git summary (branch, recent commits, short status)
    git_lines: list[str] = []
    git_status_rows: list[str] = []
    branch = _run_git_probe(target, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch:
        git_lines.append(f"分支：{branch}")
        log_out = _run_git_probe(target, ["log", "-n", "3", "--oneline"])
        if log_out:
            git_lines.append("最近提交：\n" + "\n".join(f"  {ln}" for ln in log_out.splitlines()[:3]))
        st_out = _run_git_probe(target, ["status", "--short"], strip_leading=False)
        if st_out:
            git_status_rows = st_out.splitlines()
            shown = git_status_rows[:30]
            git_lines.append(f"未提交改动（共 {len(git_status_rows)} 项）：\n" + "\n".join(f"  {ln}" for ln in shown))
            if len(git_status_rows) > 30:
                git_lines.append(f"  ... 其余 {len(git_status_rows) - 30} 项已省略")
        else:
            git_lines.append("工作区干净（无未提交改动）")

    preflight_lines = _collect_deterministic_preflight(target, root_children, branch, git_status_rows)

    # 3. Compact directory tree (never follow symlinks)
    tree_lines: list[str] = []
    truncated_tree = False

    def _walk_tree(cur: Path, depth: int) -> None:
        nonlocal truncated_tree
        if depth > depth_cap or truncated_tree:
            return
        try:
            items = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        indent = "  " * (depth - 1)
        for item in items:
            if item.name in (".DS_Store", ".git") or item.name.startswith("._"):
                continue
            is_link = item.is_symlink()
            is_real_dir = (not is_link) and item.is_dir()
            if is_real_dir and _should_skip_dir(item, target):
                continue
            if len(tree_lines) >= entry_cap:
                truncated_tree = True
                return
            suffix = "@" if is_link else ("/" if is_real_dir else "")
            tree_lines.append(f"{indent}{item.name}{suffix}")
            if is_real_dir and depth < depth_cap:
                _walk_tree(item, depth + 1)

    _walk_tree(target, 1)

    # 4. Project rule guides, recent project memories, and lightweight skill/handoff counts
    rule_files = find_project_rule_files(target)
    try:
        _, mem_entries = discover_project_memories(target, include_antigravity=False)
        total_memories = len(mem_entries)
        memories = list(mem_entries)[:5]
    except Exception:
        total_memories = 0
        memories = []
    try:
        proj_skills, _ = discover_all(project_path=target, include_builtin=False)
        skill_count = len(proj_skills)
    except Exception:
        skill_count = 0
    has_handoff_md = (target / "HANDOFF.md").is_file()
    try:
        handoff_items = list_session_handoffs()
        matching_handoff = next(
            (h for h in handoff_items if str(h.get("project") or "").lower() == target.name.lower()),
            None,
        )
    except Exception:
        matching_handoff = None

    cur_perm = get_permission_mode()
    perm_label = _PERMISSION_MODE_LABELS.get(cur_perm, cur_perm)
    hint_bits = [f"Skills: {skill_count}", f"项目记忆: {total_memories}"]
    if matching_handoff:
        hint_bits.append(f"接力快照: {matching_handoff.get('updated_at_iso', '有')}")
    elif has_handoff_md:
        hint_bits.append("HANDOFF.md: 有")
    sections: list[str] = [
        f"# 项目速览：{target}\nMCP 服务：v{SERVER_VERSION}（权限模式：{perm_label} | {' · '.join(hint_bits)}）"
    ]
    if stack_hits:
        sections.append(f"## 技术栈标识\n{', '.join(stack_hits)}")
    if preflight_lines:
        sections.append("## 确定性预检\n" + "\n".join(preflight_lines))
    if git_lines:
        sections.append("## Git 状态\n" + "\n".join(git_lines))
    if rule_files:
        sections.append("## 规范文档（建议按需 read_file）\n" + "\n".join(f"- {rf}" for rf in rule_files))
    if memories:
        mem_lines = [
            f"- `{m.get('memory_id', '') if isinstance(m, dict) else getattr(m, 'memory_id', '')}` "
            f"[{m.get('source', 'memory') if isinstance(m, dict) else getattr(m, 'source', 'memory')}] "
            f"{m.get('title', '') if isinstance(m, dict) else getattr(m, 'title', '')}"
            for m in memories
        ]
        sections.append("## 近期项目记忆（前 5 条，可用 project_memory 读取）\n" + "\n".join(mem_lines))
    tree_block = "\n".join(tree_lines) if tree_lines else "(空目录)"
    if truncated_tree:
        tree_block += f"\n... (已达最大条目数 {entry_cap})"
    sections.append(f"## 目录树（深度 {depth_cap}）\n{tree_block}")

    result_text = redact_secrets("\n\n".join(sections))
    if len(result_text.encode("utf-8")) > _MAX_INSPECT_BYTES:
        result_text = result_text.encode("utf-8")[:_MAX_INSPECT_BYTES].decode("utf-8", errors="ignore") + "\n... (项目速览已达 32 KB 上限)"

    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    record_activity(
        "inspect_project",
        str(target),
        f"{len(tree_lines)} 项 · {len(rule_files)} 规范 · {len(memories)} 记忆",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(target),
        duration_ms=dur_ms,
    )
    return result_text


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def inspect_project(
    path: str = "",
    max_depth: int = 2,
    max_entries: int = 120,
    ctx: Context | None = None,
) -> str:
    """One-shot project orientation returning tech stack markers, Git status/recent commits, compact directory tree, discovered rule guides (AGENTS.md/CLAUDE.md), and recent project memory titles in a single call."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_inspect_project_sync, path, max_depth, max_entries, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _codegraph_explore_sync(
    query: str,
    path: str,
    max_files: int,
    auto_init: bool,
    sid: str,
    cname: str,
) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    if not target.exists():
        return f"错误：路径不存在：{target}"
    result = run_codegraph_explore(
        target,
        query,
        max_files=max(1, min(_safe_int(max_files, 4), 10)),
        auto_init=bool(auto_init),
    )
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    if not result.get("ok"):
        err_msg = str(result.get("error") or "codegraph 查询失败")
        record_activity(
            "codegraph_explore",
            str(target),
            f"回退提示：{err_msg[:80]}",
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            project_hint=str(target),
            duration_ms=dur_ms,
        )
        return f"提示：{err_msg}"

    header_bits = [f"项目：{result.get('root', target)}"]
    if result.get("auto_initialized"):
        header_bits.append("已自动建立本地 .codegraph 索引")
    output = f"# 代码图谱探索（{' · '.join(header_bits)}）\n\n{result.get('output', '')}"
    record_activity(
        "codegraph_explore",
        str(result.get("root", target)),
        redact_secrets(f"query={str(query).strip()[:40]} · {'自动建索引' if result.get('auto_initialized') else '命中缓存'}"),
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(result.get("root", target)),
        duration_ms=dur_ms,
    )
    return output


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def codegraph_explore(
    query: str,
    path: str = "",
    max_files: int = 4,
    auto_init: bool = True,
    ctx: Context | None = None,
) -> str:
    """High-density read-only code graph exploration via local codegraph CLI. Pass a symbol name or architectural question and project path to return definitions, source snippets, upstream/downstream call chains, and blast radius in one shot (with controlled lazy indexing on Git repos and timeout fallback)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_codegraph_explore_sync, query, path, max_files, auto_init, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _check_diagnostics_sync(
    path: str,
    paths: list[str] | None,
    use_lsp: bool,
    timeout_seconds: int,
    sid: str,
    cname: str,
) -> str:
    raw_items: list[str] = []
    if isinstance(paths, list):
        for item in paths[:12]:
            s = str(item or "").strip()
            if s:
                raw_items.append(s)
    if str(path or "").strip():
        raw_items.insert(0, str(path).strip())
    if not raw_items:
        raw_items = [""]

    resolved_targets: list[Path] = []
    for raw in raw_items:
        resolved_targets.append(_resolve_path(raw))

    clamped_timeout = max(5.0, min(float(_safe_int(timeout_seconds, 20)), 45.0))
    report = run_check_diagnostics(
        resolved_targets,
        max_files=12,
        timeout_s=clamped_timeout,
        use_lsp=bool(use_lsp),
    )
    anchor = resolved_targets[0]
    base_dir = anchor if anchor.is_dir() else anchor.parent
    formatted = format_diagnostics_report(report, base_dir=base_dir)
    record_activity(
        "check_diagnostics",
        str(anchor),
        f"检查 {report.get('files_checked', 0)} 文件 · 错误 {report.get('error_count', 0)} · 警告 {report.get('warning_count', 0)}",
        status="ok" if report.get("ok") else "error",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(anchor),
        duration_ms=int(report.get("elapsed_ms") or 0),
    )
    return formatted


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def check_diagnostics(
    path: str = "",
    paths: list[str] | None = None,
    use_lsp: bool = True,
    timeout_seconds: int = 20,
    ctx: Context | None = None,
) -> str:
    """Fast read-only compiler & syntax diagnostics without running a full build. Supports Swift (instant swiftc -parse + cached sourcekit-lsp typecheck when buildServer.json/Package.swift exists), Python (ast+compile), JSON, JavaScript (node --check), and TypeScript (tsc --noEmit). Pass a file, a directory (auto-picks Git dirty files), or `paths=[...]` (up to 12)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_check_diagnostics_sync, path, paths, use_lsp, timeout_seconds, sid, cname)
    is_err = _is_tool_error_result(res)
    hint_path = str(path or "").strip() or (str(paths[0]).strip() if isinstance(paths, list) and paths else "")
    gate_sid = _scope_sid_for_path(sid, hint_path, remember=False) if (not is_err and hint_path) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _build_context_pack_sync(
    path: str,
    query: str,
    symbols: list[str] | None,
    entry_files: list[str] | None,
    max_bytes: int,
    include_callers: bool,
    auto_init_graph: bool,
    sid: str,
    cname: str,
) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    if not target.exists():
        return f"错误：路径不存在：{target}"

    resolved_entries: list[Path] = []
    if isinstance(entry_files, list):
        base_for_rel = target if target.is_dir() else target.parent
        for raw_ef in entry_files[:6]:
            s = str(raw_ef or "").strip()
            if not s:
                continue
            p = Path(os.path.expanduser(s))
            if not p.is_absolute():
                p = base_for_rel / p
            resolved_entries.append(p)

    clean_syms = [str(x).strip() for x in (symbols or []) if isinstance(x, str) and str(x).strip()][:8]
    pack = _build_context_pack_impl(
        target,
        query=query,
        symbols=clean_syms,
        entry_files=resolved_entries,
        max_bytes=_safe_int(max_bytes, 28 * 1024),
        include_callers=bool(include_callers),
        auto_init_graph=bool(auto_init_graph),
    )
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    if not pack.get("ok"):
        return f"错误：{pack.get('error') or '上下文打包失败'}"

    # 将本次打包出的源码行区登记为已读，方便后续 edit_file 直接通过 Read-Before-Edit
    gate_sid = _scope_sid_for_path(sid, str(pack.get("project_root") or target), remember=True)
    for abs_fp, s_ln, e_ln in pack.get("packed_ranges") or []:
        try:
            record_file_read(gate_sid, Path(abs_fp), start_line=s_ln, end_line=e_ln)
        except Exception:
            pass
    if query or clean_syms:
        try:
            record_search(gate_sid, query or ",".join(clean_syms))
        except Exception:
            pass

    record_activity(
        "build_context_pack",
        str(pack.get("project_root") or target),
        f"{pack.get('sections_count', 0)} 段 · {pack.get('files_count', 0)} 文件 · {pack.get('bytes_used', 0) // 1024} KB",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(pack.get("project_root") or target),
        duration_ms=dur_ms,
    )
    return str(pack.get("text") or "")


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def build_context_pack(
    path: str = "",
    query: str = "",
    symbols: list[str] | None = None,
    entry_files: list[str] | None = None,
    max_bytes: int = 28672,
    include_callers: bool = True,
    auto_init_graph: bool = True,
    ctx: Context | None = None,
) -> str:
    """One-shot focused context packer for web AI: combines local codegraph exploration, upstream callers, and exact AST/outline symbol slices within `max_bytes` (default 28 KB, deduplicated & redacted) so you orient in 1 turn instead of 4-6 separate reads. Packed line ranges count as read for Read-Before-Edit."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(
        _build_context_pack_sync,
        path,
        query,
        symbols,
        entry_files,
        max_bytes,
        include_callers,
        auto_init_graph,
        sid,
        cname,
    )
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(
        sid,
        gate_sid=gate_sid,
        include_heartbeat=not is_err,
        output_bytes=0 if is_err else len(res.encode("utf-8", errors="ignore")),
    )


def _run_readonly_script_sync(
    code: str,
    path: str,
    inputs: dict[str, Any] | None,
    timeout_seconds: int,
    sid: str,
    cname: str,
) -> str:
    target = _resolve_path(path)
    if not target.exists():
        return f"错误：路径不存在：{target}"
    root = target if target.is_dir() else target.parent
    clamped_timeout = max(1.0, min(float(_safe_int(timeout_seconds, 6)), 15.0))
    res = _run_readonly_script_impl(
        root,
        code,
        inputs=inputs if isinstance(inputs, dict) else None,
        timeout_s=clamped_timeout,
    )
    dur_ms = int(res.get("elapsed_ms") or 0)
    host_calls = int(res.get("host_calls") or 0)
    if not res.get("ok"):
        err = str(res.get("error") or "沙箱脚本执行失败")
        stdout_part = str(res.get("stdout") or "").strip()
        record_activity(
            "run_readonly_script",
            str(root),
            f"失败（{host_calls} 次只读调用）：{err[:80]}",
            status="error",
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            project_hint=str(root),
            duration_ms=dur_ms,
        )
        extra = f"\n\n[已输出]\n{stdout_part}" if stdout_part else ""
        return f"错误：{err}{extra}"

    gate_sid = _scope_sid_for_path(sid, str(root), remember=True)
    for abs_fp, s_ln, e_ln in res.get("read_records") or []:
        try:
            record_file_read(gate_sid, Path(abs_fp), start_line=s_ln, end_line=e_ln)
        except Exception:
            pass
    record_activity(
        "run_readonly_script",
        str(root),
        f"完成 · {host_calls} 次只读调用 · {dur_ms}ms",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(root),
        duration_ms=dur_ms,
    )
    header = f"# 只读代码模式执行完成（根目录：`{root.name}` · 只读调用 {host_calls} 次 · {dur_ms}ms）"
    return f"{header}\n\n{res.get('output', '')}"


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def run_readonly_script(
    code: str,
    path: str = "",
    inputs: dict[str, Any] | None = None,
    timeout_seconds: int = 6,
    ctx: Context | None = None,
) -> str:
    """Isolated read-only Python Code Mode sandbox (powered by Rust pydantic-monty) for multi-step cross-file audits, diffs, and aggregations in ONE round-trip. No filesystem/network/env access; only whitelisted read-only host functions are exposed: `list_files(rel_path='', recursive=False, max_entries=200)`, `read_text(rel_path, start_line=1, end_line=0)`, `search_text(query, rel_path='', is_regex=False, file_glob='', max_results=60)`, `file_outline(rel_path)`, `codegraph(query, max_files=4)`."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_run_readonly_script_sync, code, path, inputs, timeout_seconds, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(
        sid,
        gate_sid=gate_sid,
        include_heartbeat=not is_err,
        output_bytes=0 if is_err else len(res.encode("utf-8", errors="ignore")),
    )


def _batch_search_files_sync(
    queries: list[Any],
    path: str,
    is_regex: bool,
    case_sensitive: bool,
    file_glob: str,
    max_results_per_query: int,
    sid: str,
    cname: str,
    context_lines: int = 0,
    mode: str = "matches",
) -> str:
    t0 = time.monotonic()
    if not isinstance(queries, list) or not queries:
        return "错误：queries 必须是非空列表（最多 8 条）。"

    default_ctx = max(0, min(_safe_int(context_lines, 0), 5))
    default_mode = str(mode or "matches").strip().lower()
    if default_mode not in {"matches", "files", "symbols"}:
        default_mode = "matches"
    specs: list[dict[str, Any]] = []
    for item in queries:
        if len(specs) >= _MAX_BATCH_SEARCH_QUERIES:
            break
        if isinstance(item, str):
            q = item.strip()
            if q:
                specs.append(
                    {
                        "query": q,
                        "path": path,
                        "is_regex": is_regex,
                        "case_sensitive": case_sensitive,
                        "file_glob": file_glob,
                        "context_lines": default_ctx,
                        "mode": default_mode,
                    }
                )
        elif isinstance(item, dict):
            q = str(item.get("query") or "").strip()
            if q:
                item_ctx = max(0, min(_safe_int(item.get("context_lines"), default_ctx), 5))
                item_mode = str(item.get("mode") or default_mode).strip().lower()
                if item_mode not in {"matches", "files", "symbols"}:
                    item_mode = default_mode
                specs.append(
                    {
                        "query": q,
                        "path": str(item.get("path") if item.get("path") is not None else path),
                        "is_regex": bool(item.get("is_regex", is_regex)),
                        "case_sensitive": bool(item.get("case_sensitive", case_sensitive)),
                        "file_glob": str(item.get("file_glob") if item.get("file_glob") is not None else file_glob),
                        "context_lines": item_ctx,
                        "mode": item_mode,
                    }
                )

    if not specs:
        return "错误：queries 中未包含有效关键词。"

    per_cap = max(1, min(_safe_int(max_results_per_query, 20), 50))
    per_query_bytes = max(6144, min(_MAX_SEARCH_OUTPUT_BYTES, _MAX_BATCH_SEARCH_BYTES // max(1, len(specs))))
    default_target = _resolve_path(path)

    def _run_one(spec: dict[str, Any]) -> tuple[str, str]:
        try:
            tgt = _resolve_path(spec["path"])
            item_mode = spec["mode"]
            if item_mode == "files":
                out = _search_files_only_body(
                    spec["query"],
                    tgt,
                    spec["is_regex"],
                    spec["case_sensitive"],
                    spec["file_glob"],
                    per_cap,
                )
            elif item_mode == "symbols":
                out = _search_and_read_sync(
                    spec["query"],
                    spec["path"],
                    spec["is_regex"],
                    spec["case_sensitive"],
                    spec["file_glob"],
                    min(per_cap, _MAX_SEARCH_AND_READ_SYMBOLS),
                    3000,
                    15,
                    sid,
                    cname,
                    record_activity_event=False,
                )
            else:
                out = _search_files_body(
                    spec["query"],
                    tgt,
                    spec["is_regex"],
                    spec["case_sensitive"],
                    spec["file_glob"],
                    per_cap,
                    context_lines=spec["context_lines"],
                    max_output_bytes=per_query_bytes,
                )
            return spec["query"], out
        except Exception as exc:
            return spec["query"], f"错误：子查询执行失败：{exc}"

    with ThreadPoolExecutor(max_workers=min(4, len(specs))) as pool:
        results = list(pool.map(_run_one, specs))

    parts: list[str] = [f"批量搜索完成（共 {len(specs)} 组查询）"]
    if len(queries) > _MAX_BATCH_SEARCH_QUERIES:
        parts.append(f"[提示：超过上限，仅执行前 {_MAX_BATCH_SEARCH_QUERIES} 组查询]")

    used_bytes = len(parts[0].encode("utf-8"))
    for idx, (q, text) in enumerate(results, start=1):
        block = f"\n--- [{idx}/{len(results)}] {q} ---\n{text}"
        b_len = len(block.encode("utf-8"))
        if used_bytes + b_len > _MAX_BATCH_SEARCH_BYTES and idx > 1:
            parts.append(f"\n[输出已达 48 KB 上限，后续 {len(results) - idx + 1} 组结果已省略，请缩小查询范围。]")
            break
        parts.append(block)
        used_bytes += b_len

    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    record_activity(
        "batch_search_files",
        str(default_target),
        f"{len(specs)} 组并发查询",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(default_target),
        duration_ms=dur_ms,
    )
    return "\n".join(parts)


async def batch_search_files(
    queries: list[str | dict[str, Any]],
    path: str = "",
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    max_results_per_query: int = 20,
    context_lines: int = 0,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into search_files(queries=...) in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(
        _batch_search_files_sync,
        queries,
        path,
        is_regex,
        case_sensitive,
        file_glob,
        max_results_per_query,
        sid,
        cname,
        context_lines,
    )
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


_MAX_SEARCH_AND_READ_SYMBOLS = 10
_MAX_SEARCH_AND_READ_BYTES = 32 * 1024


def _search_and_read_sync(
    query: str,
    path: str = "",
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    max_symbols: int = 5,
    max_chars_per_symbol: int = 4000,
    fallback_window: int = 20,
    sid: str = "",
    cname: str = "",
    record_activity_event: bool = True,
) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)

    def _log_act(*args, **kwargs):
        if record_activity_event:
            record_activity(*args, **kwargs)

    if not query:
        err = "错误：query 不能为空。"
        _log_act(
            "search_and_read",
            str(target),
            "关键词为空",
            category="read",
            detail=err,
            status="error",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )
        return err

    if not target.exists():
        err = f"错误：路径不存在：{target}"
        _log_act(
            "search_and_read",
            str(target),
            "路径不存在",
            category="read",
            detail=err,
            status="error",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )
        return err

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if is_regex else re.escape(query), flags)
    except re.error as exc:
        err = f"错误：正则表达式无效：{exc}"
        _log_act(
            "search_and_read",
            str(target),
            "正则无效",
            category="read",
            detail=err,
            status="error",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )
        return err

    eff_max_symbols = max(1, min(_safe_int(max_symbols, 5), _MAX_SEARCH_AND_READ_SYMBOLS))
    eff_max_chars = max(500, min(_safe_int(max_chars_per_symbol, 4000), 8000))
    eff_window = max(5, min(_safe_int(fallback_window, 20), 60))
    raw_hit_cap = eff_max_symbols * 12

    if target.is_file():
        try:
            if target.stat().st_size > MAX_SEARCH_FILE_BYTES:
                err = f"错误：文件超过搜索体积上限（{_human_size(MAX_SEARCH_FILE_BYTES)}）：{target}"
                _log_act(
                    "search_and_read",
                    str(target),
                    "文件超限",
                    category="read",
                    detail=err,
                    status="error",
                    print_to_terminal=False,
                    session_id=sid,
                    client_name=cname,
                    duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
                )
                return err
        except OSError as exc:
            return f"错误：读取文件信息失败：{exc}"

    def _iter_candidate_files():
        if target.is_file():
            if not is_protected_secret_file(target):
                yield target
            return
        for root_str, dirnames, filenames in os.walk(target):
            root_path = Path(root_str)
            dirnames[:] = sorted(
                d for d in dirnames if not _should_skip_dir(root_path / d, target)
            )
            for fname in sorted(filenames):
                if fname.startswith("._") or fname == ".DS_Store":
                    continue
                if file_glob and not fnmatch.fnmatch(fname, file_glob):
                    continue
                fpath = root_path / fname
                if is_protected_secret_file(fpath):
                    continue
                try:
                    if fpath.stat().st_size > MAX_SEARCH_FILE_BYTES:
                        continue
                except OSError:
                    continue
                yield fpath

    # Phase 1: Collect matching line numbers grouped by file
    file_hits: list[tuple[Path, list[int]]] = []
    total_raw_hits = 0
    raw_cap_reached = False
    max_search_line_chars = 8192
    for fpath in _iter_candidate_files():
        if total_raw_hits >= raw_hit_cap:
            raw_cap_reached = True
            break
        try:
            with fpath.open("rb") as fb:
                if _is_binary_bytes(fb.read(4096)):
                    continue
            hit_lines: list[int] = []
            with fpath.open("r", encoding="utf-8", errors="replace") as ft:
                idx = 0
                while True:
                    raw_line = ft.readline(max_search_line_chars)
                    if not raw_line:
                        break
                    idx += 1
                    if not (raw_line.endswith("\n") or raw_line.endswith("\r")):
                        while True:
                            extra = ft.readline(65536)
                            if not extra or extra.endswith("\n") or extra.endswith("\r"):
                                break
                    line = raw_line.rstrip("\r\n")
                    if pattern.search(line):
                        hit_lines.append(idx)
                        total_raw_hits += 1
                        if total_raw_hits >= raw_hit_cap:
                            raw_cap_reached = True
                            break
            if hit_lines:
                file_hits.append((fpath, hit_lines))
        except OSError:
            continue

    if not file_hits:
        res = f"未找到匹配内容：{query}（目录：{target}）"
        _log_act(
            "search_and_read",
            str(target),
            f"未命中：{query[:60]}",
            category="read",
            status="ok",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
        )
        return res

    # Phase 2: Map hit lines to innermost enclosing AST/outline symbols (or non-overlapping fallback windows)
    blocks: list[dict[str, Any]] = []
    total_unique_blocks = 0
    is_target_dir = target.is_dir()

    for fpath, hit_lines in file_hits:
        try:
            raw_source = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = raw_source.splitlines()
        total_lines = len(lines)
        if total_lines == 0:
            continue

        display_path = str(fpath)
        if is_target_dir:
            try:
                display_path = str(fpath.relative_to(target))
            except ValueError:
                pass

        _lang, symbols, _sym_total = extract_outline(fpath, raw_source, max_symbols=500)
        sym_groups: dict[tuple[int, int], dict[str, Any]] = {}
        fallback_hits: list[int] = []

        for hline in hit_lines:
            enclosing = None
            for sym in symbols:
                if sym.start_line <= hline <= sym.end_line:
                    if enclosing is None:
                        enclosing = sym
                    else:
                        cur_span = sym.end_line - sym.start_line
                        best_span = enclosing.end_line - enclosing.start_line
                        if cur_span < best_span or (cur_span == best_span and sym.depth > enclosing.depth):
                            enclosing = sym
            if enclosing is not None:
                key = (enclosing.start_line, enclosing.end_line)
                grp = sym_groups.get(key)
                if grp is None:
                    sym_groups[key] = {
                        "path": display_path,
                        "abs_path": str(fpath),
                        "title": f"{enclosing.kind} {enclosing.name}",
                        "start_line": enclosing.start_line,
                        "end_line": min(total_lines, enclosing.end_line),
                        "hit_lines": [hline],
                        "lines": lines,
                    }
                else:
                    grp["hit_lines"].append(hline)
            else:
                fallback_hits.append(hline)

        # Merge overlapping fallback windows and clamp away intervals already covered by sym_groups
        sym_intervals = sorted((g["start_line"], g["end_line"]) for g in sym_groups.values())
        merged_fallbacks: list[dict[str, Any]] = []
        for hline in sorted(fallback_hits):
            w_start = max(1, hline - eff_window)
            w_end = min(total_lines, hline + eff_window)
            for s_s, s_e in sym_intervals:
                if s_e < hline and s_e >= w_start:
                    w_start = max(w_start, s_e + 1)
                if s_s > hline and s_s <= w_end:
                    w_end = min(w_end, s_s - 1)
            w_start = min(w_start, hline)
            w_end = max(w_end, hline)
            if merged_fallbacks and w_start <= merged_fallbacks[-1]["end_line"] + 1:
                merged_fallbacks[-1]["end_line"] = max(merged_fallbacks[-1]["end_line"], w_end)
                merged_fallbacks[-1]["hit_lines"].append(hline)
            else:
                merged_fallbacks.append(
                    {
                        "path": display_path,
                        "abs_path": str(fpath),
                        "title": "",
                        "start_line": w_start,
                        "end_line": w_end,
                        "hit_lines": [hline],
                        "lines": lines,
                    }
                )
        for fb in merged_fallbacks:
            fb["title"] = f"上下文窗口（第 {fb['start_line']}-{fb['end_line']} 行）"

        file_blocks = list(sym_groups.values()) + merged_fallbacks
        file_blocks.sort(key=lambda b: b["hit_lines"][0])
        for blk in file_blocks:
            total_unique_blocks += 1
            if len(blocks) < eff_max_symbols:
                blocks.append(blk)

    # Phase 3: Render blocks with line numbers, hit markers ('>'), per-line cap, hit-centered fallback, and 32KB total cap
    max_line_chars = max(120, min(1000, eff_max_chars - 64))
    section_parts: list[str] = []
    used_bytes = 256  # reserve bytes for header
    omitted_by_budget = 0

    def _fmt_row(ln_no: int, raw_text: str, hit_set: set[int]) -> str:
        marker = ">" if ln_no in hit_set else "|"
        text = redact_secrets(raw_text)
        if len(text) > max_line_chars:
            text = text[:max_line_chars] + "..."
        return f"{ln_no:5d} {marker} {text}"

    for idx, blk in enumerate(blocks, start=1):
        hit_set = set(blk["hit_lines"])
        s_ln = blk["start_line"]
        e_ln = blk["end_line"]
        first_hit = min(blk["hit_lines"])
        hits_str = ", ".join(str(x) for x in blk["hit_lines"][:12])
        if len(blk["hit_lines"]) > 12:
            hits_str += f" 等 {len(blk['hit_lines'])} 处"
        header = f"\n### [{idx}] {blk['path']} · {blk['title']}（L{s_ln}-L{e_ln}，命中行：{hits_str}）"

        # Check if rendering sequentially from s_ln would cut off first_hit
        rendered_lines: list[str] = []
        char_count = 0
        truncated_block = False
        reached_first_hit = False
        for ln_no in range(s_ln, e_ln + 1):
            row = _fmt_row(ln_no, blk["lines"][ln_no - 1], hit_set)
            if char_count + len(row) + 1 > eff_max_chars and rendered_lines:
                truncated_block = True
                break
            rendered_lines.append(row)
            char_count += len(row) + 1
            if ln_no >= first_hit:
                reached_first_hit = True

        # If first_hit was cut off in a huge symbol, show signature + window centered on first_hit
        if truncated_block and not reached_first_hit:
            rendered_lines = []
            char_count = 0
            sig_end = min(s_ln + 2, first_hit - 1)
            for ln_no in range(s_ln, sig_end + 1):
                row = _fmt_row(ln_no, blk["lines"][ln_no - 1], hit_set)
                rendered_lines.append(row)
                char_count += len(row) + 1
            win_start = max(sig_end + 1, first_hit - 8)
            if win_start > sig_end + 1:
                rendered_lines.append(f"      ... [省略 L{sig_end + 1}-L{win_start - 1} 以聚焦命中行] ...")
            for ln_no in range(win_start, e_ln + 1):
                row = _fmt_row(ln_no, blk["lines"][ln_no - 1], hit_set)
                if char_count + len(row) + 1 > eff_max_chars and ln_no > first_hit:
                    break
                rendered_lines.append(row)
                char_count += len(row) + 1

        if truncated_block:
            rendered_lines.append(
                f"      ... [已达单块 {eff_max_chars} 字符上限，完整范围 L{s_ln}-L{e_ln} 可用 read_file 查看]"
            )

        section = header + "\n" + "\n".join(rendered_lines)
        sec_bytes = len(section.encode("utf-8"))
        if used_bytes + sec_bytes > _MAX_SEARCH_AND_READ_BYTES:
            if idx == 1:
                # Clip block 1 cleanly to stay strictly within _MAX_SEARCH_AND_READ_BYTES
                avail = max(512, _MAX_SEARCH_AND_READ_BYTES - used_bytes - 128)
                clipped = section.encode("utf-8")[:avail].decode("utf-8", errors="ignore")
                section_parts.append(clipped + "\n      ... [已达总输出字节上限]")
                omitted_by_budget = len(blocks) - 1
                break
            omitted_by_budget = len(blocks) - idx + 1
            break
        section_parts.append(section)
        used_bytes += sec_bytes

    shown_count = len(section_parts)
    header_line = (
        f"搜索并直读：{query}（目录：{target}，展示 {shown_count}/{total_unique_blocks} 个去重代码块，"
        f"命中 {total_raw_hits}{'＋' if raw_cap_reached else ''} 处）"
    )
    out_parts: list[str] = [header_line, *section_parts]

    if omitted_by_budget > 0:
        out_parts.append(
            f"\n[总输出已达 {_human_size(_MAX_SEARCH_AND_READ_BYTES)} 上限，另有 {omitted_by_budget} 个块已省略；可缩小 path/file_glob 或调低 max_chars_per_symbol]"
        )
    elif total_unique_blocks > shown_count:
        out_parts.append(
            f"\n[另有 {total_unique_blocks - shown_count} 个匹配代码块未展开；可调大 max_symbols（上限 {_MAX_SEARCH_AND_READ_SYMBOLS}）或缩小范围]"
        )

    res = "\n".join(out_parts)
    _log_act(
        "search_and_read",
        str(target),
        f"关键词：{query[:50]}（{shown_count} 块 / {total_raw_hits} 命中）",
        category="read",
        status="ok",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
    )
    return res


async def search_and_read(
    query: str,
    path: str = "",
    is_regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "",
    max_symbols: int = 5,
    max_chars_per_symbol: int = 4000,
    fallback_window: int = 20,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into search_files(mode='symbols') in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(
        _search_and_read_sync,
        query,
        path,
        is_regex,
        case_sensitive,
        file_glob,
        max_symbols,
        max_chars_per_symbol,
        fallback_window,
        sid,
        cname,
    )
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if (not is_err and str(path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _allocate_water_filling_budgets(estimates: list[int], total_budget: int, min_slot: int = 1024) -> list[int]:
    """Allocate `total_budget` across items via water-filling so small files don't waste quota."""
    n = len(estimates)
    if n == 0:
        return []
    allocs = [0] * n
    order = sorted(range(n), key=lambda i: estimates[i])
    remaining = max(0, total_budget)
    for pos, idx in enumerate(order):
        left = n - pos
        fair = remaining // left if left > 0 else 0
        need = max(min_slot, estimates[idx])
        if need <= fair:
            alloc = need
        else:
            alloc = min(remaining, max(256, fair))
        allocs[idx] = alloc
        remaining = max(0, remaining - alloc)
    return allocs


def _batch_read_files_sync(
    files: list[Any],
    total_max_bytes: int,
    sid: str,
    cname: str,
    default_mode: str = "content",
    force: bool = False,
) -> str:
    t0 = time.monotonic()
    if not isinstance(files, list) or not files:
        return f"错误：files 必须是非空列表（最多 {_MAX_BATCH_READ_FILES} 个文件）。"

    specs: list[dict[str, Any]] = []
    for item in files:
        if len(specs) >= _MAX_BATCH_READ_FILES:
            break
        if isinstance(item, str):
            p = item.strip()
            if p:
                specs.append({"path": p, "start_line": 1, "end_line": None, "symbol": "", "mode": default_mode, "force": force})
        elif isinstance(item, dict):
            p = str(item.get("path") or "").strip()
            if p:
                raw_sl = _safe_int(item.get("start_line"), 1)
                sl = raw_sl if raw_sl != 0 else 1
                raw_el = item.get("end_line")
                el: int | None = None
                if raw_el is not None and not isinstance(raw_el, bool):
                    parsed_el = _safe_int(raw_el, 0)
                    if parsed_el >= 1:
                        el = max(sl, parsed_el) if sl > 0 else parsed_el
                sym = str(item.get("symbol") or "").strip()
                item_mode = str(item.get("mode") or default_mode).strip().lower()
                if item_mode not in {"content", "outline", "info"}:
                    item_mode = default_mode
                item_force = bool(item.get("force", force))
                specs.append({"path": p, "start_line": sl, "end_line": el, "symbol": sym, "mode": item_mode, "force": item_force})

    if not specs:
        return "错误：files 中未包含有效文件路径。"

    budget = max(4096, min(_safe_int(total_max_bytes, _DEFAULT_BATCH_READ_BYTES), _MAX_BATCH_READ_BYTES))
    parts: list[str] = [f"批量读取完成（共 {len(specs)} 个文件，总预算 {_human_size(budget)}，动态配额分配）"]
    if len(files) > _MAX_BATCH_READ_FILES:
        parts.append(f"[提示：超过上限，仅读取前 {_MAX_BATCH_READ_FILES} 个文件]")

    targets: list[Path] = [_resolve_path(spec["path"]) for spec in specs]
    estimates: list[int] = []
    for spec, tgt in zip(specs, targets):
        if spec["mode"] == "info":
            estimates.append(1024)
        elif spec["mode"] == "outline":
            estimates.append(min(budget, 4096))
        elif spec["symbol"]:
            estimates.append(min(budget, 12288))
        elif spec["end_line"] is not None:
            est_lines = max(1, spec["end_line"] - max(1, spec["start_line"]) + 1)
            estimates.append(min(budget, est_lines * 100 + 512))
        elif spec["start_line"] < 0:
            estimates.append(min(budget, abs(spec["start_line"]) * 100 + 512))
        else:
            try:
                fsize = tgt.stat().st_size if tgt.is_file() else 1024
                estimates.append(min(budget, int(fsize * 1.2) + 512))
            except OSError:
                estimates.append(1024)

    slot_budgets = _allocate_water_filling_budgets(estimates, budget)

    first_target: Path | None = targets[0] if targets else None
    remaining_budget = budget
    for idx, (spec, target, planned_slot) in enumerate(zip(specs, targets, slot_budgets), start=1):
        remaining_files = len(specs) - idx + 1
        if remaining_budget <= 0:
            parts.append(f"\n[已达本批总预算 {_human_size(budget)}，其余 {remaining_files} 个文件已省略。]")
            break
        future_reserved = sum(slot_budgets[idx:])
        max_this_slot = max(256, remaining_budget - future_reserved)
        slot_budget = min(remaining_budget, max(planned_slot, max_this_slot))
        pending_cache_meta: dict[str, Any] | None = None
        try:
            item_mode = spec["mode"]
            if item_mode == "info":
                body = _get_file_info_body(target)
            elif item_mode == "outline":
                body = _get_file_outline_body(target, max_symbols=120)
            else:
                sl, el = spec["start_line"], spec["end_line"]
                if spec["symbol"]:
                    s_lo, s_hi, sym_err = _resolve_symbol_range(target, spec["symbol"])
                    if sym_err:
                        body = sym_err
                    else:
                        body = _read_file_body(target, s_lo or 1, s_hi, slot_budget)
                        if _classify_result_status(body) == "ok":
                            record_file_read(_scope_sid_for_path(sid, target), target, s_lo or 1, s_hi or 0)
                            body += build_sibling_radar_hint(target, [spec["symbol"]])
                else:
                    dup_msg = (
                        check_duplicate_read(sid, target, sl, el, force=bool(spec.get("force")))
                        if (not spec.get("force") and sl >= 1)
                        else None
                    )
                    if dup_msg is not None:
                        body = dup_msg
                        record_file_read(_scope_sid_for_path(sid, target), target, sl, el or 0)
                    else:
                        read_meta: dict[str, Any] = {}
                        body = _read_file_body(target, sl, el, slot_budget, meta_out=read_meta)
                        if _classify_result_status(body) == "ok":
                            record_file_read(_scope_sid_for_path(sid, target), target, sl if sl > 0 else 1, el or 0)
                            if read_meta.get("last_shown"):
                                pending_cache_meta = read_meta
        except Exception as exc:
            body = f"错误：读取文件异常：{exc}"
        mode_tag = f" [{spec['mode']}]" if spec["mode"] != "content" else ""
        block = f"\n=== [{idx}/{len(specs)}] {spec['path']}{mode_tag} ===\n{body}"
        b_len = len(block.encode("utf-8"))
        hard_cap = min(slot_budget, remaining_budget)
        was_hard_capped = False
        if b_len > hard_cap:
            block = block.encode("utf-8")[:hard_cap].decode("utf-8", errors="ignore") + "\n... (单文件预算截断)"
            b_len = len(block.encode("utf-8"))
            was_hard_capped = True
        if pending_cache_meta is not None and not was_hard_capped:
            record_read_cache(
                sid,
                target,
                int(pending_cache_meta.get("start_line") or 1),
                int(pending_cache_meta["last_shown"]),
                reached_eof=bool(pending_cache_meta.get("reached_eof")),
                sha16=str(pending_cache_meta.get("sha16") or ""),
                mtime_ns=pending_cache_meta.get("mtime_ns"),
                size=pending_cache_meta.get("size"),
            )
        parts.append(block)
        remaining_budget = max(0, remaining_budget - b_len)

    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    record_activity(
        "batch_read_files",
        str(first_target or get_default_workspace()),
        f"批量读取 {len(specs)} 个文件" + (f" ({default_mode})" if default_mode != "content" else ""),
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hints=[str(t) for t in targets],
        duration_ms=dur_ms,
    )
    return "\n".join(parts)


async def batch_read_files(
    files: list[str | dict[str, Any]],
    total_max_bytes: int = 65536,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into read_file(files=...) in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_batch_read_files_sync, files, total_max_bytes, sid, cname)
    is_err = _is_tool_error_result(res)
    first_p = ""
    if not is_err and isinstance(files, list):
        for item in files:
            p = item.strip() if isinstance(item, str) else (str(item.get("path") or "").strip() if isinstance(item, dict) else "")
            if p:
                first_p = p
                break
    gate_sid = _scope_sid_for_path(sid, first_p, remember=False) if first_p else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


_HUNK_LINE_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def _extract_diff_line_span(diff_lines: list[str]) -> tuple[int | None, int | None]:
    """从 unified diff hunk 头提取原始文件中受影响的起止行号区间。"""
    min_start: int | None = None
    max_end: int | None = None
    for ln in diff_lines:
        m = _HUNK_LINE_RE.match(ln)
        if not m:
            continue
        s = max(1, int(m.group(1)))
        cnt = int(m.group(2)) if m.group(2) is not None else 1
        e = s + max(1, cnt) - 1
        min_start = s if min_start is None else min(min_start, s)
        max_end = e if max_end is None else max(max_end, e)
    return min_start, max_end


def _needs_external_syntax_subprocess(target: Path) -> bool:
    if target.suffix.lower() in {".js", ".mjs", ".cjs"}:
        return True
    return bool(str(os.environ.get("MCP_AUTO_VERIFY_CMD", "") or "").strip())


def _write_file_sync(path: str, content: str, overwrite: bool, sid: str, cname: str) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    perm_err = _check_permission("write_file", str(target), required="edit", sid=sid, cname=cname)
    if perm_err:
        return perm_err
    if is_protected_write_path(target):
        return f"安全拦截：禁止写入系统目录：{target}"
    if is_protected_secret_file(target):
        return f"安全拦截：禁止修改或覆盖隔离密钥文件：{target}"
    if target.exists() and target.is_dir():
        return f"错误：目标是一个目录，无法写入文件：{target}"
    if target.is_file() and not overwrite:
        return f"错误：文件已存在且 overwrite=False：{target}"

    # 外部语法校验（node --check / MCP_AUTO_VERIFY_CMD）在获取文件锁前执行，避免持锁阻塞并发读写
    syn_ok, syn_err = run_pre_write_syntax_gate(target, content)
    if not syn_ok:
        return syn_err

    can_snapshot = False
    old_content = ""
    old_raw_bytes: bytes | None = None
    with _get_file_lock(target):
        if is_protected_write_path(target):
            return f"安全拦截：禁止写入系统目录：{target}"
        if is_protected_secret_file(target):
            return f"安全拦截：禁止修改或覆盖隔离密钥文件：{target}"
        existed = target.is_file()
        if existed and not overwrite:
            return f"错误：文件已存在且 overwrite=False：{target}"
        if existed:
            try:
                fsize = target.stat().st_size
                if fsize <= MAX_ROLLBACK_BYTES:
                    raw_b = target.read_bytes()
                    if len(raw_b) <= MAX_ROLLBACK_BYTES:
                        old_raw_bytes = raw_b
                        old_content = raw_b.decode("utf-8", errors="replace")
                        can_snapshot = True
                elif fsize <= 8 * 1024 * 1024:
                    old_content = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                old_content = ""
                old_raw_bytes = None
        else:
            can_snapshot = True

        if has_new_redacted_placeholder(content, old_content if existed else ""):
            return REDACTED_WRITE_ERROR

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
            added_cnt, removed_cnt = count_unified_diff_lines(diff_lines)
            est_changed = max(added_cnt, removed_cnt)
            e_start, e_end = _extract_diff_line_span(diff_lines)
        else:
            diff_lines = []
            added_cnt, removed_cnt = len(content.splitlines()), 0
            est_changed = added_cnt
            e_start, e_end = None, None

        gate_sid = _scope_sid_for_path(sid, target, remember=False)
        gate_ok, gate_msg = check_before_write(
            gate_sid,
            [{
                "path": target,
                "existed": existed,
                "changed_lines": est_changed,
                "edit_start_line": e_start,
                "edit_end_line": e_end,
            }],
        )
        if not gate_ok:
            return gate_msg

        try:
            _atomic_write_text(target, content, exclusive=not overwrite)
            invalidate_read_cache([target])
        except FileExistsError:
            return f"错误：文件已存在且 overwrite=False：{target}"
        except OSError as exc:
            return f"错误：写入文件失败 {target}：{exc}"

        line_count = len(content.splitlines())
        content_bytes = content.encode("utf-8")
        byte_count = len(content_bytes)
        if existed:
            detail = "\n".join(diff_lines[:200])
            if len(diff_lines) > 200:
                detail += "\n... (diff 已截断)"
            summary = f"覆盖写入，共 {line_count} 行（+{added_cnt} / -{removed_cnt}）"
        else:
            preview_lines = content.splitlines()[:120]
            detail = "\n".join(f"+{ln}" for ln in preview_lines)
            if line_count > 120:
                detail += "\n... (新文件内容预览已截断)"
            summary = f"新建文件，共 {line_count} 行"

        try:
            snap_target = str(target.resolve())
        except OSError:
            snap_target = str(target)
        after_sha = hashlib.sha256(content_bytes).hexdigest()
        rollback_snap = (
            {
                "target_path": snap_target,
                "before_existed": existed,
                "before_bytes": old_raw_bytes if existed else None,
                "after_sha256": after_sha,
            }
            if can_snapshot
            else None
        )
        record_checkpoint_file(
            session_id=sid,
            client_name=cname,
            tool="write_file",
            target_path=snap_target,
            before_existed=existed,
            before_bytes=old_raw_bytes if existed else None,
            after_bytes=content_bytes,
            after_sha256=after_sha,
            added=added_cnt,
            removed=removed_cnt,
        )
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "write_file",
            str(target),
            summary,
            category="mutation",
            detail=detail,
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
            rollback_snapshot=rollback_snap,
        )
    hook_msg = run_post_edit_hooks(target, content, sid)
    thrash_msg = record_file_mutated(gate_sid, [target], mark_as_read=True)
    _remember_gate_scope(sid, gate_sid)
    return f"已写入文件：{target}（{line_count} 行，{_human_size(byte_count)}，sha256:{after_sha[:16]}）{gate_msg}{hook_msg}{thrash_msg}"


@mcp.tool(annotations=EDIT_ANNOTATIONS)
async def write_file(path: str, content: str, overwrite: bool = True, ctx: Context | None = None) -> str:
    """Create or overwrite a text file. Automatically creates parent directories."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_write_file_sync, path, content, overwrite, sid, cname)
    if _is_tool_error_result(res):
        return res + _collect_bg_job_notifications(sid, include_heartbeat=False)
    gate_sid = _scope_sid_for_path(sid, path, remember=False) if str(path or "").strip() else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid)


def _find_closest_match_hint(content: str, old_text: str) -> str:
    """Return a concise redacted line-number snippet near the closest matching line when old_text fails."""
    old_lines = [ln.strip() for ln in old_text.splitlines() if ln.strip()]
    if not old_lines:
        return ""
    anchor = old_lines[0]
    lines = content.splitlines()
    if not lines or len(lines) > 5000:
        return ""
    best_idx = -1
    best_score = 0.0
    for i, raw_ln in enumerate(lines):
        s = raw_ln.strip()
        if not s:
            continue
        if s == anchor:
            best_idx = i
            best_score = 1.0
            break
        if anchor in s or (len(s) >= 8 and s in anchor):
            score = 0.85
        else:
            score = difflib.SequenceMatcher(None, anchor[:120], s[:120]).ratio()
        if score > best_score:
            best_score = score
            best_idx = i
    if best_idx < 0 or best_score < 0.55:
        return ""
    lo = max(0, best_idx - 1)
    hi = min(len(lines), best_idx + 3)
    snippet = "\n".join(f"  {n + 1:5d} | {lines[n][:160]}" for n in range(lo, hi))
    return f"\n最接近位置（第 {best_idx + 1} 行附近）：\n{redact_secrets(snippet)}"


def _parse_optional_pos_int(raw: Any, field_name: str, item_prefix: str = "") -> tuple[int | None, str]:
    if raw is None:
        return None, ""
    if isinstance(raw, bool):
        return None, f"错误：{item_prefix}{field_name} 必须是正整数。"
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None, f"错误：{item_prefix}{field_name} 必须是正整数。"
    if val < 1:
        return None, f"错误：{item_prefix}{field_name} 必须 >= 1（当前为 {val}）。"
    return val, ""


def _apply_targeted_edit(
    original: str,
    old_text: str,
    new_text: str,
    *,
    replace_all: bool = False,
    expected_replacements: int | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    target_label: str = "",
    batch_prefix: str = "",
) -> tuple[str | None, int, str]:
    """在全文件或指定行号范围内执行精确替换，并在命中数与预期不符时直接拒绝。"""
    if start_line is not None and start_line < 1:
        return None, 0, f"错误：{batch_prefix}start_line 必须 >= 1（当前为 {start_line}）。"
    if end_line is not None and end_line < 1:
        return None, 0, f"错误：{batch_prefix}end_line 必须 >= 1（当前为 {end_line}）。"
    if start_line is not None and end_line is not None and end_line < start_line:
        return None, 0, f"错误：{batch_prefix}end_line（{end_line}）不能小于 start_line（{start_line}）。"
    if expected_replacements is not None and expected_replacements < 1:
        return None, 0, f"错误：{batch_prefix}expected_replacements 必须 >= 1（当前为 {expected_replacements}）。"

    prefix = ""
    suffix = ""
    scope_desc = f"在 {target_label} 中"
    if start_line is not None or end_line is not None:
        raw_lines = original.splitlines(keepends=True)
        total_lines = len(raw_lines)
        lo_line = start_line or 1
        hi_line = end_line if end_line is not None else total_lines
        if total_lines == 0 or lo_line > total_lines:
            return (
                None,
                0,
                f"错误：{batch_prefix}{target_label} 共 {total_lines} 行，指定的起始行 {lo_line} 超出范围。",
            )
        lo_idx = lo_line - 1
        hi_idx = min(total_lines, hi_line)
        prefix = "".join(raw_lines[:lo_idx])
        region = "".join(raw_lines[lo_idx:hi_idx])
        suffix = "".join(raw_lines[hi_idx:])
        scope_desc = f"在 {target_label} 第 {lo_line}-{hi_idx} 行范围内"
    else:
        region = original

    occurrences = region.count(old_text)
    if expected_replacements is not None:
        if occurrences != expected_replacements:
            hint = _find_closest_match_hint(region, old_text) if occurrences == 0 else ""
            return (
                None,
                0,
                f"错误：{batch_prefix}{scope_desc}找到 {occurrences} 处匹配，"
                f"与 expected_replacements={expected_replacements} 不符，已拒绝修改。{hint}",
            )
        updated_region = region.replace(old_text, new_text)
        return prefix + updated_region + suffix, occurrences, ""

    if occurrences == 0:
        hint = _find_closest_match_hint(region, old_text)
        return (
            None,
            0,
            f"错误：{batch_prefix}{scope_desc}未找到完全匹配的 old_text。请先用 read_file 确认精确内容和缩进。{hint}",
        )
    if occurrences > 1 and not replace_all:
        return (
            None,
            0,
            f"错误：{batch_prefix}{scope_desc}找到 {occurrences} 处匹配。"
            "请提供更多上下文使 old_text 唯一，或设置 replace_all=True / expected_replacements / 行号范围。",
        )

    updated_region = region.replace(old_text, new_text) if replace_all else region.replace(old_text, new_text, 1)
    replaced_count = occurrences if replace_all else 1
    return prefix + updated_region + suffix, replaced_count, ""


def _edit_file_sync(
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool,
    sid: str,
    cname: str,
    expected_replacements: int | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    expected_sha256: str = "",
    symbol: str = "",
) -> str:
    t0 = time.monotonic()
    target = _resolve_path(path)
    perm_err = _check_permission("edit_file", str(target), required="edit", sid=sid, cname=cname)
    if perm_err:
        return perm_err
    if is_protected_write_path(target):
        return f"安全拦截：禁止修改系统目录：{target}"
    if is_protected_secret_file(target):
        return f"安全拦截：禁止修改隔离密钥文件：{target}"
    sym_clean = str(symbol or "").strip()
    if sym_clean and (start_line is not None or end_line is not None):
        return "错误：symbol 与 start_line/end_line 不能同时指定，请二选一。"
    if not old_text and not sym_clean:
        return "错误：old_text 不能为空（或指定 symbol 替换整个符号）。"
    exp_sha, sha_err = _normalize_expected_sha256(expected_sha256)
    if sha_err:
        return sha_err
    orig_raw_bytes: bytes | None = None
    with _get_file_lock(target):
        if not target.is_file():
            return f"错误：文件不存在：{target}"
        try:
            raw_b = target.read_bytes()
            if b"\x00" in raw_b or _is_binary_bytes(raw_b[:4096]):
                return f"错误：检测到二进制文件，禁止使用 edit_file 修改：{target}"
            cas_err = _verify_expected_sha256(raw_b, exp_sha, target)
            if cas_err:
                return cas_err
            if len(raw_b) <= MAX_ROLLBACK_BYTES:
                orig_raw_bytes = raw_b
            try:
                original = raw_b.decode("utf-8")
            except UnicodeDecodeError as exc:
                return f"错误：文件 {target} 不是有效的 UTF-8 编码，已拒绝修改以防损坏文件：{exc}"
        except OSError as exc:
            return f"错误：读取文件失败 {target}：{exc}"

        eff_start_line = start_line
        eff_end_line = end_line
        eff_old_text = old_text
        if sym_clean:
            s_lo, s_hi, sym_err = _resolve_symbol_range(target, sym_clean, source=original, strict=True)
            if sym_err or s_lo is None or s_hi is None:
                return sym_err or f"错误：无法解析符号 `{sym_clean}`。"
            eff_start_line = s_lo
            eff_end_line = s_hi
            if not eff_old_text:
                orig_lines = original.splitlines(keepends=True)
                sym_slice = "".join(orig_lines[s_lo - 1 : s_hi])
                if new_text and sym_slice.endswith("\r\n") and not new_text.endswith("\n"):
                    eff_old_text = sym_slice[:-2]
                elif new_text and sym_slice.endswith("\n") and not new_text.endswith("\n"):
                    eff_old_text = sym_slice[:-1]
                else:
                    eff_old_text = sym_slice

        updated, replaced_count, edit_err = _apply_targeted_edit(
            original,
            eff_old_text,
            new_text,
            replace_all=replace_all,
            expected_replacements=expected_replacements,
            start_line=eff_start_line,
            end_line=eff_end_line,
            target_label=str(target),
        )
        if edit_err or updated is None:
            return edit_err

        if has_new_redacted_placeholder(new_text, eff_old_text) or has_new_redacted_placeholder(updated, original):
            return REDACTED_WRITE_ERROR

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
        added_cnt, removed_cnt = count_unified_diff_lines(diff_lines)
        est_changed = max(added_cnt, removed_cnt)
        e_start, e_end = _extract_diff_line_span(diff_lines)
        gate_sid = _scope_sid_for_path(sid, target, remember=False)
        gate_ok, gate_msg = check_before_write(
            gate_sid,
            [{
                "path": target,
                "existed": True,
                "changed_lines": est_changed,
                "edit_start_line": e_start,
                "edit_end_line": e_end,
            }],
        )
        if not gate_ok:
            return gate_msg

        need_ext_syn = _needs_external_syntax_subprocess(target)
        if not need_ext_syn:
            syn_ok, syn_err = run_pre_write_syntax_gate(target, updated)
            if not syn_ok:
                return syn_err

        pre_write_sha = hashlib.sha256(raw_b).hexdigest()

    if need_ext_syn:
        syn_ok, syn_err = run_pre_write_syntax_gate(target, updated)
        if not syn_ok:
            return syn_err

    with _get_file_lock(target):
        if need_ext_syn:
            try:
                cur_b = target.read_bytes()
            except OSError as exc:
                return f"错误：重新校验文件失败 {target}：{exc}"
            if hashlib.sha256(cur_b).hexdigest() != pre_write_sha:
                return f"错误：并发冲突，文件 {target} 在语法校验期间已被外部修改，请重新读取后重试。"

        try:
            _atomic_write_text(target, updated, exclusive=False)
            invalidate_read_cache([target])
        except OSError as exc:
            return f"错误：保存修改失败 {target}：{exc}"

        diff_text = "\n".join(diff_lines[:80])
        if len(diff_lines) > 80:
            diff_text += "\n... (diff 已截断)"
        try:
            sym_summary = summarize_diff_symbols(target, original, updated, diff_lines)
        except Exception:
            sym_summary = ""
        full_diff = "\n".join(diff_lines[:200])
        if len(diff_lines) > 200:
            full_diff += "\n... (diff 已截断)"
        try:
            snap_target = str(target.resolve())
        except OSError:
            snap_target = str(target)
        updated_bytes = updated.encode("utf-8")
        after_sha = hashlib.sha256(updated_bytes).hexdigest()
        rollback_snap = (
            {
                "target_path": snap_target,
                "before_existed": True,
                "before_bytes": orig_raw_bytes,
                "after_sha256": after_sha,
            }
            if orig_raw_bytes is not None
            else None
        )
        record_checkpoint_file(
            session_id=sid,
            client_name=cname,
            tool="edit_file",
            target_path=snap_target,
            before_existed=True,
            before_bytes=orig_raw_bytes,
            after_bytes=updated_bytes,
            after_sha256=after_sha,
            added=added_cnt,
            removed=removed_cnt,
        )
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "edit_file",
            str(target),
            f"替换 {replaced_count} 处，+{added_cnt} / -{removed_cnt} 行",
            category="mutation",
            detail=full_diff,
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
            rollback_snapshot=rollback_snap,
        )
    hook_msg = run_post_edit_hooks(target, updated, sid)
    thrash_msg = record_file_mutated(gate_sid, [target])
    _remember_gate_scope(sid, gate_sid)
    radar_msg = build_sibling_radar_hint(target, extract_changed_symbols_from_diff(diff_lines))
    summary_block = f"\n{redact_secrets(sym_summary)}" if sym_summary else ""
    return (
        f"已修改文件：{target}（替换 {replaced_count} 处，sha256:{after_sha[:16]}）"
        f"{summary_block}\n```diff\n{redact_secrets(diff_text)}\n```{gate_msg}{hook_msg}{radar_msg}{thrash_msg}"
    )


@mcp.tool(annotations=COMMAND_ANNOTATIONS)
async def edit_file(
    path: str = "",
    old_text: str = "",
    new_text: str = "",
    replace_all: bool = False,
    expected_replacements: int | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    symbol: str = "",
    expected_sha256: str = "",
    edits: list[dict[str, Any]] | None = None,
    verify_command: str = "",
    verify_cwd: str = "",
    rollback_on_verify_fail: bool = False,
    ctx: Context | None = None,
) -> str:
    """Atomically edit 1 file or up to 16 places (`edits`), with optional `symbol`, `expected_sha256`, `verify_command`, and `rollback_on_verify_fail=True`.
    - Single: `path`, `old_text`, `new_text` (+ optional `symbol` e.g. `Class.method` for scoped or whole-symbol edit, `replace_all`, `expected_replacements`, `start_line`, `end_line`, `expected_sha256`).
    - Batch (up to 16): `edits=[{path?, symbol?, old_text?, new_text, ...}]` (top-level `path` acts as default).
    """
    sid, cname = _extract_session_info(ctx)
    has_edits = edits is not None
    cmd_clean = str(verify_command or "").strip()
    has_top_exp_sha = expected_sha256 is not None and expected_sha256 != ""
    top_exp_sha_raw = expected_sha256.strip() if isinstance(expected_sha256, str) else expected_sha256
    if isinstance(top_exp_sha_raw, str) and not top_exp_sha_raw:
        has_top_exp_sha = False

    normalized_edits: list[dict[str, Any]] | None = None
    if has_edits:
        if not isinstance(edits, list) or not edits:
            return "错误：edits 必须是非空数组，每项包含 old_text、new_text（及 path，或由顶层 path 提供默认路径）。" + _collect_bg_job_notifications(sid, include_heartbeat=False)
        default_p = str(path or "").strip()
        normalized_edits = []
        distinct_paths: set[str] = set()
        for item in edits:
            if isinstance(item, dict):
                copied = dict(item)
                if not str(copied.get("path") or "").strip() and default_p:
                    copied["path"] = default_p
                eff_p = str(copied.get("path") or "").strip()
                if eff_p:
                    try:
                        distinct_paths.add(os.path.normcase(str(_resolve_path(eff_p).resolve())))
                    except OSError:
                        distinct_paths.add(os.path.normcase(str(_resolve_path(eff_p))))
                normalized_edits.append(copied)
            else:
                normalized_edits.append(item)
        if has_top_exp_sha:
            if len(distinct_paths) > 1:
                return (
                    "错误：批量修改涉及多个文件时，请在各自 edit 项中指定 expected_sha256，而非顶层 expected_sha256 参数。"
                    + _collect_bg_job_notifications(sid, include_heartbeat=False)
                )
            for item in normalized_edits:
                if isinstance(item, dict) and item.get("expected_sha256") in (None, ""):
                    item["expected_sha256"] = top_exp_sha_raw
    elif cmd_clean:
        sym_clean = str(symbol or "").strip()
        if not str(path or "").strip() or (not old_text and not sym_clean):
            return "错误：使用 verify_command 时必须提供 `edits` 或单文件 `path` + `old_text`/`symbol`。" + _collect_bg_job_notifications(sid, include_heartbeat=False)
        single_item: dict[str, Any] = {
            "path": path,
            "old_text": old_text,
            "new_text": new_text,
            "replace_all": replace_all,
        }
        if sym_clean:
            single_item["symbol"] = sym_clean
        if expected_replacements is not None:
            single_item["expected_replacements"] = expected_replacements
        if start_line is not None:
            single_item["start_line"] = start_line
        if end_line is not None:
            single_item["end_line"] = end_line
        if has_top_exp_sha:
            single_item["expected_sha256"] = top_exp_sha_raw
        normalized_edits = [single_item]

    if cmd_clean:
        assert normalized_edits is not None
        eff_verify_cwd = str(verify_cwd or "").strip()
        if not eff_verify_cwd:
            first_p = str(normalized_edits[0].get("path") or "").strip() if isinstance(normalized_edits[0], dict) else ""
            if first_p:
                resolved_first = _resolve_path(first_p)
                parent_dir = resolved_first.parent if resolved_first.parent.is_dir() else get_default_workspace()
                eff_verify_cwd = str(parent_dir)
        return await batch_edit_and_verify(
            edits=normalized_edits,
            verify_command=cmd_clean,
            verify_cwd=eff_verify_cwd,
            verify_timeout_seconds=60,
            verify_output_mode="digest",
            rollback_on_verify_fail=rollback_on_verify_fail,
            ctx=ctx,
        )

    if normalized_edits is not None:
        res = await asyncio.to_thread(_batch_edit_files_sync, normalized_edits, sid, cname)
        if _is_tool_error_result(res):
            return res + _collect_bg_job_notifications(sid, include_heartbeat=False)
        first_p = ""
        for item in normalized_edits:
            if isinstance(item, dict) and str(item.get("path") or "").strip():
                first_p = str(item.get("path") or "").strip()
                break
        gate_sid = _scope_sid_for_path(sid, first_p, remember=False) if first_p else ""
        return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid)

    if not str(path or "").strip():
        return f"错误：请提供 `path` + `old_text` + `new_text`（单处修改）或 `edits`（批量最多 {_MAX_BATCH_EDITS} 处修改）。" + _collect_bg_job_notifications(sid, include_heartbeat=False)

    res = await asyncio.to_thread(
        _edit_file_sync,
        path,
        old_text,
        new_text,
        replace_all,
        sid,
        cname,
        expected_replacements,
        start_line,
        end_line,
        expected_sha256,
        symbol,
    )
    if _is_tool_error_result(res):
        return res + _collect_bg_job_notifications(sid, include_heartbeat=False)
    return res + _collect_bg_job_notifications(sid, gate_sid=_scope_sid_for_path(sid, path, remember=False))


_MAX_BATCH_EDITS = 16
_MAX_BATCH_FILE_BYTES = 4 * 1024 * 1024
_MAX_BATCH_TOTAL_BYTES = 16 * 1024 * 1024


def _batch_edit_files_sync(
    edits: list[dict[str, Any]],
    sid: str,
    cname: str,
    state_out: dict[str, Any] | None = None,
) -> str:
    t0 = time.monotonic()
    if not isinstance(edits, list) or not edits:
        return "错误：edits 必须是非空数组，每项包含 path、old_text、new_text（可选 replace_all、expected_replacements、start_line、end_line）。"
    if len(edits) > _MAX_BATCH_EDITS:
        return f"错误：单次 edit_file(edits=...) 最多支持 {_MAX_BATCH_EDITS} 条修改，当前传入 {len(edits)} 条。"

    parsed: list[tuple[int, Path, Path, str, str, str, bool, int | None, int | None, int | None, str | None, str]] = []
    for idx, item in enumerate(edits, start=1):
        if not isinstance(item, dict):
            return f"错误：第 {idx} 项不是对象。"
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            return f"错误：第 {idx} 项缺少 path。"
        sym_clean = str(item.get("symbol") or "").strip()
        old_text = item.get("old_text", "" if sym_clean else None)
        new_text = item.get("new_text")
        if not isinstance(old_text, str) or (not old_text and not sym_clean):
            return f"错误：第 {idx} 项（{raw_path}）的 old_text 必须是非空字符串（或提供 symbol）。"
        if not isinstance(new_text, str):
            return f"错误：第 {idx} 项（{raw_path}）的 new_text 必须是字符串。"
        replace_all = bool(item.get("replace_all", False))
        item_prefix = f"第 {idx} 项（{raw_path}）的 "
        exp_rep, err = _parse_optional_pos_int(item.get("expected_replacements"), "expected_replacements", item_prefix)
        if err:
            return err
        s_line, err = _parse_optional_pos_int(item.get("start_line"), "start_line", item_prefix)
        if err:
            return err
        e_line, err = _parse_optional_pos_int(item.get("end_line"), "end_line", item_prefix)
        if err:
            return err
        if sym_clean and (s_line is not None or e_line is not None):
            return f"错误：{item_prefix}symbol 与 start_line/end_line 不能同时指定。"
        if s_line is not None and e_line is not None and e_line < s_line:
            return f"错误：{item_prefix}end_line（{e_line}）不能小于 start_line（{s_line}）。"
        exp_sha, err = _normalize_expected_sha256(item.get("expected_sha256"), item_prefix)
        if err:
            return err
        target = _resolve_path(raw_path)
        try:
            resolved = target.resolve()
        except OSError:
            resolved = target
        canon = os.path.normcase(str(resolved))
        parsed.append((idx, target, resolved, canon, old_text, new_text, replace_all, exp_rep, s_line, e_line, exp_sha, sym_clean))

    unique_targets: dict[str, tuple[Path, Path]] = {}
    for _idx, target, resolved, canon, _old, _new, _ra, _exp, _sl, _el, _sha, _sym in parsed:
        unique_targets.setdefault(canon, (target, resolved))
    sorted_keys = sorted(unique_targets.keys())

    # Check permission across all unique targets (covers audit target visibility)
    all_targets_summary = ", ".join(str(unique_targets[k][0]) for k in sorted_keys)
    perm_err = _check_permission("batch_edit_files", all_targets_summary, required="edit", sid=sid, cname=cname)
    if perm_err:
        return perm_err

    # Pre-lock security validation on both raw and resolved paths
    for idx, target, resolved, _canon, _old, _new, _ra, _exp, _sl, _el, _sha, _sym in parsed:
        if is_protected_write_path(target) or is_protected_write_path(resolved):
            return f"安全拦截：第 {idx} 项禁止修改系统目录：{target}"
        if is_protected_secret_file(target) or is_protected_secret_file(resolved):
            return f"安全拦截：第 {idx} 项禁止修改隔离密钥文件：{target}"

    orig_bytes_map: dict[str, bytes] = {}
    orig_text_map: dict[str, str] = {}
    cur_text_map: dict[str, str] = {}
    encoded_map: dict[str, bytes] = {}
    replace_counts: dict[str, int] = {k: 0 for k in sorted_keys}
    out_parts: list[str] = []

    with ExitStack() as stack:
        for key in sorted_keys:
            stack.enter_context(_get_file_lock(unique_targets[key][1]))

        # Phase 1: Re-verify paths under lock, read, validate, and pre-encode all edits in memory
        total_read_bytes = 0
        for key in sorted_keys:
            raw_target, _ = unique_targets[key]
            try:
                cur_resolved = raw_target.resolve()
            except OSError:
                cur_resolved = raw_target
            if is_protected_write_path(raw_target) or is_protected_write_path(cur_resolved):
                return f"安全拦截：禁止修改系统目录：{raw_target}"
            if is_protected_secret_file(raw_target) or is_protected_secret_file(cur_resolved):
                return f"安全拦截：禁止修改隔离密钥文件：{raw_target}"
            if not raw_target.is_file():
                return f"错误：文件不存在，已取消整批修改：{raw_target}"
            try:
                fsize = raw_target.stat().st_size
                if fsize > _MAX_BATCH_FILE_BYTES:
                    return f"错误：文件过大（超过 {_MAX_BATCH_FILE_BYTES // (1024 * 1024)} MB），已取消整批修改：{raw_target}"
                total_read_bytes += fsize
                if total_read_bytes > _MAX_BATCH_TOTAL_BYTES:
                    return f"错误：本批次总文件体积超过 {_MAX_BATCH_TOTAL_BYTES // (1024 * 1024)} MB 上限，已取消整批修改。"
                raw_b = raw_target.read_bytes()
            except OSError as exc:
                return f"错误：读取文件失败 {raw_target}，已取消整批修改：{exc}"
            orig_bytes_map[key] = raw_b
            if b"\x00" in raw_b or _is_binary_bytes(raw_b[:4096]):
                return f"错误：检测到二进制文件，已取消整批修改：{raw_target}"
            try:
                decoded = raw_b.decode("utf-8")
            except UnicodeDecodeError as exc:
                return f"错误：文件 {raw_target} 不是有效的 UTF-8 编码，已取消整批修改以防乱码：{exc}"
            orig_text_map[key] = decoded
            cur_text_map[key] = decoded

        # CAS check under lock against original file bytes before applying any edit
        for idx, target, _resolved, canon, _old, _new, _ra, _exp, _sl, _el, exp_sha, _sym in parsed:
            if exp_sha:
                cas_err = _verify_expected_sha256(orig_bytes_map[canon], exp_sha, target, item_prefix=f"第 {idx} 项：")
                if cas_err:
                    return f"{cas_err} 已取消整批修改（未写入任何文件）。"

        for idx, target, _resolved, _canon, old_text, new_text, _ra, _exp, _sl, _el, _exp_sha, _sym in parsed:
            if old_text and has_new_redacted_placeholder(new_text, old_text):
                return f"{REDACTED_WRITE_ERROR}（第 {idx} 项：{target}，已取消整批修改）"

        batch_errors: list[str] = []
        fail_count = 0
        skip_count = 0
        failed_canons: set[str] = set()
        for idx, target, _resolved, canon, old_text, new_text, replace_all, exp_rep, s_line, e_line, _exp_sha, sym_clean in parsed:
            if canon in failed_canons:
                batch_errors.append(f"第 {idx} 项（{target}）：因同文件前序修改校验失败，已跳过后续匹配校验。")
                skip_count += 1
                continue
            buf = cur_text_map[canon]
            eff_s_line = s_line
            eff_e_line = e_line
            eff_old = old_text
            if sym_clean:
                s_lo, s_hi, sym_err = _resolve_symbol_range(target, sym_clean, source=buf, strict=True)
                if sym_err or s_lo is None or s_hi is None:
                    batch_errors.append(f"第 {idx} 项（{target}）：{sym_err or f'无法解析符号 `{sym_clean}`。'}")
                    failed_canons.add(canon)
                    fail_count += 1
                    continue
                eff_s_line = s_lo
                eff_e_line = s_hi
                if not eff_old:
                    buf_lines = buf.splitlines(keepends=True)
                    sym_slice = "".join(buf_lines[s_lo - 1 : s_hi])
                    if new_text and sym_slice.endswith("\r\n") and not new_text.endswith("\n"):
                        eff_old = sym_slice[:-2]
                    elif new_text and sym_slice.endswith("\n") and not new_text.endswith("\n"):
                        eff_old = sym_slice[:-1]
                    else:
                        eff_old = sym_slice
                    if has_new_redacted_placeholder(new_text, eff_old):
                        return f"{REDACTED_WRITE_ERROR}（第 {idx} 项：{target}，已取消整批修改）"
            updated_buf, rep_cnt, edit_err = _apply_targeted_edit(
                buf,
                eff_old,
                new_text,
                replace_all=replace_all,
                expected_replacements=exp_rep,
                start_line=eff_s_line,
                end_line=eff_e_line,
                target_label=str(target),
                batch_prefix=f"第 {idx} 项",
            )
            if edit_err or updated_buf is None:
                batch_errors.append(edit_err or f"错误：第 {idx} 项（{target}）修改失败。")
                failed_canons.add(canon)
                fail_count += 1
                continue
            cur_text_map[canon] = updated_buf
            replace_counts[canon] += rep_cnt

        if batch_errors:
            if len(batch_errors) == 1:
                return f"{batch_errors[0]} 已取消整批修改（未写入任何文件）。"
            skip_note = f"（另有 {skip_count} 项因同文件前序失败跳过）" if skip_count > 0 else ""
            return (
                f"错误：批量修改校验发现 {fail_count} 处失败{skip_note}，已取消整批修改（未写入任何文件）：\n\n"
                + "\n\n".join(batch_errors)
            )

        modified_keys = [k for k in sorted_keys if cur_text_map[k] != orig_text_map[k]]
        for key in modified_keys:
            if has_new_redacted_placeholder(cur_text_map[key], orig_text_map[key]):
                return f"{REDACTED_WRITE_ERROR}（文件：{unique_targets[key][0]}，已取消整批修改）"

        batch_gate_msg = ""
        diff_lines_map: dict[str, list[str]] = {}
        ext_syn_keys: list[str] = []
        if modified_keys:
            gate_targets = []
            for key in modified_keys:
                target = unique_targets[key][0]
                d_lines = list(
                    difflib.unified_diff(
                        orig_text_map[key].splitlines(),
                        cur_text_map[key].splitlines(),
                        fromfile=f"a/{target.name}",
                        tofile=f"b/{target.name}",
                        lineterm="",
                        n=3,
                    )
                )
                diff_lines_map[key] = d_lines
                a_cnt, r_cnt = count_unified_diff_lines(d_lines)
                e_start, e_end = _extract_diff_line_span(d_lines)
                gate_targets.append(
                    {
                        "path": target,
                        "existed": True,
                        "changed_lines": max(a_cnt, r_cnt),
                        "edit_start_line": e_start,
                        "edit_end_line": e_end,
                    }
                )
            grouped_gate_targets: dict[str, list[dict[str, Any]]] = {}
            for gt in gate_targets:
                gsid = _scope_sid_for_path(sid, gt["path"], remember=False)
                grouped_gate_targets.setdefault(gsid, []).append(gt)
            batch_gate_msgs: list[str] = []
            for gsid, g_list in grouped_gate_targets.items():
                gate_ok, g_msg = check_before_write(gsid, g_list)
                if not gate_ok:
                    return f"{g_msg}（已取消整批修改，未写入任何文件）"
                if g_msg:
                    batch_gate_msgs.append(g_msg)
            batch_gate_msg = "".join(batch_gate_msgs)

            for key in modified_keys:
                target = unique_targets[key][0]
                if _needs_external_syntax_subprocess(target):
                    ext_syn_keys.append(key)
                else:
                    syn_ok, syn_err = run_pre_write_syntax_gate(target, cur_text_map[key])
                    if not syn_ok:
                        return f"{syn_err}（已取消整批修改，未写入任何文件）"

        for key in modified_keys:
            try:
                encoded_map[key] = cur_text_map[key].encode("utf-8")
            except UnicodeEncodeError as exc:
                return f"错误：编码文件 {unique_targets[key][0]} 失败，已取消整批修改：{exc}"

    if ext_syn_keys:
        for key in ext_syn_keys:
            syn_ok, syn_err = run_pre_write_syntax_gate(unique_targets[key][0], cur_text_map[key])
            if not syn_ok:
                return f"{syn_err}（已取消整批修改，未写入任何文件）"

    with ExitStack() as stack:
        for key in sorted_keys:
            stack.enter_context(_get_file_lock(unique_targets[key][1]))

        if ext_syn_keys:
            for key in modified_keys:
                raw_target = unique_targets[key][0]
                try:
                    cur_b = raw_target.read_bytes()
                except OSError as exc:
                    return f"错误：重新校验文件失败 {raw_target}，已取消整批修改：{exc}"
                if cur_b != orig_bytes_map[key]:
                    return f"错误：并发冲突，文件 {raw_target} 在语法校验期间已被外部修改，已取消整批修改。"

        # Phase 2: Write pre-encoded bytes with full rollback on any write exception
        written: list[tuple[Path, bytes]] = []
        for key in modified_keys:
            target = unique_targets[key][0]
            try:
                _atomic_write_bytes(target, encoded_map[key])
                invalidate_read_cache([target])
                written.append((target, orig_bytes_map[key]))
            except Exception as exc:
                rb_errors: list[str] = []
                for prev_target, prev_bytes in reversed(written):
                    try:
                        _atomic_write_bytes(prev_target, prev_bytes)
                    except Exception as rb_exc:
                        rb_errors.append(f"{prev_target}: {rb_exc}")
                invalidate_read_cache([t for t, _ in written] + [target])
                if rb_errors:
                    return (
                        f"错误：写入 {target} 失败（{exc}），自动回滚已写入文件时部分失败："
                        + "; ".join(rb_errors)
                    )
                return f"错误：写入 {target} 失败（{exc}），已自动回滚前 {len(written)} 个已写入文件。"

        # Phase 3: Record per-file activity + rollback snapshots while locks are still held
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        batch_group_id = f"batch-{secrets.token_hex(6)}"
        out_parts.append(f"批量原子修改完成：共应用 {len(parsed)} 处编辑，更新 {len(modified_keys)} 个文件。")

        for key in modified_keys:
            target = unique_targets[key][0]
            try:
                snap_target = str(target.resolve())
            except OSError:
                snap_target = str(target)
            original = orig_text_map[key]
            updated = cur_text_map[key]
            orig_raw = orig_bytes_map[key]
            new_raw = encoded_map[key]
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
            added_cnt, removed_cnt = count_unified_diff_lines(diff_lines)
            full_diff = "\n".join(diff_lines[:200])
            if len(diff_lines) > 200:
                full_diff += "\n... (diff 已截断)"
            short_diff = "\n".join(diff_lines[:40])
            if len(diff_lines) > 40:
                short_diff += "\n... (diff 已截断)"
            try:
                sym_summary = summarize_diff_symbols(target, original, updated, diff_lines)
            except Exception:
                sym_summary = ""
            after_sha = hashlib.sha256(new_raw).hexdigest()
            rollback_snap = (
                {
                    "target_path": snap_target,
                    "before_existed": True,
                    "before_bytes": orig_raw,
                    "after_sha256": after_sha,
                }
                if len(orig_raw) <= MAX_ROLLBACK_BYTES
                else None
            )
            record_checkpoint_file(
                session_id=sid,
                client_name=cname,
                tool="batch_edit_files",
                target_path=snap_target,
                before_existed=True,
                before_bytes=orig_raw if len(orig_raw) <= MAX_ROLLBACK_BYTES else None,
                after_bytes=new_raw,
                after_sha256=after_sha,
                added=added_cnt,
                removed=removed_cnt,
                group_id=batch_group_id,
            )
            record_activity(
                "batch_edit_files",
                str(target),
                f"批量替换 {replace_counts[key]} 处，+{added_cnt} / -{removed_cnt} 行",
                category="mutation",
                detail=full_diff,
                session_id=sid,
                client_name=cname,
                duration_ms=dur_ms,
                rollback_snapshot=rollback_snap,
            )
            summary_block = f"\n{redact_secrets(sym_summary)}" if sym_summary else ""
            out_parts.append(
                f"\n### {target}（替换 {replace_counts[key]} 处，+{added_cnt} / -{removed_cnt}，sha256:{after_sha[:16]}）"
                f"{summary_block}\n"
                f"```diff\n{redact_secrets(short_diff)}\n```"
            )

    if state_out is not None:
        state_out["ok"] = True
        state_out["written"] = list(written)

    post_hook_msgs: list[str] = []
    radar_msgs: list[str] = []
    for key in modified_keys:
        target = unique_targets[key][0]
        h_msg = run_post_edit_hooks(target, cur_text_map[key], sid)
        if h_msg:
            post_hook_msgs.append(h_msg)
        d_lines = diff_lines_map.get(key) or []
        r_msg = build_sibling_radar_hint(target, extract_changed_symbols_from_diff(d_lines))
        if r_msg:
            radar_msgs.append(r_msg)

    thrash_msgs: list[str] = []
    if modified_keys:
        grouped_mod_paths: dict[str, list[Path]] = {}
        for k in modified_keys:
            mp = unique_targets[k][0]
            grouped_mod_paths.setdefault(_scope_sid_for_path(sid, mp), []).append(mp)
        for gsid, m_paths in grouped_mod_paths.items():
            t_msg = record_file_mutated(gsid, m_paths)
            if t_msg:
                thrash_msgs.append(t_msg)
    thrash_msg = "".join(thrash_msgs)
    return "\n".join(out_parts) + batch_gate_msg + "".join(post_hook_msgs) + "".join(radar_msgs[:2]) + thrash_msg


def _rollback_written_snapshots_sync(
    written: list[tuple[Path, bytes]],
    sid: str,
    cname: str,
) -> str:
    """Restore pre-edit bytes under canonical sorted per-file locks with full path security re-checks."""
    if not written:
        return "（本次修改未改动任何文件，无需回滚）"
    resolved_items: list[tuple[str, Path, Path, bytes]] = []
    for fpath, orig_bytes in written:
        try:
            res_path = fpath.resolve()
        except OSError:
            res_path = fpath
        canon = os.path.normcase(str(res_path))
        resolved_items.append((canon, fpath, res_path, orig_bytes))
    resolved_items.sort(key=lambda t: t[0])

    rb_errors: list[str] = []
    restored = 0
    with ExitStack() as stack:
        for _canon, _fpath, res_path, _orig in resolved_items:
            stack.enter_context(_get_file_lock(res_path))
        for _canon, fpath, _res_path, orig_bytes in resolved_items:
            try:
                cur_resolved = fpath.resolve()
            except OSError:
                cur_resolved = fpath
            if is_protected_write_path(fpath) or is_protected_write_path(cur_resolved):
                rb_errors.append(f"{fpath}: 安全拦截（系统保护目录）")
                continue
            if is_protected_secret_file(fpath) or is_protected_secret_file(cur_resolved):
                rb_errors.append(f"{fpath}: 安全拦截（隔离密钥文件）")
                continue
            try:
                _atomic_write_bytes(fpath, orig_bytes)
                invalidate_read_cache([fpath])
                restored += 1
                record_activity(
                    "rollback_file",
                    str(fpath),
                    "验证失败自动回滚",
                    category="mutation",
                    status="ok",
                    session_id=sid,
                    client_name=cname,
                )
            except Exception as exc:
                rb_errors.append(f"{fpath}: {exc}")
    if rb_errors:
        return f"已回滚 {restored}/{len(resolved_items)} 个文件，部分回滚失败：" + "; ".join(rb_errors)
    return f"已按 rollback_on_verify_fail=True 自动回滚全部 {restored} 个文件。"


async def batch_edit_files(
    edits: list[dict[str, Any]],
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into edit_file(edits=...) in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_batch_edit_files_sync, edits, sid, cname)
    is_err = _is_tool_error_result(res)
    first_p = ""
    if not is_err and isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict) and str(item.get("path") or "").strip():
                first_p = str(item.get("path") or "").strip()
                break
    gate_sid = _scope_sid_for_path(sid, first_p, remember=False) if first_p else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


async def batch_edit_and_verify(
    edits: list[dict[str, Any]],
    verify_command: str,
    verify_cwd: str = "",
    verify_timeout_seconds: int = 60,
    verify_output_mode: str = "digest",
    rollback_on_verify_fail: bool = False,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into edit_file(edits=..., verify_command=...) in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    if not isinstance(edits, list) or not edits:
        return "错误：edits 必须是非空数组，每项包含 path、old_text、new_text。"
    if len(edits) > _MAX_BATCH_EDITS:
        return f"错误：单次 edit_file(edits=..., verify_command=...) 最多支持 {_MAX_BATCH_EDITS} 条修改，当前传入 {len(edits)} 条。"
    for idx, item in enumerate(edits, start=1):
        if not isinstance(item, dict) or not str(item.get("path") or "").strip():
            return f"错误：第 {idx} 项必须为包含非空 path 的对象。"
        if not isinstance(item.get("old_text"), str) or not item.get("old_text"):
            return f"错误：第 {idx} 项的 old_text 必须是非空字符串。"
        if not isinstance(item.get("new_text"), str):
            return f"错误：第 {idx} 项的 new_text 必须是字符串。"

    cmd_clean = str(verify_command or "").strip()
    if not cmd_clean:
        return "错误：verify_command 不能为空。"

    verify_workdir = _resolve_path(verify_cwd)
    if not verify_workdir.exists() or not verify_workdir.is_dir():
        return f"错误：验证工作目录不存在或不是文件夹：{verify_workdir}"

    mode_clean = str(verify_output_mode or "digest").strip().lower()
    if mode_clean not in {"raw", "digest"}:
        return f"错误：不支持的 verify_output_mode='{verify_output_mode}'，仅支持 'raw' 或 'digest'。"

    # Pre-flight command permission & safety validation BEFORE mutating any files
    cmd_perm_err = _check_permission(
        "batch_edit_and_verify",
        _summarize_command(cmd_clean, 100),
        required="command",
        sid=sid,
        cname=cname,
        detail=f"$ {cmd_clean}\n(cwd: {verify_workdir})",
        project_hint=str(verify_workdir),
    )
    if cmd_perm_err:
        return cmd_perm_err

    blocked_reason = await validate_command_async(cmd_clean, verify_workdir)
    if blocked_reason:
        return blocked_reason

    planned_paths = [_resolve_path(item["path"]) for item in edits]
    verify_scopes = _command_gate_scopes(sid, verify_workdir, cmd_clean)
    verify_commit_sids = verify_scopes["commit_sids"]
    verify_test_sids = verify_scopes["test_sids"]
    verify_gate_sid = verify_scopes["focus_sid"]
    cmd_gate_msgs: list[str] = []
    for v_gsid in verify_commit_sids:
        cmd_gate_ok, v_msg = check_before_command(
            v_gsid,
            cmd_clean,
            planned_edit_paths=planned_paths,
        )
        if not cmd_gate_ok:
            return v_msg + _collect_bg_job_notifications(sid, gate_sid=v_gsid)
        if v_msg:
            cmd_gate_msgs.append(v_msg)
    cmd_gate_msg = "".join(cmd_gate_msgs)

    approval_err = await _wait_high_risk_approval_if_needed(
        "batch_edit_and_verify", cmd_clean, verify_workdir, sid, cname
    )
    if approval_err:
        return approval_err

    # Phase 1: Apply atomic edits (snapshot all affected project scopes so cross-project rollback never leaks dirty state)
    affected_sids = list(
        dict.fromkeys(
            [
                *verify_scopes["focus_sids"],
                *(_scope_sid_for_path(sid, p, remember=False) for p in planned_paths),
            ]
        )
    )
    pre_edit_snaps = {gsid: snapshot_mutation_state(gsid) for gsid in affected_sids}
    edit_state: dict[str, Any] = {"ok": False, "written": []}
    edit_res = await asyncio.to_thread(_batch_edit_files_sync, edits, sid, cname, edit_state)
    if not edit_state.get("ok"):
        is_edit_err = _is_tool_error_result(edit_res)
        first_edit_sid = (
            _scope_sid_for_path(sid, planned_paths[0], remember=False)
            if (not is_edit_err and planned_paths)
            else ""
        )
        return edit_res + _collect_bg_job_notifications(
            sid,
            gate_sid=first_edit_sid,
            include_heartbeat=not is_edit_err,
        )

    # Phase 2: Execute verification command (capped at 80s for Cloudflare Tunnel safety)
    _remember_gate_scope(sid, verify_gate_sid)
    for v_gsid in verify_commit_sids:
        consume_commit_bypass(v_gsid, cmd_clean)
    eff_timeout = max(1, min(_safe_int(verify_timeout_seconds, 60), _MAX_BATCH_CMD_TIMEOUT_SECONDS))
    v_res = await _execute_command_structured(
        command=cmd_clean,
        workdir=verify_workdir,
        timeout_seconds=eff_timeout,
        output_mode=mode_clean,
        max_output_chars=MAX_COMMAND_OUTPUT_CHARS,
    )
    v_ok = (v_res["returncode"] == 0) and (not v_res["timed_out"]) and (not v_res["spawn_error"])

    rollback_note = ""
    if (not v_ok) and rollback_on_verify_fail:
        written_snaps = edit_state.get("written") or []
        rb_res = await asyncio.to_thread(
            _rollback_written_snapshots_sync, written_snaps, sid, cname
        )
        rollback_note = "\n\n### 自动回滚\n" + rb_res
        if "部分回滚失败" not in rb_res and "回滚失败" not in rb_res:
            for gsid, snap in pre_edit_snaps.items():
                restore_mutation_state(gsid, snap)

    eff_rc = 124 if v_res["timed_out"] else int(v_res["returncode"])
    cmd_post_notice = ""
    if not v_res["spawn_error"]:
        cmd_post_notice = _record_scoped_command_result(
            cmd_clean,
            eff_rc,
            commit_sids=verify_commit_sids,
            test_sids=verify_test_sids,
        )
    cmd_action_rule = match_action_rules("command", cmd_clean, sid)

    await asyncio.to_thread(
        record_activity,
        "batch_edit_and_verify",
        _summarize_command(cmd_clean, 100),
        (
            f"修改 {len(edit_state.get('written') or [])} 个文件 · 验证通过 (退出码 0)"
            if v_ok
            else f"修改 {len(edit_state.get('written') or [])} 个文件 · 验证失败 (退出码 {v_res['returncode']})"
            + (" · 已回滚" if rollback_on_verify_fail else "")
        ),
        category="mutation",
        detail=f"$ {cmd_clean}\n(cwd: {verify_workdir})\n\n{v_res['output'][:5000]}",
        status="ok" if v_ok else "error",
        session_id=sid,
        client_name=cname,
        project_hint=str(verify_workdir),
        duration_ms=v_res["duration_ms"],
    )

    status_banner = "✅ 验证通过（退出码 0）" if v_ok else (
        f"❌ 验证超时（>{eff_timeout}s）" if v_res["timed_out"] else f"❌ 验证失败（退出码 {v_res['returncode']}）"
    )
    return (
        f"## 1. 批量修改结果\n{edit_res}\n\n"
        f"## 2. 验证命令结果（{status_banner}，耗时 {v_res['duration_ms']}ms）\n"
        f"工作目录：{verify_workdir}\n"
        f"{v_res['output']}"
        f"{rollback_note}{cmd_gate_msg}{cmd_post_notice}{cmd_action_rule}"
        + _collect_bg_job_notifications(sid, gate_sid=verify_gate_sid)
    )


_WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@~^+][A-Za-z0-9._/@~^+-]{0,119}$")
_WORKTREE_DIR_NAME = ".web-ai-worktrees"


def _run_git_cmd(args: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"git 命令超时（{timeout}s）"
    except OSError as exc:
        return 127, "", str(exc)


def _validate_worktree_name(name: str) -> str | None:
    cleaned = str(name or "").strip()
    if not cleaned:
        return "错误：name 不能为空（仅允许字母、数字、点、下划线、连字符）。"
    if (
        ".." in cleaned
        or cleaned.endswith(".")
        or cleaned.endswith(".lock")
        or not _WORKTREE_NAME_RE.match(cleaned)
    ):
        return f"错误：无效的 worktree 名称 {cleaned!r}（仅允许 1-48 位字母/数字/._-，不能包含 '..' 或以 '.' / '.lock' 结尾）。"
    return None


def _worktree_manage_sync(
    action: str,
    repo_path: str,
    name: str,
    base_ref: str,
    force: bool,
    sid: str,
    cname: str,
) -> str:
    t0 = time.monotonic()
    act = str(action or "").strip().lower()
    if act not in ("list", "create", "diff", "merge", "remove"):
        return f"错误：不支持的 action {act!r}，可选值：list / create / diff / merge / remove。"

    target_dir = _resolve_path(repo_path) if str(repo_path or "").strip() else get_default_workspace()
    if act in ("create", "merge", "remove"):
        perm_target = f"{act} {name.strip()} @ {target_dir}" if str(name or "").strip() else f"{act} @ {target_dir}"
        perm_err = _check_permission("worktree_manage", perm_target, required="edit", sid=sid, cname=cname)
        if perm_err:
            return perm_err

    if not target_dir.is_dir():
        return f"错误：仓库目录不存在：{target_dir}"
    if is_protected_write_path(target_dir):
        return f"安全拦截：禁止对系统目录执行 worktree 操作：{target_dir}"

    rc, out, err = _run_git_cmd(["--no-optional-locks", "rev-parse", "--show-toplevel"], target_dir)
    if rc != 0 or not out.strip():
        return f"错误：{target_dir} 不是有效的 Git 仓库（{err.strip() or 'rev-parse 失败'}）。"
    repo_root = Path(out.strip()).resolve()
    if is_protected_write_path(repo_root):
        return f"安全拦截：禁止对系统目录执行 worktree 操作：{repo_root}"

    raw_wt_root = repo_root.parent / _WORKTREE_DIR_NAME
    if raw_wt_root.is_symlink():
        return f"安全拦截：拒绝符号链接 worktree 根目录：{raw_wt_root}"
    wt_root = raw_wt_root.resolve()
    if is_protected_write_path(wt_root):
        return f"安全拦截：worktree 根目录位于受保护系统目录：{wt_root}"

    if act == "list":
        rc, out, err = _run_git_cmd(["--no-optional-locks", "worktree", "list", "--porcelain"], repo_root)
        if rc != 0:
            return f"错误：查询 worktree 列表失败：{redact_secrets(err.strip())}"
        entries: list[dict[str, str]] = []
        cur: dict[str, str] = {}
        for ln in out.splitlines():
            if not ln.strip():
                if cur:
                    entries.append(cur)
                    cur = {}
                continue
            if " " in ln:
                k, v = ln.split(" ", 1)
                cur[k] = v.strip()
            else:
                cur[ln.strip()] = "true"
        if cur:
            entries.append(cur)

        lines = [f"Git Worktree 列表（仓库：{repo_root}，共 {len(entries)} 个）："]
        for e in entries:
            wp = e.get("worktree", "")
            br = e.get("branch", "").replace("refs/heads/", "") or "(detached)"
            managed = ""
            try:
                if Path(wp).resolve().parent == wt_root and br.startswith("swarm/"):
                    managed = " [swarm-managed]"
            except OSError:
                pass
            lines.append(f"- {wp} | branch: {br}{managed}")
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "worktree_manage",
            str(repo_root),
            f"列出 {len(entries)} 个 worktree",
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            project_hint=str(repo_root),
            duration_ms=dur_ms,
        )
        return "\n".join(lines)

    name_err = _validate_worktree_name(name)
    if name_err:
        return name_err
    clean_name = name.strip()
    raw_wt_path = wt_root / f"{repo_root.name}-{clean_name}"
    if raw_wt_path.is_symlink():
        return f"安全拦截：worktree 目标路径是符号链接：{raw_wt_path}"
    wt_path = raw_wt_path.resolve()
    if wt_path.parent != wt_root or wt_path == repo_root or is_protected_write_path(wt_path):
        return f"安全拦截：worktree 路径越界：{wt_path}"
    branch = f"swarm/{clean_name}"

    if act == "diff":
        if not wt_path.is_dir():
            return f"错误：worktree 不存在：{wt_path}"
        _, st_out, _ = _run_git_cmd(["--no-optional-locks", "status", "--short"], wt_path)
        _, head_ref, _ = _run_git_cmd(["--no-optional-locks", "rev-parse", "HEAD"], repo_root)
        main_head = head_ref.strip() or "HEAD"
        _, stat_out, _ = _run_git_cmd(
            ["--no-optional-locks", "diff", "--no-ext-diff", "--no-textconv", "--stat", f"{main_head}...HEAD"],
            wt_path,
        )
        _, wt_diff, _ = _run_git_cmd(
            ["--no-optional-locks", "diff", "--no-ext-diff", "--no-textconv", main_head],
            wt_path,
        )
        body = (
            f"Worktree 差异（{branch} @ {wt_path}）：\n"
            f"## 工作区未提交状态\n{st_out.strip() or '(clean)'}\n\n"
            f"## 相对主仓库 HEAD 提交统计\n{stat_out.strip() or '(无新提交)'}\n\n"
            f"## 差异详情\n{wt_diff.strip() or '(无差异)'}"
        )
        body = redact_secrets(body)
        if len(body) > MAX_COMMAND_OUTPUT_CHARS:
            body = body[:MAX_COMMAND_OUTPUT_CHARS] + "\n... (diff 已截断)"
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "worktree_manage",
            str(wt_path),
            f"查看 {branch} 差异",
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            project_hint=str(repo_root),
            duration_ms=dur_ms,
        )
        return body

    # Mutating actions: prevent nested worktree operations and serialize per repo_root
    if _WORKTREE_DIR_NAME in repo_root.parts or (repo_root / ".git").is_file():
        return f"错误：请传入主仓库根目录，禁止在 worktree 目录内嵌套执行 {act}：{repo_root}"

    with _get_repo_lock(repo_root):
        if act == "create":
            ref = str(base_ref or "HEAD").strip() or "HEAD"
            if ref.startswith("-") or ".." in ref or not _GIT_REF_RE.match(ref):
                return f"错误：无效的 base_ref：{ref!r}"
            if wt_path.exists():
                return f"错误：worktree 目录已存在：{wt_path}"
            wt_root.mkdir(parents=True, exist_ok=True)
            rc, out, err = _run_git_cmd(
                ["-c", "core.hooksPath=/dev/null", "worktree", "add", "-b", branch, str(wt_path), ref],
                repo_root,
            )
            dur_ms = max(0, int((time.monotonic() - t0) * 1000))
            if rc != 0:
                record_activity(
                    "worktree_manage",
                    f"create {branch}",
                    "创建失败",
                    category="mutation",
                    status="error",
                    detail=redact_secrets(err.strip() or out.strip()),
                    session_id=sid,
                    client_name=cname,
                    project_hint=str(repo_root),
                    duration_ms=dur_ms,
                )
                return f"错误：创建 worktree 失败：{redact_secrets(err.strip() or out.strip())}"
            record_activity(
                "worktree_manage",
                str(wt_path),
                f"创建 worktree（分支 {branch}）",
                category="mutation",
                detail=f"repo: {repo_root}\nworktree: {wt_path}\nbranch: {branch}\nbase: {ref}",
                session_id=sid,
                client_name=cname,
                project_hint=str(repo_root),
                duration_ms=dur_ms,
            )
            return f"已创建隔离 worktree：\n- 路径：{wt_path}\n- 分支：{branch}\n- 基线：{ref}"

        if act == "merge":
            if not wt_path.is_dir():
                return f"错误：worktree 不存在：{wt_path}"
            for state_ref in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD"):
                rc_state, _, _ = _run_git_cmd(["rev-parse", "-q", "--verify", state_ref], repo_root)
                if rc_state == 0:
                    return f"错误：主仓库当前正处于 {state_ref} 状态，已拒绝合并以免破坏进行中的 Git 操作。"
            _, wt_st, _ = _run_git_cmd(["--no-optional-locks", "status", "--porcelain"], wt_path)
            if wt_st.strip():
                return (
                    f"错误：worktree（{wt_path}）仍有未提交改动，请先在 worktree 内提交后再 merge：\n"
                    f"{redact_secrets(wt_st.strip()[:1000])}"
                )
            _, main_st, _ = _run_git_cmd(
                ["--no-optional-locks", "status", "--porcelain", "--untracked-files=no"], repo_root
            )
            if main_st.strip():
                return (
                    f"错误：主仓库（{repo_root}）存在未提交的已追踪改动，已拒绝合并以防覆盖：\n"
                    f"{redact_secrets(main_st.strip()[:1000])}"
                )
            rc, out, err = _run_git_cmd(
                ["-c", "core.hooksPath=/dev/null", "merge", "--no-ff", branch, "-m", f"Merge {branch}"],
                repo_root,
            )
            dur_ms = max(0, int((time.monotonic() - t0) * 1000))
            if rc != 0:
                rc_mh, _, _ = _run_git_cmd(["rev-parse", "-q", "--verify", "MERGE_HEAD"], repo_root)
                if rc_mh == 0:
                    _run_git_cmd(["-c", "core.hooksPath=/dev/null", "merge", "--abort"], repo_root)
                detail = redact_secrets((out + "\n" + err).strip())
                record_activity(
                    "worktree_manage",
                    f"merge {branch}",
                    "合并冲突已中止",
                    category="mutation",
                    status="error",
                    detail=detail[:4000],
                    session_id=sid,
                    client_name=cname,
                    project_hint=str(repo_root),
                    duration_ms=dur_ms,
                )
                return f"合并 {branch} 失败（已自动执行 merge --abort 保持主仓库干净）：\n{detail[:3000]}"
            record_activity(
                "worktree_manage",
                str(repo_root),
                f"已合并分支 {branch}",
                category="mutation",
                detail=redact_secrets(out.strip())[:4000],
                session_id=sid,
                client_name=cname,
                project_hint=str(repo_root),
                duration_ms=dur_ms,
            )
            return f"已将 {branch} 合并到主仓库（{repo_root}）：\n{redact_secrets(out.strip())}"

        # act == "remove"
        msgs: list[str] = []
        if wt_path.exists():
            if not force:
                _, wt_st, _ = _run_git_cmd(["--no-optional-locks", "status", "--porcelain"], wt_path)
                if wt_st.strip():
                    return (
                        f"错误：worktree（{wt_path}）存在未提交改动，已拒绝移除以防丢数据。"
                        f"请先提交或显式传入 force=True：\n{redact_secrets(wt_st.strip()[:1000])}"
                    )
            rm_args = (
                ["-c", "core.hooksPath=/dev/null", "worktree", "remove", "--force", str(wt_path)]
                if force
                else ["-c", "core.hooksPath=/dev/null", "worktree", "remove", str(wt_path)]
            )
            rc, out, err = _run_git_cmd(rm_args, repo_root)
            if rc != 0:
                return f"错误：移除 worktree 失败：{redact_secrets(err.strip() or out.strip())}"
            msgs.append(f"已移除 worktree：{wt_path}")
        else:
            _run_git_cmd(["-c", "core.hooksPath=/dev/null", "worktree", "prune"], repo_root)
            msgs.append(f"worktree 目录已不存在：{wt_path}（已执行 prune）")

        rc_br, _, _ = _run_git_cmd(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo_root)
        if rc_br == 0:
            if not force:
                rc_anc, _, _ = _run_git_cmd(["merge-base", "--is-ancestor", branch, "HEAD"], repo_root)
                if rc_anc != 0:
                    msgs.append(f"保留未合并分支：{branch}（如需强制删除请传入 force=True）")
                    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
                    record_activity(
                        "worktree_manage",
                        str(wt_path),
                        f"移除 worktree（保留未合并分支 {branch}）",
                        category="mutation",
                        detail="\n".join(msgs),
                        session_id=sid,
                        client_name=cname,
                        project_hint=str(repo_root),
                        duration_ms=dur_ms,
                    )
                    return "\n".join(msgs)
            br_flag = "-D" if force else "-d"
            rc_d, _, err_d = _run_git_cmd(["-c", "core.hooksPath=/dev/null", "branch", br_flag, branch], repo_root)
            if rc_d == 0:
                msgs.append(f"已删除临时分支：{branch}")
            else:
                msgs.append(f"警告：分支 {branch} 删除失败：{redact_secrets(err_d.strip())}")

        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "worktree_manage",
            str(wt_path),
            f"清理 worktree（{branch}）",
            category="mutation",
            detail="\n".join(msgs),
            session_id=sid,
            client_name=cname,
            project_hint=str(repo_root),
            duration_ms=dur_ms,
        )
        return "\n".join(msgs)


async def worktree_manage(
    action: str,
    repo_path: str = "",
    name: str = "",
    base_ref: str = "HEAD",
    force: bool = False,
    ctx: Context | None = None,
) -> str:
    """Manage isolated Git worktrees for parallel work (`list`/`diff`/`create`/`merge`/`remove`; opt-in via MCP_ENABLE_WORKTREE=1)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_worktree_manage_sync, action, repo_path, name, base_ref, force, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, repo_path, remember=False) if (not is_err and str(repo_path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


if ENABLE_WORKTREE:
    mcp.tool(annotations=EDIT_ANNOTATIONS)(worktree_manage)


def _format_swarm_snapshot(snap: dict[str, Any]) -> str:
    if not snap.get("active"):
        return "Swarm 协作板当前未激活。可调用 swarm(action='init', goal='...', tasks=[...]) 初始化。"
    tasks = snap.get("tasks") or []
    posts = snap.get("posts") or []
    done_cnt = sum(1 for t in tasks if t.get("status") == "done")
    lines = [
        f"Swarm 协作板：{snap.get('goal', '')}（已完成 {done_cnt}/{len(tasks)}，更新于 {snap.get('updated_at', '')}）",
        "\n## 分工任务",
    ]
    if not tasks:
        lines.append("- （无子任务）")
    else:
        for t in tasks:
            files_part = f" | files: {', '.join(t['files'])}" if t.get("files") else ""
            note_part = f" | note: {t['note']}" if t.get("note") else ""
            lines.append(f"- [{t['id']}] ({t['status']}) @{t['owner']}: {t['title']}{files_part}{note_part}")
    lines.append("\n## 最近协作消息")
    if not posts:
        lines.append("- （无消息）")
    else:
        for p in posts[-10:]:
            lines.append(f"- [{p['time']}] #{p['id']} @{p['author']}: {p['message']}")
    return "\n".join(lines)


def _swarm_board_sync(
    action: str,
    goal: str,
    tasks: list[dict[str, Any]] | None,
    task_id: str,
    status: str,
    owner: str,
    note: str,
    files: list[str] | None,
    author: str,
    message: str,
    mentions: list[str] | None,
    sid: str,
    cname: str,
) -> str:
    t0 = time.monotonic()
    act = str(action or "").strip().lower()
    if act not in ("status", "init", "update_task", "post", "clear"):
        return f"错误：不支持的 action {act!r}，可选值：status / init / update_task / post / clear。"

    if act == "status":
        snap = get_swarm_snapshot()
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "swarm",
            "status",
            "查看协作板状态",
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return _format_swarm_snapshot(snap)

    perm_err = _check_permission("swarm", act, required="edit", sid=sid, cname=cname)
    if perm_err:
        return perm_err

    if act == "init":
        if not str(goal or "").strip():
            return "错误：init 需要提供非空 goal。"
        snap = init_swarm_board(goal, tasks)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "swarm",
            snap["goal"],
            f"初始化 Swarm（{len(snap['tasks'])} 项任务）",
            category="mutation",
            detail=_format_swarm_snapshot(snap),
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return _format_swarm_snapshot(snap)

    if act == "update_task":
        ok, msg, snap = update_swarm_task(task_id=task_id, status=status, owner=owner, note=note, files=files)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        if not ok or snap is None:
            return msg
        record_activity(
            "swarm",
            f"task:{task_id}",
            msg,
            category="mutation",
            detail=_format_swarm_snapshot(snap),
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return f"{msg}\n\n{_format_swarm_snapshot(snap)}"

    if act == "post":
        ok, msg, snap = post_swarm_message(author=author or "coordinator", message=message, mentions=mentions)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        if not ok or snap is None:
            return msg
        record_activity(
            "swarm",
            f"@{str(author or 'coordinator').strip().lstrip('@')}",
            msg,
            category="mutation",
            detail=redact_secrets(message)[:2000],
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return f"{msg}\n\n{_format_swarm_snapshot(snap)}"

    # act == "clear"
    clear_swarm_board()
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    record_activity(
        "swarm",
        "clear",
        "已清空 Swarm 协作板",
        category="mutation",
        session_id=sid,
        client_name=cname,
        duration_ms=dur_ms,
    )
    return "已清空并重置 Swarm 协作板。"


async def swarm(
    action: str,
    goal: str = "",
    tasks: list[dict[str, Any]] | None = None,
    task_id: str = "",
    status: str = "",
    owner: str = "",
    note: str = "",
    files: list[str] | None = None,
    author: str = "",
    message: str = "",
    mentions: list[str] | None = None,
    ctx: Context | None = None,
) -> str:
    """Coordinate multi-agent Swarm work on `/activity` (`status`/`init`/`update_task`/`post`/`clear`; opt-in via MCP_ENABLE_SWARM=1)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(
        _swarm_board_sync,
        action,
        goal,
        tasks,
        task_id,
        status,
        owner,
        note,
        files,
        author,
        message,
        mentions,
        sid,
        cname,
    )
    return res + _collect_bg_job_notifications(sid, include_heartbeat=not _is_tool_error_result(res))


if ENABLE_SWARM:
    mcp.tool(annotations=EDIT_ANNOTATIONS)(swarm)


# Backward-compatible Python alias (not registered as a duplicate MCP tool)
swarm_board = swarm


_HEREDOC_START_RE = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
_SHELL_PREAMBLE_RE = re.compile(
    r"^(?:set\s+-[A-Za-z]+(?:\s+[A-Za-z0-9_-]+)*"
    r"|export\s+[A-Za-z_][A-Za-z0-9_]*=[^;&|]*"
    r"|[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
    r"|cd\s+[^;&|]+|#!/.*)$"
)
_CONTROL_HEADER_RE = re.compile(
    r"^(?:for\s+.+;\s*do|while\s+.+;\s*do|until\s+.+;\s*do|if\s+.+;\s*then)\s*$"
)
_BARE_SYMBOL_RE = re.compile(r"^[\s\{\}\[\]\(\),;'\"`]+$")
_TRIPLE_QUOTE_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*[rRbBuUfF]{0,2}(?:\"{3}|'{3})\s*$")
_TRIPLE_QUOTE_CLOSE_RE = re.compile(r"^(?:\"{3}|'{3})\s*$")
_INTERPRETER_HEREDOC_PREFIX_RE = re.compile(r"^(?:python3?|bash|sh|zsh|node)\b")
_SKIP_BODY_PREFIXES = ("import ", "from ", "using ", "package ")


def _has_unclosed_quote(line: str) -> bool:
    quote = ""
    escaped = False
    for ch in line:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
    return bool(quote)


def _join_continuation(lines: list[str], start_idx: int) -> str:
    parts: list[str] = []
    for ln in lines[start_idx:]:
        s = ln.strip()
        if not s:
            continue
        cont = s.endswith("\\")
        parts.append(s[:-1].strip() if cont else s)
        if not cont:
            break
    return " ".join(p for p in parts if p)


def _fold_open_call_line(body_lines: list[str], idx: int, stop_delim: str = "") -> str:
    first = body_lines[idx].strip()
    if first.endswith("\\"):
        return _join_continuation(body_lines, idx)
    if not first.endswith(("(", "[")):
        return first
    parts = [first]
    total_len = len(first)
    for ln in body_lines[idx + 1 : idx + 5]:
        s = ln.strip()
        if not s or (stop_delim and s == stop_delim) or _TRIPLE_QUOTE_CLOSE_RE.match(s):
            break
        parts.append(s)
        total_len += len(s) + 1
        if s.endswith((")", "]", "])", ")]")) or total_len >= 96:
            break
    return " ".join(parts)


def _pick_meaningful_body_line(body_lines: list[str], stop_delim: str = "") -> str:
    hint = ""
    fallback = ""
    inner_heredoc_delims: set[str] = set()
    for idx, ln in enumerate(body_lines):
        s = ln.strip()
        if stop_delim and s == stop_delim:
            break
        if not s or _BARE_SYMBOL_RE.match(s) or _TRIPLE_QUOTE_CLOSE_RE.match(s):
            continue
        if s in inner_heredoc_delims:
            continue
        if not fallback:
            fallback = _fold_open_call_line(body_lines, idx, stop_delim=stop_delim)
        if s.startswith("#") and not s.startswith("#!"):
            comment_body = s.lstrip("#").strip()
            if comment_body:
                hint = f"# {comment_body}"
                break
            continue
        if _TRIPLE_QUOTE_ASSIGN_RE.match(s):
            continue
        m_inner = _HEREDOC_START_RE.search(s)
        if m_inner and _INTERPRETER_HEREDOC_PREFIX_RE.match(s):
            inner_heredoc_delims.add(m_inner.group(1))
            continue
        if s.startswith(_SKIP_BODY_PREFIXES) or _SHELL_PREAMBLE_RE.match(s):
            continue
        hint = _fold_open_call_line(body_lines, idx, stop_delim=stop_delim)
        break
    return hint or fallback


def _summarize_command(command: str, max_len: int = 100) -> str:
    """Build a readable single-line command summary across continuations, heredocs, inline scripts, and preambles."""
    raw = str(command or "").strip()
    if not raw:
        return ""
    lines = raw.splitlines()
    first = lines[0].strip()

    if first.endswith("\\") and len(lines) > 1:
        return redact_secrets(_join_continuation(lines, 0))[:max_len]

    m_hd = _HEREDOC_START_RE.search(first)
    if m_hd and len(lines) > 1:
        chosen = _pick_meaningful_body_line(lines[1:], stop_delim=m_hd.group(1))
        if chosen:
            return redact_secrets(f"{first} · {chosen}")[:max_len]

    if len(lines) > 1 and _has_unclosed_quote(first):
        chosen = _pick_meaningful_body_line(lines[1:])
        if chosen:
            header = first[:-1].rstrip() if first.endswith(("'", '"')) else first
            return redact_secrets(f"{header} · {chosen}")[:max_len]

    if len(lines) > 1 and (_SHELL_PREAMBLE_RE.match(first) or _CONTROL_HEADER_RE.match(first)):
        chosen = _pick_meaningful_body_line(lines[1:])
        if chosen:
            return redact_secrets(f"{first} · {chosen}")[:max_len]

    return redact_secrets(first)[:max_len]


_MAX_CMD_STREAM_BYTES = 1024 * 1024  # 每个输出流内存上限 1 MB，防止大输出触发内存尖峰

_DIGEST_IMPORTANT_RE = re.compile(
    r"(?:^|\s)(?:error|fatal error|warning|failed|failure|assertionerror|traceback|exception|panic:|"
    r"build failed|build succeeded|test suite|executed \d+ test|passed|skipped|\d+ failed|\d+ passed|"
    r"FAIL\b|ERROR\b|FAILED\b|SUMMARY\b|short test summary|===+)",
    re.IGNORECASE,
)
_DIGEST_NOISE_RE = re.compile(
    r"^\s*(?:Compile(?:Swift|C|Storyboard|AssetCatalog)|SwiftCompile|SwiftDriver|Ld |PhaseScriptExecution|"
    r"CopySwiftLibs|ProcessInfoPlistFile|CodeSign|RegisterExecutionPolicyException|Validate |Touch |"
    r"WriteAuxiliaryFile|CreateBuildDirectory|MkDir|note: Using new build system|Building for debugging|"
    r"Compiling |Linking |Fetching |Computing version|\[\d+/\d+\] Compiling)",
)


_SPILL_DIR = Path.home() / ".cache" / "web-ai-local-mcp" / "spill"
_MAX_SPILL_FILES = 20
_SPILL_TTL_SECONDS = 24 * 3600
_SPILL_ERROR_LINE_RE = re.compile(
    r"(?:\berror(?::|\b)|\bfatal:|\bFAILED\b|\bFAIL\b|Traceback \(most recent call last\)|"
    r"\bAssertionError\b|\bException\b|\bpanic:|\bBUILD FAILED\b|Segmentation fault|✗|❌)",
    re.IGNORECASE,
)


def _write_command_spill_log(redacted_text: str) -> Path | None:
    """Persist redacted full command output to a private 0600 spill file and prune old logs."""
    try:
        _SPILL_DIR.mkdir(parents=True, exist_ok=True)
        dir_st = os.lstat(_SPILL_DIR)
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            return None
        try:
            os.chmod(_SPILL_DIR, 0o700)
        except OSError:
            pass

        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        fname = f"cmd-{ts}-{secrets.token_hex(4)}.log"
        target = _SPILL_DIR / fname
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(target), open_flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(redacted_text)
        except Exception:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        # Best-effort prune: drop expired (>24h) and keep at most _MAX_SPILL_FILES newest logs
        try:
            now_ts = time.time()
            entries: list[tuple[float, Path]] = []
            for p in _SPILL_DIR.glob("cmd-*.log"):
                try:
                    st = os.lstat(p)
                    if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                        entries.append((st.st_mtime, p))
                except OSError:
                    continue
            entries.sort(key=lambda item: item[0], reverse=True)
            for idx, (mtime, p) in enumerate(entries):
                if idx >= _MAX_SPILL_FILES or (now_ts - mtime) > _SPILL_TTL_SECONDS:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass
        return target
    except OSError:
        return None


def _format_bounded_command_output(
    text: str,
    *,
    spill_path: Path | None = None,
    raw_total_lines: int | None = None,
    raw_total_len: int | None = None,
    head_chars: int = 3000,
    error_chars: int = 6000,
    tail_chars: int = 5000,
    line_numbers_match_spill: bool = True,
) -> str:
    """Return a fixed-budget Head + Error-clusters + Tail view with spill path pointer."""
    total_len = raw_total_len if raw_total_len is not None else len(text)
    lines = text.splitlines()
    total_lines = raw_total_lines if raw_total_lines is not None else len(lines)

    # Fallback for single-line / ultra-long-line blobs (e.g. minified JSON) where line slicing loses tail
    if len(lines) <= 2 and len(text) > head_chars + tail_chars:
        omitted_chars = max(0, len(text) - head_chars - tail_chars)
        parts = [
            f"[输出过长（共 {total_lines} 行 / {total_len} 字符，单行超长），已按字符保留首尾]",
            "--- 开头 ---",
            text[:head_chars],
            f"... [已省略中间 {omitted_chars} 字符] ...",
            "--- 结尾 ---",
            text[-tail_chars:],
        ]
        if spill_path is not None:
            parts.append(
                f"\n[完整输出共 {total_lines} 行 / {total_len} 字符，已脱敏保存至 {spill_path}；"
                "可用 read_file / search_files 分段精确查看]"
            )
        return "\n".join(parts)

    # 1. Head slice on line boundary
    head_lines: list[str] = []
    head_used = 0
    head_end_idx = 0
    for i, ln in enumerate(lines):
        clipped = ln[:400] + ("..." if len(ln) > 400 else "")
        if head_used + len(clipped) + 1 > head_chars and head_lines:
            break
        head_lines.append(clipped)
        head_used += len(clipped) + 1
        head_end_idx = i + 1

    # 2. Tail slice on line boundary
    tail_lines_rev: list[str] = []
    tail_used = 0
    tail_start_idx = len(lines)
    for i in range(len(lines) - 1, head_end_idx - 1, -1):
        ln = lines[i]
        clipped = ln[:400] + ("..." if len(ln) > 400 else "")
        if tail_used + len(clipped) + 1 > tail_chars and tail_lines_rev:
            break
        tail_lines_rev.append(clipped)
        tail_used += len(clipped) + 1
        tail_start_idx = i
    tail_lines = list(reversed(tail_lines_rev))

    # 3. Middle deduplicated error clusters (±1 context line)
    err_indices: set[int] = set()
    seen_err_norms: set[str] = set()
    for i in range(head_end_idx, tail_start_idx):
        ln = lines[i]
        if _SPILL_ERROR_LINE_RE.search(ln):
            norm = ln.strip()[:160]
            if norm in seen_err_norms:
                continue
            seen_err_norms.add(norm)
            for j in range(max(head_end_idx, i - 1), min(tail_start_idx, i + 2)):
                err_indices.add(j)

    err_lines: list[str] = []
    err_used = 0
    shown_err_count = 0
    prev_i = -10
    for i in sorted(err_indices):
        clipped = lines[i][:400] + ("..." if len(lines[i]) > 400 else "")
        entry = f"L{i + 1}: {clipped}" if line_numbers_match_spill else clipped
        sep = ["--"] if (prev_i >= 0 and i > prev_i + 1) else []
        add_len = len(entry) + 1 + (3 if sep else 0)
        if err_used + add_len > error_chars:
            err_lines.append("... (更多错误行已折叠，请读取完整落盘日志)")
            break
        err_lines.extend(sep)
        err_lines.append(entry)
        err_used += add_len
        shown_err_count += 1
        prev_i = i

    omitted_mid = max(0, tail_start_idx - head_end_idx)
    skipped_normal = max(0, omitted_mid - shown_err_count)
    parts: list[str] = [
        f"[输出过长（共 {total_lines} 行 / {total_len} 字符），已按「头部 + 关键错误簇 + 尾部」保真摘要]"
    ]
    if head_lines:
        parts.append("--- 开头 ---")
        parts.append("\n".join(head_lines))
    if err_lines:
        parts.append(f"--- 中间关键错误/失败行（跳过其余 {skipped_normal} 行常规输出）---")
        parts.append("\n".join(err_lines))
    elif omitted_mid > 0:
        parts.append(f"... [已省略中间 {omitted_mid} 行] ...")
    if tail_lines:
        parts.append("--- 结尾 ---")
        parts.append("\n".join(tail_lines))
    if spill_path is not None:
        parts.append(
            f"\n[完整输出共 {total_lines} 行 / {total_len} 字符，已脱敏保存至 {spill_path}；"
            "可用 read_file / search_files 分段精确查看]"
        )
    return "\n".join(parts)


def _digest_command_output(raw_text: str, command: str) -> str:
    """折叠构建与测试噪音（xcodebuild/swift test/pytest/npm test 等），仅保留错误、警告、失败与汇总。"""
    lines = raw_text.splitlines()
    total = len(lines)
    if total <= 30:
        return raw_text

    important_indices: set[int] = set()
    for idx, ln in enumerate(lines):
        if _DIGEST_NOISE_RE.match(ln):
            continue
        if _DIGEST_IMPORTANT_RE.search(ln):
            important_indices.add(idx)
            # 顺带保留错误/失败行后 2 行上下文（如文件名、行号、断言详情）
            if re.search(r"error|failed|failure|traceback|exception|panic", ln, re.IGNORECASE):
                for nxt in range(idx + 1, min(total, idx + 3)):
                    if not _DIGEST_NOISE_RE.match(lines[nxt]):
                        important_indices.add(nxt)

    # 始终保留末尾 15 行（通常是最终汇总或退出原因）
    tail_start = max(0, total - 15)
    for idx in range(tail_start, total):
        if not _DIGEST_NOISE_RE.match(lines[idx]):
            important_indices.add(idx)

    ordered = sorted(important_indices)
    if len(ordered) > 220:
        ordered = ordered[:100] + ordered[-120:]

    digest_lines: list[str] = [f"[digest 模式：已从 {total} 行原始输出中折叠编译噪音，保留 {len(ordered)} 行关键信息]"]
    prev_idx = -1
    for idx in ordered:
        if prev_idx >= 0 and idx > prev_idx + 1:
            skipped = idx - prev_idx - 1
            if skipped >= 3:
                digest_lines.append(f"... （已折叠 {skipped} 行噪音输出） ...")
        digest_lines.append(lines[idx])
        prev_idx = idx
    return "\n".join(digest_lines)


_MAX_PROMOTED_BG_LOG_BYTES = 50 * 1024 * 1024


class _BoundedStreamSink:
    """支持前台有界内存缓冲并在超时转后台时无缝切换为有上限的日志文件直写。"""

    def __init__(
        self,
        max_bytes: int = _MAX_CMD_STREAM_BYTES,
        max_log_bytes: int = _MAX_PROMOTED_BG_LOG_BYTES,
    ) -> None:
        self.max_bytes = max_bytes
        self.max_log_bytes = max_log_bytes
        self.chunks: list[bytes] = []
        self.kept_bytes = 0
        self.total_bytes = 0
        self.truncated = False
        self.log_fp: Any = None
        self.log_lock: threading.Lock | None = None
        self.log_written_bytes = 0
        self.log_capped = False

    def snapshot_bytes(self) -> bytes:
        data = b"".join(self.chunks)
        if len(data) > self.max_bytes:
            data = data[-self.max_bytes:]
            self.truncated = True
        return data

    def attach_log_file(self, fp: Any, lock: threading.Lock, initial_bytes: int = 0) -> None:
        self.log_fp = fp
        self.log_lock = lock
        self.log_written_bytes = max(0, initial_bytes)
        self.chunks.clear()
        self.kept_bytes = 0

    def append(self, chunk: bytes) -> None:
        self.total_bytes += len(chunk)
        if self.log_fp is not None:
            if self.log_capped:
                return
            remaining = self.max_log_bytes - self.log_written_bytes
            to_write = chunk
            hit_cap = False
            if remaining <= 0:
                self.log_capped = True
                return
            if len(chunk) > remaining:
                to_write = chunk[:remaining]
                hit_cap = True
            cap_notice = "\n[后台日志已达 50MB 上限，后续输出已停止写入]\n".encode("utf-8")
            lock = self.log_lock
            try:
                if lock is not None:
                    with lock:
                        self.log_fp.write(to_write)
                        if hit_cap:
                            self.log_fp.write(cap_notice)
                            self.log_capped = True
                        self.log_fp.flush()
                else:
                    self.log_fp.write(to_write)
                    if hit_cap:
                        self.log_fp.write(cap_notice)
                        self.log_capped = True
                    self.log_fp.flush()
                self.log_written_bytes += len(to_write)
            except OSError:
                pass
            return
        self.chunks.append(chunk)
        self.kept_bytes += len(chunk)
        if self.kept_bytes > self.max_bytes:
            self.truncated = True
            while len(self.chunks) > 1 and self.kept_bytes - len(self.chunks[0]) >= self.max_bytes:
                dropped = self.chunks.pop(0)
                self.kept_bytes -= len(dropped)
            if self.kept_bytes > self.max_bytes and len(self.chunks) == 1:
                self.chunks[0] = self.chunks[0][-self.max_bytes:]
                self.kept_bytes = len(self.chunks[0])


async def _drain_stream_to_sink(
    stream: asyncio.StreamReader | None,
    sink: _BoundedStreamSink,
) -> None:
    if stream is None:
        return
    while True:
        chunk = await stream.read(16384)
        if not chunk:
            break
        sink.append(chunk)


async def _watch_promoted_bg_job(
    job_id: str,
    stdout_task: asyncio.Task[Any],
    stderr_task: asyncio.Task[Any],
    log_fp: Any,
) -> None:
    job = _BG_JOBS.get(job_id)
    if not job:
        try:
            log_fp.close()
        except OSError:
            pass
        return
    proc = job["proc"]
    try:
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        rc = await proc.wait()
        job["returncode"] = rc
        cmd_str = str(job.get("command") or "")
        rc_int = int(rc if rc is not None else -1)
        if "commit_gate_sids" in job or "test_gate_sids" in job:
            _record_scoped_command_result(
                cmd_str,
                rc_int,
                commit_sids=list(job.get("commit_gate_sids") or []),
                test_sids=list(job.get("test_gate_sids") or []),
            )
        else:
            fallback_sids = list(job.get("gate_session_ids") or []) or [
                str(job.get("gate_session_id") or job.get("session_id") or "default")
            ]
            for gsid in fallback_sids:
                record_command_result(gsid, cmd_str, rc_int)
    finally:
        try:
            log_fp.close()
        except OSError:
            pass
        job["finished_at"] = time.time()
        job["finished_mono"] = time.monotonic()
        job["done_event"].set()


@mcp.tool(annotations=COMMAND_ANNOTATIONS)
async def run_command(
    command: str = "",
    commands: list[dict[str, Any] | str] | None = None,
    cwd: str = "",
    timeout_seconds: int | None = None,
    background: bool = False,
    interactive: bool = False,
    auto_background: bool = False,
    output_mode: str = "auto",
    max_concurrency: int = 4,
    ctx: Context | None = None,
) -> str:
    """Run local terminal command(s) with safety checks:
    - Single foreground: `command='...'` (`auto_background=True` promotes timeouts to background; `output_mode='digest'` folds build/test noise).
    - Parallel batch (up to 6): `commands=['cmd1', {'command': 'cmd2', 'cwd': '...'}]` (defaults to `output_mode='digest'`, `timeout_seconds=60`).
    - Background job (>30s builds/tests): `command='...'`, `background=True` (or `interactive=True` for stdin). Returns `job_id` immediately; monitor/control via `background_job(action='wait'|'list'|'stop'|'input')`.
    """
    raw_mode = str(output_mode or "auto").strip().lower()
    if raw_mode not in {"auto", "raw", "digest"}:
        return f"错误：不支持的 output_mode='{output_mode}'，仅支持 'auto'、'raw' 或 'digest'。"

    eff_bg = bool(background or interactive)
    if commands is not None:
        if eff_bg or auto_background:
            return "错误：批量 `commands` 不支持 `background=True`/`interactive=True`/`auto_background=True`，请逐条启动后台任务或使用同步并行批量。"
        batch_mode = "digest" if raw_mode == "auto" else raw_mode
        batch_timeout = 60 if timeout_seconds is None else timeout_seconds
        eff_concurrency = max(1, min(_safe_int(max_concurrency, 4), 6))
        return await batch_run_commands(
            commands=commands,
            max_concurrency=eff_concurrency,
            default_cwd=cwd,
            default_timeout_seconds=batch_timeout,
            output_mode=batch_mode,
            ctx=ctx,
        )

    if not str(command or "").strip():
        return "错误：请提供 `command`（单条命令）或 `commands`（最多 6 条并行命令）。"

    if eff_bg:
        return await start_background_command(command=command, cwd=cwd, interactive=interactive, ctx=ctx)

    eff_timeout = 120 if timeout_seconds is None else timeout_seconds
    single_mode = "raw" if str(output_mode or "auto").strip().lower() == "auto" else str(output_mode).strip().lower()

    workdir = _resolve_path(cwd)
    sid, cname = _extract_session_info(ctx)
    perm_err = _check_permission(
        "run_command",
        _summarize_command(command, 100),
        required="command",
        sid=sid,
        cname=cname,
        detail=f"$ {command}\n(cwd: {workdir})",
        project_hint=str(workdir),
    )
    if perm_err:
        return perm_err
    if not workdir.exists() or not workdir.is_dir():
        return f"错误：工作目录不存在或不是文件夹：{workdir}"

    blocked_reason = await validate_command_async(command, workdir)
    if blocked_reason:
        return blocked_reason

    cmd_scopes = _command_gate_scopes(sid, workdir, command)
    commit_sids = cmd_scopes["commit_sids"]
    test_sids = cmd_scopes["test_sids"]
    gate_sid = cmd_scopes["focus_sid"]
    cmd_gate_msgs: list[str] = []
    for gsid in commit_sids:
        cmd_gate_ok, g_msg = check_before_command(gsid, command)
        if not cmd_gate_ok:
            return g_msg + _collect_bg_job_notifications(sid, gate_sid=gsid)
        if g_msg:
            cmd_gate_msgs.append(g_msg)
    cmd_gate_msg = "".join(cmd_gate_msgs)

    mode_clean = single_mode
    if mode_clean not in {"raw", "digest"}:
        return f"错误：不支持的 output_mode='{output_mode}'，仅支持 'auto'、'raw' 或 'digest'。"

    approval_err = await _wait_high_risk_approval_if_needed("run_command", command, workdir, sid, cname)
    if approval_err:
        return approval_err

    timeout_seconds = max(1, min(eff_timeout, 600))
    env = _build_dev_env()
    t0 = time.monotonic()

    try:
        proc = await asyncio.create_subprocess_exec(
            *_shell_argv(command, cwd=str(workdir)),
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_group_kwargs(),
        )
    except OSError as exc:
        return f"错误：执行命令失败：{exc}"
    _remember_gate_scope(sid, gate_sid)
    for gsid in commit_sids:
        consume_commit_bypass(gsid, command)

    out_sink = _BoundedStreamSink()
    err_sink = _BoundedStreamSink()
    stdout_task = asyncio.create_task(_drain_stream_to_sink(proc.stdout, out_sink))
    stderr_task = asyncio.create_task(_drain_stream_to_sink(proc.stderr, err_sink))
    wait_task = asyncio.create_task(proc.wait())

    _done_tasks, pending_tasks = await asyncio.wait(
        {stdout_task, stderr_task, wait_task},
        timeout=timeout_seconds,
        return_when=asyncio.ALL_COMPLETED,
    )
    if pending_tasks:
        if not wait_task.done():
            wait_task.cancel()
            try:
                await wait_task
            except asyncio.CancelledError:
                pass
        # 超时且开启 auto_background：无缝转为后台任务，不强杀子进程（stdout_task/stderr_task 保持存活）
        if auto_background:
            promoted_job_id = ""
            async with _get_bg_start_lock():
                running_count = sum(1 for j in _BG_JOBS.values() if j.get("finished_at") is None)
                if running_count < _MAX_RUNNING_BG_JOBS:
                    _prune_old_bg_jobs()
                    promoted_job_id = "bg-" + secrets.token_hex(4)
                    log_fp = tempfile.NamedTemporaryFile(
                        mode="wb",
                        prefix=f"web_ai_{promoted_job_id}_",
                        suffix=".log",
                        delete=False,
                    )
                    log_path = log_fp.name
                    try:
                        init_out = out_sink.snapshot_bytes()
                        init_err = err_sink.snapshot_bytes()
                        if init_out:
                            log_fp.write(init_out)
                        if init_err:
                            if init_out and not init_out.endswith(b"\n"):
                                log_fp.write(b"\n")
                            log_fp.write(init_err)
                        log_fp.flush()
                        file_lock = threading.Lock()
                        init_total = len(init_out) + len(init_err)
                        out_sink.attach_log_file(log_fp, file_lock, initial_bytes=init_total)
                        err_sink.attach_log_file(log_fp, file_lock, initial_bytes=init_total)
                    except Exception:
                        try:
                            log_fp.close()
                        except OSError:
                            pass
                        try:
                            os.unlink(log_path)
                        except OSError:
                            pass
                        raise

                    now_wall = time.time()
                    now_mono = time.monotonic()
                    done_event = asyncio.Event()
                    job_profile = _classify_bg_job_profile(command)
                    _BG_JOBS[promoted_job_id] = {
                        "job_id": promoted_job_id,
                        "session_id": sid,
                        "gate_session_id": gate_sid,
                        "commit_gate_sids": list(commit_sids),
                        "test_gate_sids": list(test_sids),
                        "command": command,
                        "cwd": str(workdir),
                        "activity_group": activity_group_key("start_background_command", project_hint=str(workdir)),
                        "activity_scope": activity_scope_identity(str(workdir)),
                        "pid": proc.pid,
                        "proc": proc,
                        "log_path": log_path,
                        "interactive": False,
                        "started_at": now_wall - max(0.0, now_mono - t0),
                        "started_mono": t0,
                        "last_output_size": len(init_out) + len(init_err),
                        "last_output_mono": now_mono,
                        "last_stall_warn_mono": 0.0,
                        "notified_finished": False,
                        "finished_at": None,
                        "finished_mono": 0.0,
                        "returncode": None,
                        "done_event": done_event,
                        **job_profile,
                    }
                    watch_task = asyncio.create_task(
                        _watch_promoted_bg_job(promoted_job_id, stdout_task, stderr_task, log_fp)
                    )
                    _BG_TASKS.add(watch_task)
                    watch_task.add_done_callback(_BG_TASKS.discard)

            if promoted_job_id:
                short_cmd = _summarize_command(command, 100)
                dur_ms = max(0, int((time.monotonic() - t0) * 1000))
                await asyncio.to_thread(
                    record_activity,
                    "run_command",
                    short_cmd,
                    f"超时自动转后台 ({promoted_job_id}, PID {proc.pid})",
                    category="mutation",
                    detail=f"$ {command}\n(cwd: {workdir})\njob_id: {promoted_job_id}, pid: {proc.pid}",
                    status="ok",
                    session_id=sid,
                    client_name=cname,
                    project_hint=str(workdir),
                    group_key=_background_activity_group(_BG_JOBS[promoted_job_id]),
                    duration_ms=dur_ms,
                )
                return (
                    f"命令运行超过 {timeout_seconds} 秒，已无缝转为后台任务：{promoted_job_id}（PID {proc.pid}，未终止进程）。\n"
                    f"工作目录：{workdir}\n"
                    f"可先处理其他独立工作，或调用 background_job(action=\"wait\", job_id=\"{promoted_job_id}\") 查看实时日志与结果。"
                    + _collect_bg_job_notifications(sid, gate_sid=gate_sid)
                )

        await asyncio.to_thread(_kill_process_tree, proc.pid, proc, force=True)
        try:
            await asyncio.wait_for(
                asyncio.gather(stdout_task, stderr_task, return_exceptions=True),
                timeout=5,
            )
        except Exception:
            for t in (stdout_task, stderr_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        stdout_bytes = out_sink.snapshot_bytes()
        stderr_bytes = err_sink.snapshot_bytes()
        partial_out = redact_secrets(
            stdout_bytes.decode("utf-8", errors="replace")
            + ("\n" + stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else "")
        )
        if len(partial_out) > 4000:
            partial_out = partial_out[-4000:]
        short_cmd = _summarize_command(command, 100)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        await asyncio.to_thread(
            record_activity,
            "run_command",
            short_cmd,
            f"超时（>{timeout_seconds}s）",
            category="mutation",
            detail=f"$ {command}\n(cwd: {workdir})\n\n{partial_out}",
            status="error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
            duration_ms=dur_ms,
        )
        timeout_notice = _record_scoped_command_result(
            command,
            124,
            commit_sids=commit_sids,
            test_sids=test_sids,
        )
        return (
            f"命令超时（超过 {timeout_seconds} 秒被终止）。\n"
            f"工作目录：{workdir}\n"
            f"最后输出：\n{partial_out}{cmd_gate_msg}{timeout_notice}"
            + _collect_bg_job_notifications(sid, gate_sid=gate_sid)
        )

    stdout_bytes = out_sink.snapshot_bytes()
    stderr_bytes = err_sink.snapshot_bytes()
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    if out_sink.truncated:
        stdout_text = f"[stdout 总计 {_human_size(out_sink.total_bytes)}，内存缓冲仅保留末尾 {_human_size(len(stdout_bytes))}]\n" + stdout_text
    if err_sink.truncated:
        stderr_text = f"[stderr 总计 {_human_size(err_sink.total_bytes)}，内存缓冲仅保留末尾 {_human_size(len(stderr_bytes))}]\n" + stderr_text

    combined = ""
    if stdout_text:
        combined += stdout_text
    if stderr_text:
        if combined and not combined.endswith("\n"):
            combined += "\n"
        combined += f"[stderr]\n{stderr_text}"
    combined_redacted = redact_secrets(combined)
    raw_total_len = len(combined_redacted)
    raw_total_lines = combined_redacted.count("\n") + (1 if combined_redacted and not combined_redacted.endswith("\n") else 0)
    spill_path: Path | None = None

    if mode_clean == "digest" and combined_redacted:
        digested = _digest_command_output(combined_redacted, command)
        need_spill = (raw_total_len > 16000 and len(digested) < raw_total_len) or (len(digested) > MAX_COMMAND_OUTPUT_CHARS)
        if need_spill:
            spill_path = await asyncio.to_thread(_write_command_spill_log, combined_redacted)
        combined = digested
        if len(combined) > MAX_COMMAND_OUTPUT_CHARS:
            combined = _format_bounded_command_output(
                combined,
                spill_path=spill_path,
                raw_total_lines=raw_total_lines,
                raw_total_len=raw_total_len,
                line_numbers_match_spill=False,
            )
        elif spill_path is not None:
            combined += f"\n\n[完整原始输出共 {raw_total_lines} 行 / {raw_total_len} 字符，已脱敏保存至 {spill_path}；可用 read_file / search_files 查看细节]"
    else:
        combined = combined_redacted
        if raw_total_len > MAX_COMMAND_OUTPUT_CHARS:
            spill_path = await asyncio.to_thread(_write_command_spill_log, combined_redacted)
            combined = _format_bounded_command_output(
                combined_redacted,
                spill_path=spill_path,
                raw_total_lines=raw_total_lines,
                raw_total_len=raw_total_len,
            )

    short_cmd = _summarize_command(command, 100)
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    await asyncio.to_thread(
        record_activity,
        "run_command",
        short_cmd,
        f"退出码 {proc.returncode}" + (" · digest" if mode_clean == "digest" else ""),
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})\n\n{combined[:6000]}",
        status="ok" if proc.returncode == 0 else "error",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
        duration_ms=dur_ms,
    )
    cmd_post_notice = _record_scoped_command_result(
        command,
        int(proc.returncode or 0),
        commit_sids=commit_sids,
        test_sids=test_sids,
    )
    cmd_action_rule = match_action_rules("command", command, sid)
    return (
        f"退出码：{proc.returncode}\n"
        f"工作目录：{workdir}\n"
        f"{combined.strip() if combined.strip() else '(无输出)'}"
        f"{cmd_gate_msg}{cmd_post_notice}{cmd_action_rule}"
        + _collect_bg_job_notifications(sid, gate_sid=gate_sid)
    )


_MAX_BATCH_COMMANDS = 6
_MAX_BATCH_CMD_CONCURRENCY = 4
_MAX_BATCH_CMD_OUTPUT_CHARS = 36000
_MAX_BATCH_CMD_TIMEOUT_SECONDS = 80
_BATCH_CMD_OVERALL_DEADLINE = 85.0


async def _cleanup_subprocess_and_tasks(
    proc: asyncio.subprocess.Process,
    stdout_task: asyncio.Task[Any],
    stderr_task: asyncio.Task[Any],
    wait_task: asyncio.Task[Any],
) -> None:
    """Kill process tree, reap child, and cleanly cancel/await stream drain tasks."""
    if not wait_task.done():
        wait_task.cancel()
        try:
            await wait_task
        except asyncio.CancelledError:
            pass
    await asyncio.to_thread(_kill_process_tree, proc.pid, proc, force=True)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass
    try:
        await asyncio.wait_for(
            asyncio.gather(stdout_task, stderr_task, return_exceptions=True),
            timeout=5.0,
        )
    except Exception:
        for t in (stdout_task, stderr_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)


async def _execute_command_structured(
    *,
    command: str,
    workdir: Path,
    timeout_seconds: int,
    output_mode: str = "digest",
    max_output_chars: int = MAX_COMMAND_OUTPUT_CHARS,
) -> dict[str, Any]:
    """Execute a pre-validated command and return structured status, redacted/digested output, and timing."""
    env = _build_dev_env()
    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *_shell_argv(command, cwd=str(workdir)),
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_group_kwargs(),
        )
    except OSError as exc:
        return {
            "returncode": -1,
            "timed_out": False,
            "spawn_error": True,
            "duration_ms": max(0, int((time.monotonic() - t0) * 1000)),
            "output": f"错误：执行命令失败：{exc}",
        }

    out_sink = _BoundedStreamSink()
    err_sink = _BoundedStreamSink()
    stdout_task = asyncio.create_task(_drain_stream_to_sink(proc.stdout, out_sink))
    stderr_task = asyncio.create_task(_drain_stream_to_sink(proc.stderr, err_sink))
    wait_task = asyncio.create_task(proc.wait())

    try:
        _done, pending = await asyncio.wait(
            {stdout_task, stderr_task, wait_task},
            timeout=timeout_seconds,
            return_when=asyncio.ALL_COMPLETED,
        )
    except asyncio.CancelledError:
        await _cleanup_subprocess_and_tasks(proc, stdout_task, stderr_task, wait_task)
        raise

    if pending:
        await _cleanup_subprocess_and_tasks(proc, stdout_task, stderr_task, wait_task)
        stdout_bytes = out_sink.snapshot_bytes()
        stderr_bytes = err_sink.snapshot_bytes()
        partial_out = redact_secrets(
            stdout_bytes.decode("utf-8", errors="replace")
            + ("\n" + stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else "")
        )
        cap = min(4000, max_output_chars)
        if len(partial_out) > cap:
            partial_out = partial_out[-cap:]
        return {
            "returncode": -1,
            "timed_out": True,
            "spawn_error": False,
            "duration_ms": max(0, int((time.monotonic() - t0) * 1000)),
            "output": f"命令超时（超过 {timeout_seconds} 秒被终止）。\n最后输出：\n{partial_out or '(无输出)'}",
        }

    stdout_bytes = out_sink.snapshot_bytes()
    stderr_bytes = err_sink.snapshot_bytes()
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    if out_sink.truncated:
        stdout_text = f"[stdout 总计 {_human_size(out_sink.total_bytes)}，内存缓冲仅保留末尾 {_human_size(len(stdout_bytes))}]\n" + stdout_text
    if err_sink.truncated:
        stderr_text = f"[stderr 总计 {_human_size(err_sink.total_bytes)}，内存缓冲仅保留末尾 {_human_size(len(stderr_bytes))}]\n" + stderr_text

    combined = stdout_text
    if stderr_text:
        if combined and not combined.endswith("\n"):
            combined += "\n"
        combined += f"[stderr]\n{stderr_text}"
    combined_redacted = redact_secrets(combined)
    raw_total_len = len(combined_redacted)
    raw_total_lines = combined_redacted.count("\n") + (1 if combined_redacted and not combined_redacted.endswith("\n") else 0)
    spill_path: Path | None = None
    eff_cap = max(2000, min(max_output_chars, MAX_COMMAND_OUTPUT_CHARS))
    head_c = max(600, int(eff_cap * 0.22))
    err_c = max(800, int(eff_cap * 0.42))
    tail_c = max(600, int(eff_cap * 0.36))

    if output_mode == "digest" and combined_redacted:
        digested = _digest_command_output(combined_redacted, command)
        need_spill = (raw_total_len > 16000 and len(digested) < raw_total_len) or (len(digested) > eff_cap)
        if need_spill:
            spill_path = await asyncio.to_thread(_write_command_spill_log, combined_redacted)
        out_text = digested
        if len(out_text) > eff_cap:
            out_text = _format_bounded_command_output(
                out_text,
                spill_path=spill_path,
                raw_total_lines=raw_total_lines,
                raw_total_len=raw_total_len,
                head_chars=head_c,
                error_chars=err_c,
                tail_chars=tail_c,
                line_numbers_match_spill=False,
            )
        elif spill_path is not None:
            out_text += f"\n\n[完整原始输出共 {raw_total_lines} 行 / {raw_total_len} 字符，已脱敏保存至 {spill_path}；可用 read_file / search_files 查看细节]"
    else:
        out_text = combined_redacted
        if raw_total_len > eff_cap:
            spill_path = await asyncio.to_thread(_write_command_spill_log, combined_redacted)
            out_text = _format_bounded_command_output(
                combined_redacted,
                spill_path=spill_path,
                raw_total_lines=raw_total_lines,
                raw_total_len=raw_total_len,
                head_chars=head_c,
                error_chars=err_c,
                tail_chars=tail_c,
            )

    return {
        "returncode": int(proc.returncode if proc.returncode is not None else -1),
        "timed_out": False,
        "spawn_error": False,
        "duration_ms": max(0, int((time.monotonic() - t0) * 1000)),
        "output": out_text.strip() if out_text.strip() else "(无输出)",
    }


async def batch_run_commands(
    commands: list[dict[str, Any] | str],
    max_concurrency: int = 4,
    default_cwd: str = "",
    default_timeout_seconds: int = 60,
    output_mode: str = "digest",
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into run_command(commands=...) in v2.0.0)."""
    t0 = time.monotonic()
    sid, cname = _extract_session_info(ctx)
    if not isinstance(commands, list) or not commands:
        return "错误：commands 必须是非空数组（最多 6 条命令）。"
    if len(commands) > _MAX_BATCH_COMMANDS:
        return f"错误：单次 run_command(commands=...) 最多支持 {_MAX_BATCH_COMMANDS} 条命令，当前传入 {len(commands)} 条。"

    default_mode = str(output_mode or "digest").strip().lower()
    if default_mode not in {"raw", "digest"}:
        return f"错误：不支持的 output_mode='{output_mode}'，仅支持 'raw' 或 'digest'。"

    eff_conc = max(1, min(_safe_int(max_concurrency, _MAX_BATCH_CMD_CONCURRENCY), _MAX_BATCH_CMD_CONCURRENCY))
    eff_default_timeout = max(1, min(_safe_int(default_timeout_seconds, 60), _MAX_BATCH_CMD_TIMEOUT_SECONDS))

    specs: list[dict[str, Any]] = []
    for idx, item in enumerate(commands, start=1):
        if isinstance(item, str):
            cmd_str = item.strip()
            item_cwd = default_cwd
            item_timeout = eff_default_timeout
            item_mode = default_mode
            item_label = ""
        elif isinstance(item, dict):
            cmd_str = str(item.get("command") or "").strip()
            item_cwd = str(item.get("cwd") or default_cwd)
            item_timeout = max(1, min(_safe_int(item.get("timeout_seconds"), eff_default_timeout), _MAX_BATCH_CMD_TIMEOUT_SECONDS))
            item_mode = str(item.get("output_mode") or default_mode).strip().lower()
            item_label = str(item.get("label") or "").strip()
        else:
            return f"错误：第 {idx} 项不是字符串或对象。"
        if not cmd_str:
            return f"错误：第 {idx} 项缺少非空 command。"
        if item_mode not in {"raw", "digest"}:
            return f"错误：第 {idx} 项的 output_mode='{item_mode}' 无效，仅支持 'raw' 或 'digest'。"
        workdir = _resolve_path(item_cwd)
        if not workdir.exists() or not workdir.is_dir():
            return f"错误：第 {idx} 项的工作目录不存在或不是文件夹：{workdir}"
        specs.append(
            {
                "idx": idx,
                "command": cmd_str,
                "workdir": workdir,
                "timeout_seconds": item_timeout,
                "output_mode": item_mode,
                "label": item_label or _summarize_command(cmd_str, 70),
            }
        )

    # Pre-flight permission, safety, and sequential high-risk approval checks before spawning any subprocess
    summary_targets = " ; ".join(_summarize_command(s["command"], 40) for s in specs)
    detail_lines = "\n".join(f"[{s['idx']}] $ {s['command']} (cwd: {s['workdir']})" for s in specs)
    perm_err = _check_permission(
        "batch_run_commands",
        summary_targets[:120],
        required="command",
        sid=sid,
        cname=cname,
        detail=detail_lines,
        project_hints=[str(spec["workdir"]) for spec in specs],
    )
    if perm_err:
        return perm_err

    batch_gate_msgs: list[str] = []
    bypass_claimed_sids: set[str] = set()
    for s in specs:
        blocked = await validate_command_async(s["command"], s["workdir"])
        if blocked:
            return f"第 {s['idx']} 项（{s['label']}）{blocked}"
        s_scopes = _command_gate_scopes(sid, s["workdir"], s["command"])
        s["commit_sids"] = s_scopes["commit_sids"]
        s["test_sids"] = s_scopes["test_sids"]
        s["gate_sid"] = s_scopes["focus_sid"]
        for s_gsid in s["commit_sids"]:
            g_ok, g_msg = check_before_command(
                s_gsid,
                s["command"],
                ignore_bypass=(s_gsid in bypass_claimed_sids),
            )
            if not g_ok:
                return f"第 {s['idx']} 项（{s['label']}）{g_msg}" + _collect_bg_job_notifications(sid, gate_sid=s_gsid)
            if g_msg:
                batch_gate_msgs.append(g_msg)
                if "[提交门禁 · 应急放行]" in g_msg:
                    bypass_claimed_sids.add(s_gsid)

    for s in specs:
        approval_err = await _wait_high_risk_approval_if_needed(
            "batch_run_commands", s["command"], s["workdir"], sid, cname
        )
        if approval_err:
            return f"第 {s['idx']} 项（{s['label']}）{approval_err}"

    if specs:
        _remember_gate_scope(sid, specs[-1]["gate_sid"])

    per_cmd_budget = max(3000, min(MAX_COMMAND_OUTPUT_CHARS, _MAX_BATCH_CMD_OUTPUT_CHARS // len(specs)))
    sem = asyncio.Semaphore(eff_conc)
    batch_deadline = time.monotonic() + _BATCH_CMD_OVERALL_DEADLINE

    async def _run_one(spec: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            remaining = batch_deadline - time.monotonic()
            if remaining < 1.0:
                return {
                    **spec,
                    "returncode": -1,
                    "timed_out": True,
                    "batch_deadline_exceeded": True,
                    "effective_timeout": int(_BATCH_CMD_OVERALL_DEADLINE),
                    "spawn_error": False,
                    "duration_ms": 0,
                    "output": f"批次总超时（>{int(_BATCH_CMD_OVERALL_DEADLINE)}s），未启动该命令。",
                }
            eff_item_timeout = max(1, min(spec["timeout_seconds"], int(remaining)))
            for gsid in spec.get("commit_sids") or []:
                consume_commit_bypass(gsid, spec["command"])
            try:
                res = await _execute_command_structured(
                    command=spec["command"],
                    workdir=spec["workdir"],
                    timeout_seconds=eff_item_timeout,
                    output_mode=spec["output_mode"],
                    max_output_chars=per_cmd_budget,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                res = {
                    "returncode": -1,
                    "timed_out": False,
                    "spawn_error": True,
                    "duration_ms": 0,
                    "output": f"错误：内部执行异常：{exc}",
                }
            return {
                **spec,
                **res,
                "effective_timeout": eff_item_timeout,
                "batch_deadline_exceeded": False,
            }

    tasks = [asyncio.create_task(_run_one(s)) for s in specs]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    total_ms = max(0, int((time.monotonic() - t0) * 1000))
    ok_count = sum(1 for r in results if r["returncode"] == 0 and not r["timed_out"] and not r["spawn_error"])
    fail_count = len(results) - ok_count

    sections: list[str] = [
        f"批量并行命令完成：共 {len(results)} 条，成功 {ok_count} / 失败 {fail_count}（并发度 {min(eff_conc, len(results))}，总耗时 {total_ms}ms）"
    ]
    post_notices: list[str] = []
    for r in results:
        if r["returncode"] == 0 and not r["timed_out"] and not r["spawn_error"]:
            status_tag = "退出码 0"
        elif r.get("batch_deadline_exceeded"):
            status_tag = f"批次总超时 >{int(_BATCH_CMD_OVERALL_DEADLINE)}s（未启动）"
        elif r["timed_out"]:
            status_tag = f"超时 >{r.get('effective_timeout', r['timeout_seconds'])}s"
        else:
            status_tag = f"退出码 {r['returncode']}"
        sections.append(
            f"\n### [{r['idx']}] {r['label']}（{status_tag}，耗时 {r['duration_ms']}ms）\n"
            f"工作目录：{r['workdir']}\n"
            f"{r['output']}"
        )
        if not r.get("batch_deadline_exceeded") and not r.get("spawn_error"):
            eff_rc = 124 if r["timed_out"] else int(r["returncode"])
            n_msg = _record_scoped_command_result(
                r["command"],
                eff_rc,
                commit_sids=r.get("commit_sids") or [],
                test_sids=r.get("test_sids") or [],
            )
            if n_msg:
                post_notices.append(n_msg)
            a_msg = match_action_rules("command", r["command"], sid)
            if a_msg:
                post_notices.append(a_msg)

    await asyncio.to_thread(
        record_activity,
        "batch_run_commands",
        summary_targets[:100],
        f"{len(results)} 条并行（成功 {ok_count} / 失败 {fail_count}，{total_ms}ms）",
        category="mutation",
        detail=detail_lines + "\n\n" + "\n".join(sections[1:])[:5000],
        status="ok" if fail_count == 0 else "error",
        session_id=sid,
        client_name=cname,
        project_hints=[str(spec["workdir"]) for spec in specs],
        duration_ms=total_ms,
    )
    return "\n".join(sections) + "".join(batch_gate_msgs) + "".join(post_notices) + _collect_bg_job_notifications(
        sid,
        gate_sid=specs[-1]["gate_sid"] if specs else "",
    )


_BG_JOBS: dict[str, dict[str, Any]] = {}
_BG_TASKS: set[asyncio.Task[Any]] = set()
_MAX_BG_JOBS = 30
try:
    _BG_STALL_SECONDS = max(30, int(os.environ.get("MCP_BG_STALL_SECONDS", "180")))
except ValueError:
    _BG_STALL_SECONDS = 180


def _refresh_bg_job_output_activity(job: dict[str, Any], now_mono: float) -> float:
    """Check background job log growth using st_size + st_mtime and return real silence seconds."""
    try:
        st = Path(job["log_path"]).stat()
        cur_size = st.st_size
        st_mtime = st.st_mtime
    except OSError:
        cur_size = int(job.get("last_output_size", 0))
        st_mtime = None
    prev_size = int(job.get("last_output_size", 0))
    if cur_size > prev_size:
        max_idle = max(0.0, now_mono - float(job.get("started_mono", now_mono)))
        if st_mtime is not None:
            mtime_idle = max(0.0, time.time() - st_mtime)
            real_idle = min(mtime_idle, max_idle)
        else:
            real_idle = 0.0
        job["last_output_size"] = cur_size
        job["last_output_mono"] = now_mono - real_idle
        # Any confirmed fresh output ends the preceding activity-stall
        # generation, even when the observation came from the dashboard.
        job.pop("activity_stall_reported", None)
        if real_idle < _BG_STALL_SECONDS:
            job["last_stall_warn_mono"] = 0.0
        return real_idle
    if cur_size < prev_size:
        job["last_output_size"] = cur_size
    last_mono = float(job.get("last_output_mono", job.get("started_mono", now_mono)))
    return max(0.0, now_mono - last_mono)


_HEAVY_BG_CMD_RE = re.compile(
    r"(?:^|[\s;&|/\"'])(?:xcodebuild|swift\s+(?:test|build)|fastlane|gradle|gradlew|mvn"
    r"|cargo\s+(?:build|test|check)|docker\s+build|pod\s+install|brew\s+(?:install|upgrade)"
    r"|xcrun\s+(?:simctl|devicectl)|pytest|jest|vitest|playwright)(?:$|[\s;&|\"'])",
    re.IGNORECASE,
)


def _classify_bg_job_profile(command: str) -> dict[str, Any]:
    """Classify a background command into heavy (long build/test) vs normal profile."""
    if _HEAVY_BG_CMD_RE.search(command or ""):
        return {
            "profile": "heavy",
            "profile_label": "长耗时构建/测试",
            "recommended_wait": 45,
            "stall_seconds": max(_BG_STALL_SECONDS, 360),
            "running_tail_lines": 25,
        }
    return {
        "profile": "normal",
        "profile_label": "常规后台任务",
        "recommended_wait": 25,
        "stall_seconds": _BG_STALL_SECONDS,
        "running_tail_lines": 35,
    }


def _collect_bg_job_notifications(
    session_id: str = "",
    exclude_job_id: str = "",
    exclude_job_ids: set[str] | None = None,
    gate_sid: str = "",
    include_heartbeat: bool = True,
    output_bytes: int = 0,
) -> str:
    """Build piggyback completion/stall notices for background jobs + unread mid-turn steering notes + gate heartbeat + long-session handoff budget warning."""
    steering_notice = consume_steering_notes(session_id)
    eff_gate_sid = gate_sid or _get_last_gate_sid(session_id)
    heartbeat = format_heartbeat(eff_gate_sid) if include_heartbeat else ""
    budget_notice = (
        record_session_tool_output(session_id, output_bytes=output_bytes, gate_sid=eff_gate_sid)
        if output_bytes > 0
        else ""
    )
    if not _BG_JOBS:
        return steering_notice + budget_notice + heartbeat
    excluded = set(exclude_job_ids) if exclude_job_ids else set()
    if exclude_job_id:
        excluded.add(exclude_job_id)
    now_wall = time.time()
    now_mono = time.monotonic()
    notices: list[str] = []
    for job in list(_BG_JOBS.values()):
        jid = str(job.get("job_id") or "")
        if not jid or jid in excluded:
            continue
        job_sid = str(job.get("session_id") or "default")
        req_sid = session_id or "default"
        if job_sid != "default" and req_sid != job_sid:
            continue
        short_cmd = _summarize_command(str(job.get("command") or ""), 60)
        if job.get("finished_at") is not None:
            if not job.get("notified_finished"):
                job["notified_finished"] = True
                elapsed = max(0, int(float(job["finished_at"]) - float(job["started_at"])))
                rc = job.get("returncode")
                state = "成功完成" if rc == 0 else f"异常结束（退出码 {rc}）"
                notices.append(
                    f"[后台任务通知] {jid} 已{state}（耗时 {elapsed}s，命令：{short_cmd}），"
                    f"请调用 background_job(action=\"wait\", job_id=\"{jid}\", timeout_seconds=0) 读取完整日志结果。"
                )
        else:
            idle = _refresh_bg_job_output_activity(job, now_mono)
            stall_limit = int(job.get("stall_seconds") or _BG_STALL_SECONDS)
            last_warn = float(job.get("last_stall_warn_mono", 0.0))
            if idle >= stall_limit and (last_warn == 0.0 or (now_mono - last_warn) >= stall_limit):
                job["last_stall_warn_mono"] = now_mono
                elapsed = max(0, int(now_wall - float(job["started_at"])))
                notices.append(
                    f"[⚠️ 后台任务疑似卡住] {jid} 已连续 {int(idle)}s 无新日志输出（总耗时 {elapsed}s，命令：{short_cmd}），"
                    f"建议调用 background_job(action=\"wait\", job_id=\"{jid}\", timeout_seconds=0) 检查状态或 background_job(action=\"stop\", job_id=\"{jid}\") 终止。"
                )
    bg_part = ("\n\n" + "\n".join(notices)) if notices else ""
    return bg_part + steering_notice + budget_notice + heartbeat


def _cleanup_bg_jobs_on_exit() -> None:
    for job in list(_BG_JOBS.values()):
        proc = job.get("proc")
        if proc is not None and proc.returncode is None:
            _kill_process_tree(proc.pid, proc, force=(sys.platform == "win32"))
        log_path = job.get("log_path")
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass


atexit.register(_cleanup_bg_jobs_on_exit)


def _shell_argv(command: str, *, cwd: str | None = None) -> list[str]:
    """Return platform-appropriate shell argv for running a local command."""
    if sys.platform == "win32":
        ps = shutil.which("pwsh") or shutil.which("powershell") or shutil.which("powershell.exe")
        if ps:
            utf8_cmd = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$OutputEncoding = [System.Text.Encoding]::UTF8; "
                + command
            )
            return [ps, "-NoProfile", "-NonInteractive", "-Command", utf8_cmd]
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", command]
    for sh in ("/bin/zsh", "/bin/bash", "/bin/sh"):
        if Path(sh).is_file():
            return wrap_command_argv([sh, "-c", command], workspace_dir=cwd)
    return wrap_command_argv(["sh", "-c", command], workspace_dir=cwd)


def _subprocess_group_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {"start_new_session": True}


def _kill_process_tree(pid: int | None, proc: Any, *, force: bool = True) -> None:
    """Terminate a subprocess and all of its children across macOS, Linux, and Windows."""
    if sys.platform == "win32":
        if not force:
            ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
            if ctrl_break is not None:
                try:
                    proc.send_signal(ctrl_break)
                    return
                except OSError:
                    pass
        if pid:
            try:
                args = ["taskkill", "/F", "/T", "/PID", str(pid)] if force else ["taskkill", "/T", "/PID", str(pid)]
                res = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                if res.returncode == 0:
                    return
            except Exception:
                pass
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass
        return

    sig = signal.SIGKILL if force else signal.SIGTERM
    if pid:
        try:
            os.killpg(pid, sig)
            return
        except OSError:
            pass
    try:
        if force:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


_WIN_CRITICAL_ENV_KEYS = {"PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR"}


def _build_dev_env(include_secrets: bool = True) -> dict[str, str]:
    env = os.environ.copy()
    # Inject isolated local secrets while preventing override of critical OS/loader variables
    if include_secrets:
        for k, v in get_secret_env().items():
            if k.upper() in _WIN_CRITICAL_ENV_KEYS:
                continue
            env[k] = v
    if sys.platform == "win32":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    else:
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
        env["PATH"] = os.pathsep.join(extra_paths + ([current_path] if current_path else []))
    return env


_MAX_RUNNING_BG_JOBS = 10
_BG_JOB_GRACE_SECONDS = 60
_HARD_MAX_BG_JOBS = _MAX_BG_JOBS * 3
_BG_START_LOCK: asyncio.Lock | None = None


def _get_bg_start_lock() -> asyncio.Lock:
    global _BG_START_LOCK
    if _BG_START_LOCK is None:
        _BG_START_LOCK = asyncio.Lock()
    return _BG_START_LOCK


def _prune_old_bg_jobs() -> None:
    if len(_BG_JOBS) < _MAX_BG_JOBS:
        return
    now_mono = time.monotonic()
    # First prune finished jobs past the 60s grace window, ordered by finish time
    expired = [
        (jid, job)
        for jid, job in _BG_JOBS.items()
        if job.get("finished_at") is not None
        and (now_mono - float(job.get("finished_mono", 0.0))) >= _BG_JOB_GRACE_SECONDS
    ]
    expired.sort(key=lambda item: float(item[1].get("finished_mono", 0.0)))
    while len(_BG_JOBS) >= _MAX_BG_JOBS and expired:
        old_id, old_job = expired.pop(0)
        _BG_JOBS.pop(old_id, None)
        log_path = old_job.get("log_path")
        if log_path:
            try:
                Path(log_path).unlink(missing_ok=True)
            except OSError:
                pass

    # Hard cap to prevent unbounded growth during bursts of short-lived jobs
    if len(_BG_JOBS) >= _HARD_MAX_BG_JOBS:
        any_finished = [
            (jid, job)
            for jid, job in _BG_JOBS.items()
            if job.get("finished_at") is not None
        ]
        any_finished.sort(key=lambda item: float(item[1].get("finished_mono", 0.0)))
        while len(_BG_JOBS) >= _HARD_MAX_BG_JOBS and any_finished:
            old_id, old_job = any_finished.pop(0)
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
        cmd_str = str(job.get("command") or "")
        rc_int = int(rc if rc is not None else -1)
        if "commit_gate_sids" in job or "test_gate_sids" in job:
            _record_scoped_command_result(
                cmd_str,
                rc_int,
                commit_sids=list(job.get("commit_gate_sids") or []),
                test_sids=list(job.get("test_gate_sids") or []),
            )
        else:
            fallback_sids = list(job.get("gate_session_ids") or []) or [
                str(job.get("gate_session_id") or job.get("session_id") or "default")
            ]
            for gsid in fallback_sids:
                record_command_result(gsid, cmd_str, rc_int)
    finally:
        job["finished_at"] = time.time()
        job["finished_mono"] = time.monotonic()
        job["done_event"].set()


async def start_background_command(
    command: str,
    cwd: str = "",
    interactive: bool = False,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into run_command(background=True) in v2.0.0)."""
    workdir = _resolve_path(cwd)
    sid, cname = _extract_session_info(ctx)
    perm_err = _check_permission(
        "start_background_command",
        _summarize_command(command, 100),
        required="command",
        sid=sid,
        cname=cname,
        detail=f"$ {command}\n(cwd: {workdir})",
        project_hint=str(workdir),
    )
    if perm_err:
        return perm_err
    if not workdir.exists() or not workdir.is_dir():
        return f"错误：工作目录不存在或不是文件夹：{workdir}"

    blocked_reason = await validate_command_async(command, workdir)
    if blocked_reason:
        return blocked_reason

    cmd_scopes = _command_gate_scopes(sid, workdir, command)
    commit_sids = cmd_scopes["commit_sids"]
    test_sids = cmd_scopes["test_sids"]
    gate_sid = cmd_scopes["focus_sid"]
    cmd_gate_msgs: list[str] = []
    for gsid in commit_sids:
        cmd_gate_ok, _msg = check_before_command(gsid, command)
        if not cmd_gate_ok:
            return _msg + _collect_bg_job_notifications(sid, gate_sid=gsid)
        if _msg:
            cmd_gate_msgs.append(_msg)
    cmd_gate_msg = "".join(cmd_gate_msgs)

    approval_err = await _wait_high_risk_approval_if_needed("start_background_command", command, workdir, sid, cname)
    if approval_err:
        return approval_err

    async with _get_bg_start_lock():
        running_count = sum(1 for j in _BG_JOBS.values() if j.get("finished_at") is None)
        if running_count >= _MAX_RUNNING_BG_JOBS:
            return (
                f"错误：当前运行中的后台任务已达上限（{_MAX_RUNNING_BG_JOBS} 个）。"
                f"请先调用 background_job(action=\"list\") / background_job(action=\"stop\") 清理不再需要的任务后再启动。"
            )

        _prune_old_bg_jobs()
        job_id = "bg-" + secrets.token_hex(4)
        log_fp = None
        log_path = ""
        try:
            log_fp = tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f"web_ai_{job_id}_",
                suffix=".log",
                delete=False,
            )
            log_path = log_fp.name
            proc = await asyncio.create_subprocess_exec(
                *_shell_argv(command, cwd=str(workdir)),
                cwd=str(workdir),
                env=_build_dev_env(),
                stdin=asyncio.subprocess.PIPE if interactive else None,
                stdout=log_fp,
                stderr=asyncio.subprocess.STDOUT,
                **_subprocess_group_kwargs(),
            )
            _remember_gate_scope(sid, gate_sid)
            for gsid in commit_sids:
                consume_commit_bypass(gsid, command)
        except OSError as exc:
            if log_fp is not None:
                try:
                    log_fp.close()
                except OSError:
                    pass
            if log_path:
                try:
                    Path(log_path).unlink(missing_ok=True)
                except OSError:
                    pass
            return f"错误：启动后台命令失败：{exc}"
        finally:
            if log_fp is not None:
                try:
                    log_fp.close()
                except OSError:
                    pass

        now_wall = time.time()
        now_mono = time.monotonic()
        done_event = asyncio.Event()
        job_profile = _classify_bg_job_profile(command)
        _BG_JOBS[job_id] = {
            "job_id": job_id,
            "session_id": sid,
            "gate_session_id": gate_sid,
            "commit_gate_sids": list(commit_sids),
            "test_gate_sids": list(test_sids),
            "command": command,
            "cwd": str(workdir),
            "activity_group": activity_group_key("start_background_command", project_hint=str(workdir)),
            "activity_scope": activity_scope_identity(str(workdir)),
            "pid": proc.pid,
            "proc": proc,
            "log_path": log_path,
            "interactive": bool(interactive),
            "started_at": now_wall,
            "started_mono": now_mono,
            "last_output_size": 0,
            "last_output_mono": now_mono,
            "last_stall_warn_mono": 0.0,
            "notified_finished": False,
            "finished_at": None,
            "finished_mono": 0.0,
            "returncode": None,
            "done_event": done_event,
            **job_profile,
        }
        task = asyncio.create_task(_watch_bg_job(job_id))
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)

    short_cmd = _summarize_command(command, 100)
    await asyncio.to_thread(
        record_activity,
        "start_background_command",
        short_cmd,
        f"已启动 ({job_id}, PID {proc.pid}" + (", 可交互" if interactive else "") + ")",
        category="mutation",
        detail=f"$ {command}\n(cwd: {workdir})\njob_id: {job_id}, pid: {proc.pid}, profile: {job_profile['profile']}, interactive: {interactive}",
        session_id=sid,
        client_name=cname,
        project_hint=str(workdir),
        group_key=_background_activity_group(_BG_JOBS[job_id]),
    )
    rec_wait = job_profile["recommended_wait"]
    interactive_hint = f"\n交互输入已开启，可随时调用 background_job(action=\"input\", job_id=\"{job_id}\", text=\"...\") 发送标准输入。" if interactive else ""
    cmd_action_rule = match_action_rules("command", command, sid)
    return (
        f"已启动后台任务：{job_id}（PID {proc.pid}，类型：{job_profile['profile_label']}）\n"
        f"工作目录：{workdir}\n"
        f"可先并行处理其他独立读写任务，无需原地空等；任务结束或连续无新日志输出卡住时，后续任意工具返回末尾会自动附带通知。"
        f"需要主动等待或查看日志时调用 background_job(action=\"wait\", job_id=\"{job_id}\", timeout_seconds={rec_wait})。"
        + interactive_hint
        + cmd_gate_msg
        + cmd_action_rule
        + _collect_bg_job_notifications(sid, gate_sid=gate_sid)
    )


async def send_job_input(
    job_id: str,
    text: str,
    append_newline: bool = True,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into control_background_job(action='input') in v2.0.0)."""
    key = job_id.strip()
    sid, cname = _extract_session_info(ctx)
    perm_err = _check_permission(
        "send_job_input",
        key,
        required="command",
        sid=sid,
        cname=cname,
    )
    if perm_err:
        return perm_err
    job = _BG_JOBS.get(key)
    if not job:
        return f"错误：未找到后台任务 '{key}'。"
    if job.get("finished_at") is not None:
        return f"错误：后台任务 {key} 已结束（退出码：{job['returncode']}），无法再发送输入。"
    if not job.get("interactive"):
        return f"错误：后台任务 {key} 未开启交互模式（需在 run_command(..., interactive=True) 时开启）。"
    proc = job.get("proc")
    stdin = getattr(proc, "stdin", None) if proc is not None else None
    if stdin is None or stdin.is_closing():
        return f"错误：后台任务 {key} 的标准输入管道已关闭。"

    job_cwd = Path(job.get("cwd") or str(WORKSPACE_DIR))
    payload = text
    if append_newline and not payload.endswith("\n"):
        payload += "\n"
    stdin_lock = job.setdefault("stdin_lock", asyncio.Lock())
    try:
        async with stdin_lock:
            if job.get("finished_at") is not None or stdin.is_closing():
                return f"错误：后台任务 {key} 的标准输入管道已关闭。"
            if any((ord(ch) < 0x20 and ch not in ("\t", "\n", "\r")) or ord(ch) == 0x7F for ch in payload) or re.search(r"\r(?!\n)", text):
                return "安全拦截：禁止通过 background_job(action='input') 发送控制字符或独立回车符（仅允许可见字符、Tab 与标准换行）。"
            # 将 CRLF 归一化为 LF 再同时用于安全校验与 stdin 写入，确保 Python 校验与 Unix 非 PTY Shell 解析完全一致
            normalized_payload = payload.replace("\r\n", "\n")
            prev_buf = str(job.get("stdin_line_buffer") or "")
            combined_stream = prev_buf + normalized_payload
            # 词法感知折叠续行符 (\\\n)：仅在非注释、非单引号与非 heredoc 正文内折叠
            logical_stream, ended_with_cont = fold_shell_line_continuations(combined_stream)
            if logical_stream.strip():
                # 整段多行流校验：保留跨行引号、heredoc 与命令替换上下文，防止拆行绕过
                blocked_reason = await validate_command_async(logical_stream, job_cwd)
                if blocked_reason:
                    return blocked_reason
                approval_err = await _wait_high_risk_approval_if_needed(
                    "send_job_input", logical_stream, job_cwd, sid, cname
                )
                if approval_err:
                    return approval_err
            # 预先计算写入后的残留缓冲：按顶层安全换行切分，避免截断多行引号/heredoc 或写入孤立闭合引号
            next_tail_buf = extract_pending_shell_tail(
                logical_stream,
                ended_with_cont=ended_with_cont,
                ends_with_newline=combined_stream.endswith("\n"),
            )
            if len(next_tail_buf.encode("utf-8")) > 4096:
                return f"安全拦截：单行或未闭合多行输入超过 4096 字节上限，已拒绝写入。"
            if job.get("finished_at") is not None or stdin.is_closing():
                return f"错误：后台任务 {key} 的标准输入管道已关闭。"
            stdin.write(normalized_payload.encode("utf-8"))
            job["stdin_line_buffer"] = next_tail_buf
            await asyncio.wait_for(stdin.drain(), timeout=5.0)
    except asyncio.TimeoutError:
        return f"错误：向后台任务 {key} 写入标准输入超时（5s），子进程可能未在读取 stdin。"
    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        return f"错误：向后台任务 {key} 写入输入失败：{exc}"

    job["last_output_mono"] = time.monotonic()
    preview = redact_secrets(text.strip())[:80] or "(空行)"
    await asyncio.to_thread(
        record_activity,
        "send_job_input",
        key,
        f"发送输入：{preview}",
        category="mutation",
        detail=redact_secrets(normalized_payload[:1000]),
        session_id=sid,
        client_name=cname,
        project_hint=str(job.get("cwd") or ""),
        group_key=_background_activity_group(job),
    )
    return f"已向后台任务 {key} 发送输入（{len(normalized_payload.encode('utf-8'))} bytes）。可调用 background_job(action=\"wait\", job_id=\"{key}\", timeout_seconds=5) 查看最新输出。" + _collect_bg_job_notifications(sid, exclude_job_id=key, gate_sid=str(job.get("gate_session_id") or ""))


async def get_background_job(
    job_id: str,
    wait_seconds: int | None = None,
    tail_lines: int | None = None,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into wait_background_job in v2.0.0)."""
    key = job_id.strip()
    job = _BG_JOBS.get(key)
    if not job:
        active_ids = ", ".join(list(_BG_JOBS.keys())[-10:]) or "无"
        return f"错误：未找到后台任务 '{key}'。最近任务：{active_ids}"

    rec_wait = int(job.get("recommended_wait") or 30)
    eff_wait = rec_wait if wait_seconds is None else wait_seconds
    eff_wait = max(0, min(eff_wait, 50))

    if job["finished_at"] is None and eff_wait > 0:
        try:
            await asyncio.wait_for(job["done_event"].wait(), timeout=eff_wait)
        except asyncio.TimeoutError:
            pass

    elapsed = int((job["finished_at"] or time.time()) - job["started_at"])
    status_str = "finished" if job["finished_at"] is not None else "running"
    idle_secs = 0.0
    if status_str == "finished":
        job["notified_finished"] = True
    else:
        idle_secs = _refresh_bg_job_output_activity(job, time.monotonic())

    if tail_lines is None:
        eff_tail = 80 if status_str == "finished" else int(job.get("running_tail_lines") or 30)
    else:
        eff_tail = max(10, min(tail_lines, 300))

    def _read_bg_log_tail_and_record() -> str:
        tail = ""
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
            tail = redact_secrets("\n".join(lines[-eff_tail:]))
            if len(tail) > MAX_COMMAND_OUTPUT_CHARS:
                tail = tail[-MAX_COMMAND_OUTPUT_CHARS:]
        except OSError:
            tail = "(暂无日志输出)"
        record_activity(
            "get_background_job",
            key,
            f"{status_str}（已运行 {elapsed}s" + (f", 退出码 {job['returncode']}" if status_str == "finished" else "") + "）",
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            project_hint=job["cwd"],
            group_key=_background_activity_group(job),
            status="error" if status_str == "finished" and job.get("returncode") not in (0, None) else "ok",
            activity_phase=(
                "failed" if status_str == "finished" and job.get("returncode") not in (0, None)
                else "finished" if status_str == "finished"
                else "stalled" if idle_secs >= int(job.get("stall_seconds") or _BG_STALL_SECONDS)
                else "running"
            ),
        )
        return tail

    sid, cname = _extract_session_info(ctx)
    log_tail = await asyncio.to_thread(_read_bg_log_tail_and_record)

    profile_label = str(job.get("profile_label") or "常规后台任务")
    stall_limit = int(job.get("stall_seconds") or _BG_STALL_SECONDS)
    header = [
        f"任务：{key}（状态：{status_str}，类型：{profile_label}，耗时：{elapsed} 秒）",
        f"工作目录：{job['cwd']}",
    ]
    if status_str == "finished":
        header.append(f"退出码：{job['returncode']}")
    else:
        if idle_secs >= stall_limit:
            job["last_stall_warn_mono"] = time.monotonic()
            header.append(
                f"⚠️ 警告：该任务已连续 {int(idle_secs)} 秒无新日志输出（阈值 {stall_limit} 秒），可能已卡住或等待交互输入；"
                f"如确认异常可调用 background_job(action=\"stop\", job_id=\"{key}\") 终止。"
            )
        else:
            header.append(
                f"提示：任务仍在运行（距上次日志输出约 {int(idle_secs)} 秒，运行中仅展示最新 {eff_tail} 行以节省上下文），"
                f"可先做其他独立工作或再次调用 background_job(action=\"wait\", job_id=\"{key}\", timeout_seconds={rec_wait})。"
            )

    extra = _collect_bg_job_notifications(sid, exclude_job_id=key, gate_sid=str(job.get("gate_session_id") or ""))
    return "\n".join(header) + "\n\n" + (log_tail.strip() if log_tail.strip() else "(暂无输出)") + extra


_MAX_WAIT_BG_JOBS = 6


def _sample_proc_cpu_sync(pid: int) -> str:
    """Return aggregated CPU percentage string for a running PID and its descendant tree, or '' on error."""
    if pid <= 0:
        return ""
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,%cpu="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if res.returncode != 0:
            return ""
        children: dict[int, list[int]] = {}
        cpu_map: dict[int, float] = {}
        for line in (res.stdout or "").splitlines():
            parts = line.split()
            if len(parts) != 3:
                continue
            try:
                p = int(parts[0])
                pp = int(parts[1])
                cpu = float(parts[2])
            except ValueError:
                continue
            cpu_map[p] = cpu
            children.setdefault(pp, []).append(p)
        if pid not in cpu_map:
            return ""
        total_cpu = 0.0
        stack = [pid]
        visited: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            total_cpu += cpu_map.get(cur, 0.0)
            stack.extend(children.get(cur, ()))
        return f"{total_cpu:.1f}"
    except Exception:
        return ""


def _read_bg_job_output_sync(
    job: dict[str, Any],
    *,
    is_finished: bool,
    eff_tail: int,
    output_mode: str,
    max_chars: int,
    incremental: bool = False,
) -> tuple[str, float, int]:
    """Read background job log safely (tail or incremental delta for running jobs; digest/bounded view for finished jobs).

    Returns ``(body, idle_secs, delta_bytes)`` off the event loop without mutating shared
    temporary fields; ``last_reported_offset`` is only advanced when ``incremental=True``
    on a running job so instant snapshots (``timeout_seconds=0``) never drop unseen delta.
    """
    idle_secs = 0.0 if is_finished else _refresh_bg_job_output_activity(job, time.monotonic())
    log_path = Path(job["log_path"])
    was_seeked = False
    prev_offset = int(job.get("last_reported_offset") or 0) if (incremental and not is_finished) else 0
    size = 0
    actual_end = 0
    try:
        max_seek_bytes = 512 * 1024 if is_finished else 256 * 1024
        with log_path.open("rb") as lf:
            lf.seek(0, 2)
            size = lf.tell()
            if not is_finished and incremental and prev_offset > 0:
                if size < prev_offset:
                    prev_offset = 0
                elif size == prev_offset:
                    return f"(自上次轮询以来无新增日志输出，累计日志 {size} 字节)", idle_secs, 0
                else:
                    delta_truncated = False
                    if size - prev_offset > max_seek_bytes:
                        delta_truncated = True
                        lf.seek(size - max_seek_bytes)
                        lf.readline()
                        start_pos = lf.tell()
                    else:
                        lf.seek(prev_offset)
                        start_pos = prev_offset
                    raw_delta = lf.read(max(0, size - start_pos)).decode("utf-8", errors="replace")
                    actual_end = lf.tell()
                    delta_bytes = max(0, actual_end - prev_offset)
                    job["last_reported_offset"] = actual_end
                    redacted_delta = redact_secrets(raw_delta)
                    if not redacted_delta.strip():
                        return f"(本轮新增 {delta_bytes} 字节空白输出，累计日志 {actual_end} 字节)", idle_secs, delta_bytes
                    delta_lines = redacted_delta.splitlines()
                    if len(delta_lines) > eff_tail:
                        delta_truncated = True
                    delta_tail = "\n".join(delta_lines[-eff_tail:])
                    if len(delta_tail) > max_chars:
                        delta_truncated = True
                        delta_tail = delta_tail[-max_chars:]
                    header = (
                        f"[本轮新增日志 +{delta_bytes} 字节，仅展示尾部]"
                        if delta_truncated
                        else f"[本轮新增日志 +{delta_bytes} 字节]"
                    )
                    return f"{header}\n{delta_tail}", idle_secs, delta_bytes

            if size > max_seek_bytes:
                was_seeked = True
                lf.seek(size - max_seek_bytes)
                lf.readline()
                start_pos = lf.tell()
            else:
                lf.seek(0)
                start_pos = 0
            raw = lf.read(max(0, size - start_pos)).decode("utf-8", errors="replace")
            actual_end = lf.tell()
    except OSError:
        return "(暂无日志输出)", idle_secs, 0

    delta_bytes = actual_end if (incremental and not is_finished) else 0
    if incremental and not is_finished:
        job["last_reported_offset"] = actual_end
    redacted = redact_secrets(raw)
    if not redacted.strip():
        return "(暂无输出)", idle_secs, delta_bytes

    if not is_finished:
        lines = redacted.splitlines()
        tail = "\n".join(lines[-eff_tail:])
        if len(tail) > max_chars:
            tail = tail[-max_chars:]
        return tail, idle_secs, delta_bytes

    raw_total_len = len(redacted)
    raw_total_lines = redacted.count("\n") + (1 if not redacted.endswith("\n") else 0)
    head_c = max(600, int(max_chars * 0.22))
    err_c = max(800, int(max_chars * 0.42))
    tail_c = max(600, int(max_chars * 0.36))
    slice_label = "尾部 512KB 日志片段" if was_seeked else "完整后台日志"

    if output_mode == "digest":
        digested = _digest_command_output(redacted, str(job.get("command") or ""))
        if len(digested) > max_chars:
            return (
                _format_bounded_command_output(
                    digested,
                    spill_path=log_path,
                    raw_total_lines=raw_total_lines,
                    raw_total_len=raw_total_len,
                    head_chars=head_c,
                    error_chars=err_c,
                    tail_chars=tail_c,
                    line_numbers_match_spill=False,
                ),
                idle_secs,
                0,
            )
        suffix = (
            f"\n\n[{slice_label}共 {raw_total_lines} 行 / {raw_total_len} 字符，完整文件位于 {log_path}]"
            if (was_seeked or (raw_total_len > 16000 and len(digested) < raw_total_len))
            else ""
        )
        return digested + suffix, idle_secs, 0

    if raw_total_len > max_chars:
        return (
            _format_bounded_command_output(
                redacted,
                spill_path=log_path,
                raw_total_lines=raw_total_lines,
                raw_total_len=raw_total_len,
                head_chars=head_c,
                error_chars=err_c,
                tail_chars=tail_c,
                line_numbers_match_spill=not was_seeked,
            ),
            idle_secs,
            0,
        )
    if was_seeked:
        return redacted + f"\n\n[仅展示尾部 512KB 日志片段，完整文件位于 {log_path}]", idle_secs, 0
    return redacted, idle_secs, 0


async def wait_background_job(
    job_id: str = "",
    job_ids: list[str] | str | None = None,
    timeout_seconds: int = 55,
    wait_for: str = "any",
    tail_lines: int = 80,
    output_mode: str = "digest",
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into `background_job` in v2.8.0)."""
    sid, cname = _extract_session_info(ctx)
    raw_ids: list[str] = []
    if job_id and str(job_id).strip():
        raw_ids.append(str(job_id).strip())
    if isinstance(job_ids, str):
        for part in job_ids.split(","):
            s = part.strip()
            if s:
                raw_ids.append(s)
    elif isinstance(job_ids, list):
        for jid in job_ids:
            s = str(jid or "").strip()
            if s:
                raw_ids.append(s)

    seen: set[str] = set()
    unique_ids: list[str] = []
    for jid in raw_ids:
        if jid not in seen:
            seen.add(jid)
            unique_ids.append(jid)

    if not unique_ids:
        return await list_background_jobs(ctx=ctx)
    if len(unique_ids) > _MAX_WAIT_BG_JOBS:
        return f"错误：单次最多同时等待 {_MAX_WAIT_BG_JOBS} 个后台任务，当前传入 {len(unique_ids)} 个。"

    wait_mode = str(wait_for or "any").strip().lower()
    if wait_mode not in {"any", "all"}:
        return f"错误：不支持的 wait_for='{wait_for}'，仅支持 'any' 或 'all'。"

    out_mode = str(output_mode or "digest").strip().lower()
    if out_mode not in {"raw", "digest"}:
        return f"错误：不支持的 output_mode='{output_mode}'，仅支持 'raw' 或 'digest'。"

    missing = [jid for jid in unique_ids if jid not in _BG_JOBS]
    if missing:
        active_ids = ", ".join(list(_BG_JOBS.keys())[-10:]) or "无"
        return f"错误：未找到后台任务 {', '.join(missing)}。最近任务：{active_ids}"

    eff_timeout = max(0, min(_safe_int(timeout_seconds, 55), 80))
    eff_tail = max(10, min(_safe_int(tail_lines, 80), 300))

    jobs = [_BG_JOBS[jid] for jid in unique_ids]
    running_before = [j for j in jobs if j.get("finished_at") is None]
    # For wait_for="any", return immediately if at least one watched job is already finished; timeout=0 is instant snapshot
    should_wait = eff_timeout > 0 and ((len(running_before) == len(jobs)) if wait_mode == "any" else bool(running_before))
    waited_s = 0.0
    if should_wait:
        t_wait = time.monotonic()
        wait_tasks = [asyncio.create_task(j["done_event"].wait()) for j in running_before]
        try:
            await asyncio.wait(
                wait_tasks,
                timeout=eff_timeout,
                return_when=asyncio.FIRST_COMPLETED if wait_mode == "any" else asyncio.ALL_COMPLETED,
            )
        finally:
            for wt in wait_tasks:
                if not wt.done():
                    wt.cancel()
            await asyncio.gather(*wait_tasks, return_exceptions=True)
        waited_s = round(time.monotonic() - t_wait, 1)

    per_job_chars = max(3000, min(MAX_COMMAND_OUTPUT_CHARS, MAX_COMMAND_OUTPUT_CHARS // len(jobs)))
    finished_count = 0
    stalled_count = 0
    new_stall = False
    failed_count = 0
    sections: list[str] = []

    for job in jobs:
        jid = job["job_id"]
        elapsed = int((job["finished_at"] or time.time()) - job["started_at"])
        is_fin = job["finished_at"] is not None
        if is_fin:
            finished_count += 1
            if job.get("returncode") not in (0, None):
                failed_count += 1
            job["notified_finished"] = True
            job["poll_count"] = 0
        elif eff_timeout > 0:
            job["poll_count"] = int(job.get("poll_count") or 0) + 1

        poll_count = int(job.get("poll_count") or 0)
        body, idle_secs, delta_bytes = await asyncio.to_thread(
            _read_bg_job_output_sync,
            job,
            is_finished=is_fin,
            eff_tail=eff_tail if is_fin else min(eff_tail, 40),
            output_mode=out_mode,
            max_chars=per_job_chars,
            incremental=(eff_timeout > 0),
        )
        profile_label = str(job.get("profile_label") or "常规后台任务")
        stall_limit = int(job.get("stall_seconds") or _BG_STALL_SECONDS)
        lines = [
            f"### {jid}（状态：{'finished' if is_fin else 'running'}，类型：{profile_label}，耗时：{elapsed} 秒）",
            f"工作目录：{job['cwd']}",
        ]
        if is_fin:
            lines.append(f"退出码：{job['returncode']}")
        else:
            if idle_secs < stall_limit:
                job.pop("activity_stall_reported", None)
            need_cpu_probe = (idle_secs >= stall_limit) or (eff_timeout > 0 and poll_count >= 3)
            cpu_str = (
                await asyncio.to_thread(_sample_proc_cpu_sync, int(job.get("pid") or 0))
                if need_cpu_probe
                else ""
            )
            cpu_part = f"，进程树 CPU {cpu_str}%" if cpu_str else ""
            if idle_secs >= stall_limit:
                stalled_count += 1
                if not job.get("activity_stall_reported"):
                    new_stall = True
                job["activity_stall_reported"] = True
                job["last_stall_warn_mono"] = time.monotonic()
                lines.append(
                    f"⚠️ 警告：已连续 {int(idle_secs)} 秒无新日志输出（阈值 {stall_limit} 秒{cpu_part}），可能卡住或等待输入；"
                    f"可用 background_job(action=\"input\"|\"stop\", job_id=\"{jid}\") 干预。"
                )
            elif eff_timeout == 0:
                lines.append(
                    f"运行中（瞬时快照，距上次输出约 {int(idle_secs)} 秒；长耗时任务等待建议传 timeout_seconds=75）。"
                )
            elif poll_count >= 2:
                lines.append(
                    f"运行中（第 {poll_count} 次轮询，距上次输出约 {int(idle_secs)} 秒，本轮新增日志 {delta_bytes} 字节{cpu_part}；"
                    f"建议传 timeout_seconds=75 减少轮询，期间可穿插独立只读工作，若确认卡死可用 background_job(action=\"stop\", job_id=\"{jid}\") 终止）。"
                )
            else:
                lines.append(
                    f"运行中（距上次输出约 {int(idle_secs)} 秒；长耗时任务下次建议直接传 timeout_seconds=75 减少轮询，期间可穿插处理其他独立只读工作）。"
                )
        lines.append("")
        lines.append(body)
        sections.append("\n".join(lines))

    summary_head = (
        f"后台等待返回（监听 {len(jobs)} 个任务，已完成 {finished_count}/{len(jobs)}，本次等待 {waited_s}s，模式：{wait_mode}）"
    )
    max_poll = max((int(j.get("poll_count") or 0) for j in jobs), default=0)
    should_log_activity = (finished_count > 0) or new_stall or (eff_timeout == 0) or (max_poll <= 1) or (max_poll % 5 == 0)
    if should_log_activity:
        phase = (
            "failed" if failed_count else "finished" if finished_count == len(jobs)
            else "stalled" if stalled_count else "partial" if finished_count else "running"
        )
        act_summary = (
            f"完成 {finished_count}/{len(jobs)}（等待 {waited_s}s" +
            (f"，失败 {failed_count}" if failed_count else "") +
            (f"，无新输出 {stalled_count}" if stalled_count else "") + "）"
            if (finished_count > 0 or eff_timeout == 0 or stalled_count)
            else f"进行中 0/{len(jobs)}（第 {max_poll} 次轮询，等待 {waited_s}s）"
        )
        await asyncio.to_thread(
            record_activity,
            "wait_background_job",
            ", ".join(unique_ids)[:100],
            act_summary,
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
            group_key=_background_wait_group(jobs),
            status="error" if failed_count else "ok",
            activity_phase=phase,
            duration_ms=int(waited_s * 1000),
        )

    extra = _collect_bg_job_notifications(
        sid,
        exclude_job_ids=seen,
        gate_sid=str(jobs[0].get("gate_session_id") or ""),
    )
    return summary_head + "\n\n" + "\n\n".join(sections) + extra


async def list_background_jobs(ctx: Context | None = None) -> str:
    """Internal compatibility helper (merged into wait_background_job() in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    if not _BG_JOBS:
        await asyncio.to_thread(
            record_activity,
            "list_background_jobs",
            "background-jobs",
            "共 0 个任务",
            category="read",
            print_to_terminal=False,
            session_id=sid,
            client_name=cname,
        )
        return "当前没有后台任务记录。" + _collect_bg_job_notifications(sid)
    lines: list[str] = [f"共 {len(_BG_JOBS)} 个后台任务："]
    now = time.time()
    for jid, job in reversed(list(_BG_JOBS.items())):
        status_str = "finished" if job["finished_at"] is not None else "running"
        elapsed = int((job["finished_at"] or now) - job["started_at"])
        rc_part = f", 退出码 {job['returncode']}" if status_str == "finished" else ""
        short_cmd = _summarize_command(str(job.get("command") or ""), 80)
        lines.append(f"- {jid} [{status_str}, {elapsed}s{rc_part}] ({job['cwd']}): {short_cmd}")
    await asyncio.to_thread(
        record_activity,
        "list_background_jobs",
        "background-jobs",
        f"共 {len(_BG_JOBS)} 个任务",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
    )
    return "\n".join(lines) + _collect_bg_job_notifications(sid)


async def _stop_background_job_impl(job_id: str, ctx: Context | None = None) -> str:
    key = job_id.strip()
    job = _BG_JOBS.get(key)
    if not job:
        return f"错误：未找到后台任务 '{key}'。"
    if job["finished_at"] is not None:
        return f"任务 {key} 已结束（退出码：{job['returncode']}），无需停止。"

    proc = job["proc"]
    await asyncio.to_thread(_kill_process_tree, proc.pid, proc, force=False)

    try:
        await asyncio.wait_for(job["done_event"].wait(), timeout=3)
    except asyncio.TimeoutError:
        if job["finished_at"] is None and proc.returncode is None:
            await asyncio.to_thread(_kill_process_tree, proc.pid, proc, force=True)
            try:
                await asyncio.wait_for(job["done_event"].wait(), timeout=3)
            except asyncio.TimeoutError:
                pass

    sid, cname = _extract_session_info(ctx)
    still_alive = job["finished_at"] is None and proc.returncode is None
    if not still_alive and ctx is not None:
        job["notified_finished"] = True
    await asyncio.to_thread(
        record_activity,
        "stop_background_job",
        key,
        "停止超时，进程可能仍存活" if still_alive else "已手动终止",
        category="mutation",
        detail=f"停止后台任务 {key} (PID {proc.pid})\n命令：{job['command']}",
        status="error" if still_alive else "ok",
        session_id=sid,
        client_name=cname,
        project_hint=job["cwd"],
        group_key=_background_activity_group(job),
    )
    if still_alive:
        return f"警告：已向后台任务 {key}（PID {proc.pid}）发送强制终止信号，但进程暂未退出，请稍后复查。"
    return f"已终止后台任务 {key}（PID {proc.pid}）。"


async def stop_background_job(job_id: str, ctx: Context | None = None) -> str:
    """Internal compatibility helper (merged into control_background_job(action='stop') in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    perm_err = _check_permission(
        "stop_background_job",
        str(job_id or "").strip() or "(empty)",
        required="command",
        sid=sid,
        cname=cname,
    )
    if perm_err:
        return perm_err
    return await _stop_background_job_impl(job_id, ctx=ctx)


async def control_background_job(
    action: str,
    job_id: str,
    text: str = "",
    append_newline: bool = True,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into `background_job` in v2.8.0)."""
    sid, _ = _extract_session_info(ctx)
    act = str(action or "").strip().lower()
    if act == "stop":
        return await stop_background_job(job_id=job_id, ctx=ctx)
    if act == "input":
        return await send_job_input(job_id=job_id, text=text, append_newline=append_newline, ctx=ctx)
    return f"错误：不支持的 action='{action}'，仅支持 'stop' 或 'input'。" + _collect_bg_job_notifications(sid, include_heartbeat=False)


@mcp.tool(annotations=COMMAND_ANNOTATIONS)
async def background_job(
    action: str = "wait",
    job_id: str = "",
    job_ids: list[str] | str | None = None,
    timeout_seconds: int = 55,
    wait_for: str = "any",
    tail_lines: int = 80,
    output_mode: str = "digest",
    text: str = "",
    append_newline: bool = True,
    ctx: Context | None = None,
) -> str:
    """Unified background job monitor & controller: `action='wait'` (default; empty IDs lists all, `timeout_seconds=0` snapshot, else long-poll 1–6 jobs), `'list'`, `'stop'` (kill process tree), or `'input'` (send stdin)."""
    sid, _ = _extract_session_info(ctx)
    act = str(action or "wait").strip().lower()
    if act == "list":
        return await list_background_jobs(ctx=ctx)
    if act == "wait":
        return await wait_background_job(
            job_id=job_id,
            job_ids=job_ids,
            timeout_seconds=timeout_seconds,
            wait_for=wait_for,
            tail_lines=tail_lines,
            output_mode=output_mode,
            ctx=ctx,
        )
    if act in {"stop", "input"}:
        return await control_background_job(
            action=act,
            job_id=job_id,
            text=text,
            append_newline=append_newline,
            ctx=ctx,
        )
    return f"错误：不支持的 action='{action}'，仅支持 'wait'、'list'、'stop' 或 'input'。" + _collect_bg_job_notifications(sid, include_heartbeat=False)


def _delegate_task_notifications(sid: str, task: dict[str, Any]) -> str:
    """Keep task replies successful even if their recorded directory is stale."""
    gate_sid = ""
    try:
        registered = bus_get_task_gate_context(str(task.get("task_id") or ""))
        cwd = Path(str(task.get("cwd") or ""))
        if registered is not None and _capture_delegate_task_gate(cwd) == registered:
            candidate = make_project_session_id(sid, registered.scope)
            if parse_project_scope(candidate) == os.path.normcase(str(registered.scope)):
                gate_sid = candidate
    except (OSError, RuntimeError, ValueError):
        gate_sid = ""
    # Claim/report already succeeded. No context (old task), changed identity,
    # or unresolved root: omit the optional heartbeat, not session notices.
    return _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=bool(gate_sid))


def _get_pending_task_impl(task_id: str = "", ctx: Context | None = None) -> str:
    sid, cname = _extract_session_info(ctx)
    try:
        task = bus_claim_pending_task(task_id=task_id)
    except ValueError as exc:
        return f"无法领取委派任务：{exc}" + _collect_bg_job_notifications(sid, include_heartbeat=False)
    if task is None:
        if task_id.strip():
            return f"未找到委派任务 `{task_id.strip()}`。" + _collect_bg_job_notifications(sid)
        return "当前没有待领取的委派任务。" + _collect_bg_job_notifications(sid)
    meta = _DELEGATE_TASK_META.get(task["task_id"]) or {}
    claim_run_id = task.get("run_id") or meta.get("run_id", "") or task["task_id"][-4:]
    mode_tag = format_delegate_mode_tag(
        task.get("mode") or meta.get("mode", ""),
        claim_run_id,
    )
    record_activity(
        "get_pending_task",
        task["task_id"],
        f"{mode_tag}Gemini 网页端已领取委派任务",
        category="mutation",
        session_id=sid,
        client_name=cname,
        project_hint=task["cwd"],
        group_key=bus_get_task_activity_group(task["task_id"]),
        activity_phase="running",
        task_id=task["task_id"],
        run_id=claim_run_id,
    )
    return bus_format_task_for_agent(task) + _delegate_task_notifications(sid, task)


def _report_task_done_impl(
    task_id: str,
    status: str,
    summary: str,
    tests_passed: bool | None = None,
    blockers: list[str] | None = None,
    mediums: list[str] | None = None,
    minors: list[str] | None = None,
    next_actions: list[str] | None = None,
    artifacts: list[str] | None = None,
    ctx: Context | None = None,
    unchecked: list[str] | None = None,
    review_complete: bool | None = None,
) -> str:
    sid, cname = _extract_session_info(ctx)
    try:
        task = bus_report_task_done(
            task_id=task_id,
            status=status,
            summary=summary,
            tests_passed=tests_passed,
            blockers=blockers,
            mediums=mediums,
            minors=minors,
            next_actions=next_actions,
            artifacts=artifacts,
            unchecked=unchecked,
            review_complete=review_complete,
        )
    except (KeyError, ValueError) as exc:
        return f"回传委派报告失败：{exc}" + _collect_bg_job_notifications(sid, include_heartbeat=False)
    meta = _DELEGATE_TASK_META.get(task["task_id"]) or {}
    report_run_id = task.get("run_id") or meta.get("run_id", "") or task["task_id"][-4:]
    mode_tag = format_delegate_mode_tag(
        task.get("mode") or meta.get("mode", ""),
        report_run_id,
    )
    report = task.get("report") or {}
    result_status = "error" if task["state"] != "passed" else "ok"
    record_activity(
        "report_task_done",
        task["task_id"],
        f"{mode_tag}回传委派报告（status={task['state']}，{task['report_bytes']} B）",
        category="mutation", status=result_status,
        session_id=sid,
        client_name=cname,
        project_hint=task["cwd"],
        group_key=bus_get_task_activity_group(task["task_id"]),
        activity_phase="finished" if task["state"] == "passed" else "failed",
        task_id=task["task_id"],
        run_id=report_run_id,
    )
    try:
        retire_delegate_task(task["task_id"])
    except Exception:
        pass
    try:
        schedule_delegate_chat_cleanup(task_id=task["task_id"], task_state=task["state"])
    except Exception:
        pass
    return (
        f"已成功回传委派任务 `{task['task_id']}` 报告（status={task['state']}，"
        f"{task['report_bytes']} 字节），已唤醒本地调用方。"
        + (" 报告不完整，不能放行。" if report.get("review_complete") is False else "")
        + (f" 本机报告编号：{report['report_id']}。" if report.get("report_id") else "")
        + _delegate_task_notifications(sid, task)
    )


if ENABLE_DELEGATE:

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_pending_task(
        task_id: str = "",
        ctx: Context | None = None,
    ) -> str:
        """Claim the next pending delegated task (or a specific task_id) dispatched by an external local agent (opt-in via MCP_ENABLE_DELEGATE=1)."""
        return _get_pending_task_impl(task_id=task_id, ctx=ctx)

    @mcp.tool(annotations=EDIT_ANNOTATIONS)
    async def report_task_done(
        task_id: str,
        status: str,
        summary: str,
        tests_passed: bool | None = None,
        blockers: list[str] | None = None,
        mediums: list[str] | None = None,
        minors: list[str] | None = None,
        next_actions: list[str] | None = None,
        artifacts: list[str] | None = None,
        ctx: Context | None = None,
        unchecked: list[str] | None = None,
        review_complete: bool | None = None,
    ) -> str:
        """Return every finding and unchecked item in a locally bounded structured report; incomplete reports cannot pass."""
        return _report_task_done_impl(
            task_id=task_id,
            status=status,
            summary=summary,
            tests_passed=tests_passed,
            blockers=blockers,
            mediums=mediums,
            minors=minors,
            next_actions=next_actions,
            artifacts=artifacts,
            ctx=ctx,
            unchecked=unchecked,
            review_complete=review_complete,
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
        """Run a macOS administrator command via native macOS password/Touch ID prompt (opt-in via MCP_ALLOW_GUI_SUDO=1)."""
        if sys.platform != "darwin":
            return "错误：run_admin_command 仅支持 macOS 原生弹窗授权。"

        workdir = _resolve_path(cwd)
        sid, cname = _extract_session_info(ctx)
        perm_err = _check_permission(
            "run_admin_command",
            _summarize_command(command, 100),
            required="command",
            sid=sid,
            cname=cname,
            detail=f"$ {command}\n(cwd: {workdir})",
            project_hint=str(workdir),
        )
        if perm_err:
            return perm_err
        if not workdir.exists() or not workdir.is_dir():
            return f"错误：工作目录不存在或不是文件夹：{workdir}"

        # Strip leading `sudo ` if the AI included it; macOS runs the script as root after user approval.
        cleaned_cmd = re.sub(r"^\s*sudo(?:\s+-[a-zA-Z]+)*\s+", "", command.strip())
        blocked_reason = await validate_command_async(cleaned_cmd, workdir, allow_sudo=True)
        if blocked_reason:
            return blocked_reason

        cmd_scopes = _command_gate_scopes(sid, workdir, cleaned_cmd)
        commit_sids = cmd_scopes["commit_sids"]
        test_sids = cmd_scopes["test_sids"]
        gate_sid = cmd_scopes["focus_sid"]
        cmd_gate_msgs: list[str] = []
        for gsid in commit_sids:
            cmd_gate_ok, _msg = check_before_command(gsid, cleaned_cmd)
            if not cmd_gate_ok:
                return _msg + _collect_bg_job_notifications(sid, gate_sid=gsid)
            if _msg:
                cmd_gate_msgs.append(_msg)
        cmd_gate_msg = "".join(cmd_gate_msgs)

        timeout_seconds = max(10, min(timeout_seconds, 300))
        short_cmd = _summarize_command(cleaned_cmd, 100)

        # Step 1: Show native macOS confirmation dialog displaying the FULL command (never truncate)
        if len(cleaned_cmd) > 800 or len(cleaned_cmd.splitlines()) > 10:
            return "安全拦截：管理员命令过长或超过 10 行，为确保弹窗能完整审核，请拆分为简短单条命令后重试。"
        if any(ord(ch) < 32 and ch not in ("\n", "\t") for ch in cleaned_cmd):
            return "安全拦截：管理员命令包含非法控制字符，已拒绝执行。"
        dialog_lines = []
        if reason.strip():
            dialog_lines.append(f"用途：{reason.strip()[:160]}")
        dialog_lines.append(f"目录：{workdir}")
        dialog_lines.append(f"命令：\n{cleaned_cmd}")
        dialog_text = "\n\n".join(dialog_lines)

        confirm_proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            "on run argv",
            "-e",
            'tell application "System Events" to activate',
            "-e",
            'set dlg to display dialog (item 1 of argv) with title "Web AI 请求管理员权限" buttons {"取消", "输入密码授权"} default button "取消" with icon caution giving up after 115',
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
                "用户确认超时",
                category="mutation",
                detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n用户未在 120 秒内确认。",
                status="error",
                session_id=sid,
                client_name=cname,
                project_hint=str(workdir),
            )
            return "已取消：等待你在 Mac 屏幕上确认超时（120 秒）。"

        if confirm_proc.returncode != 0:
            err_msg = confirm_err.decode("utf-8", errors="replace").strip()
            record_activity(
                "run_admin_command",
                short_cmd,
                "用户已取消授权",
                category="mutation",
                detail=f"$ {cleaned_cmd}\n(cwd: {workdir})\n\n{err_msg}",
                status="error",
                session_id=sid,
                client_name=cname,
                project_hint=str(workdir),
            )
            return "已取消：你在 Mac 弹窗中拒绝了本次管理员权限请求。"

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
            _remember_gate_scope(sid, gate_sid)
            for gsid in commit_sids:
                consume_commit_bypass(gsid, cleaned_cmd)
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
                    f"超时（>{timeout_seconds}s）",
                    category="mutation",
                    detail=f"$ {cleaned_cmd}\n(cwd: {workdir})",
                    status="error",
                    session_id=sid,
                    client_name=cname,
                    project_hint=str(workdir),
                )
                timeout_notice = _record_scoped_command_result(
                    cleaned_cmd,
                    124,
                    commit_sids=commit_sids,
                    test_sids=test_sids,
                )
                return (
                    f"管理员命令超时（超过 {timeout_seconds} 秒，已终止授权包装进程，但已提权的底层命令可能仍在后台运行，请手动核查）。"
                    f"{cmd_gate_msg}{timeout_notice}"
                    + _collect_bg_job_notifications(sid, gate_sid=gate_sid)
                )
        except OSError as exc:
            return f"错误：调用系统授权弹窗失败：{exc}"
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
        combined = redact_secrets(combined)
        if len(combined) > MAX_COMMAND_OUTPUT_CHARS:
            combined = (
                f"[输出过长，以下保留最后 {MAX_COMMAND_OUTPUT_CHARS} 字符]\n"
                + combined[-MAX_COMMAND_OUTPUT_CHARS:]
            )

        record_activity(
            "run_admin_command",
            short_cmd,
            f"退出码 {admin_proc.returncode}",
            category="mutation",
            detail=f"$ (admin) {cleaned_cmd}\n(cwd: {workdir})\n\n{combined[:6000]}",
            status="ok" if admin_proc.returncode == 0 else "error",
            session_id=sid,
            client_name=cname,
            project_hint=str(workdir),
        )
        cmd_post_notice = _record_scoped_command_result(
            cleaned_cmd,
            int(admin_proc.returncode or 0),
            commit_sids=commit_sids,
            test_sids=test_sids,
        )
        cmd_action_rule = match_action_rules("command", cleaned_cmd, sid)
        return (
            f"管理员命令退出码：{admin_proc.returncode}\n"
            f"工作目录：{workdir}\n"
            f"{combined.strip() if combined.strip() else '(无输出)'}"
            f"{cmd_gate_msg}{cmd_post_notice}{cmd_action_rule}"
            + _collect_bg_job_notifications(sid, gate_sid=gate_sid)
        )


def _list_skills_sync(
    query: str = "",
    project_path: str = "",
    include_builtin: bool = False,
    limit: int = 25,
) -> str:
    proj = _resolve_path(project_path) if project_path.strip() else get_default_workspace()
    q = query.strip().lower()
    # Include builtin skills automatically when searching by keyword
    effective_builtin = include_builtin or bool(q)
    skills, guides = discover_all(project_path=proj, include_builtin=effective_builtin)
    total_skills = len(skills)

    if q:
        tokens = [t for t in q.split() if t]
        skills = [
            s
            for s in skills
            if all(
                tok in f"{s.name} {s.description} {s.source} {s.skill_md_path}".lower()
                for tok in tokens
            )
        ]
        guides = [
            g
            for g in guides
            if all(tok in f"{g.name} {g.source} {g.file_path}".lower() for tok in tokens)
        ]

    limit = max(1, min(limit, 100))
    record_activity(
        "list_skills",
        str(proj),
        f"匹配 {len(skills)} 个 Skills / {len(guides)} 个规范" + (f"（筛选：{query}）" if q else ""),
        category="read",
        print_to_terminal=False,
    )

    lines: list[str] = []
    if q:
        lines.append(f"关键词 '{query}' 共匹配 {len(skills)} 个 Skills，{len(guides)} 个规范文件：")
    else:
        lines.append(
            f"共发现 {total_skills} 个 Skills，{len(guides)} 个规范文件 (AGENTS.md / CLAUDE.md / GEMINI.md)。"
        )
        lines.append("💡 为节省上下文 Token，未传 query 时仅展示精简索引；请用 `skills(query=\"关键词\")` 按需检索后再调用 `skills(name=\"...\")`。")

    if guides:
        lines.append("\n## 规范文件")
        for g in guides[:limit]:
            lines.append(f"- [{g.source}] {g.name} -> {g.file_path}")
        if len(guides) > limit:
            lines.append(f"... 其余 {len(guides) - limit} 个规范文件已省略")

    if skills:
        lines.append("\n## 可用 Skills")
        shown = skills[:limit]
        if q:
            for s in shown:
                lines.append(f"- **{s.name}** [{s.source}]: {s.description} | 路径: {s.skill_md_path}")
        else:
            # Compact name-only index when no query is provided
            lines.append(", ".join(f"`{s.name}`" for s in shown))
        if len(skills) > limit:
            lines.append(f"\n... 另有 {len(skills) - limit} 个 Skills 未展开，请传入 `query` 关键词精准搜索。")
    elif not guides:
        lines.append("\n(未找到匹配的 Skill 或规范文件)")

    return "\n".join(lines)


async def list_skills(
    query: str = "",
    project_path: str = "",
    include_builtin: bool = False,
    limit: int = 25,
) -> str:
    """Internal compatibility helper (merged into skills() in v2.0.0)."""
    return await asyncio.to_thread(_list_skills_sync, query, project_path, include_builtin, limit)


def _read_skill_sync(
    skill_name_or_path: str,
    include_supporting_files: bool = True,
    project_path: str = "",
) -> str:
    target_key = skill_name_or_path.strip()
    if not target_key:
        return "错误：请提供 skill 名称或路径。"
    record_activity(
        "read_skill",
        target_key,
        "读取技能/规范",
        category="read",
        print_to_terminal=False,
    )

    # 1. Direct path check (only when explicitly path-like)
    if "/" in target_key or "\\" in target_key or target_key.startswith("~"):
        candidate = Path(os.path.expanduser(target_key))
        if not candidate.is_absolute():
            candidate = get_default_workspace() / candidate
        if is_protected_secret_file(candidate):
            return f"安全拦截：禁止读取隔离密钥文件：{candidate}"
        if candidate.is_file():
            return _format_guide_or_skill_file(candidate, include_supporting_files)
        if candidate.is_dir() and (candidate / "SKILL.md").is_file():
            return _format_guide_or_skill_file(candidate / "SKILL.md", include_supporting_files)

    # 2. Match against discovered skills and guides
    scan_proj = _resolve_path(project_path) if project_path.strip() else get_default_workspace()
    skills, guides = discover_all(project_path=scan_proj, include_builtin=True)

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
        return f"找到多个匹配的 Skill，请指定更精确的名称或路径：{names}"

    matched_guides = [g for g in guides if lowered in g.name.lower() or lowered == g.file_path.name.lower()]
    if len(matched_guides) == 1:
        return _format_guide_or_skill_file(matched_guides[0].file_path, False)
    if len(matched_guides) > 1:
        paths = "\n".join(f"- {g.file_path}" for g in matched_guides)
        return f"找到多个匹配的规范文件，请直接传入完整路径：\n{paths}"

    return f"未找到名为 '{target_key}' 的 Skill 或规范文件。请先调用 skills() 查看可用列表。"


async def read_skill(
    skill_name_or_path: str,
    include_supporting_files: bool = True,
    project_path: str = "",
) -> str:
    """Internal compatibility helper (merged into skills(name=...) in v2.0.0)."""
    return await asyncio.to_thread(_read_skill_sync, skill_name_or_path, include_supporting_files, project_path)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def skills(
    name: str = "",
    query: str = "",
    project_path: str = "",
    include_builtin: bool = False,
    include_supporting_files: bool = True,
    limit: int = 25,
    ctx: Context | None = None,
) -> str:
    """Discover or read local/project skills (`SKILL.md`) and `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` guides.
    - Omit `name` (optionally pass `query`): return compact matching list without bloating context.
    - Pass `name` (skill name or file path): read full `SKILL.md` and supporting files.
    """
    sid, _ = _extract_session_info(ctx)
    if str(name or "").strip():
        res = await asyncio.to_thread(_read_skill_sync, name, include_supporting_files, project_path)
    else:
        res = await asyncio.to_thread(_list_skills_sync, query, project_path, include_builtin, limit)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, project_path, remember=False) if (not is_err and str(project_path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _get_recent_handoff_sync(project_path: str = "", include_antigravity: bool = False) -> str:
    target = _resolve_path(project_path)
    if not target.exists():
        return f"错误：路径不存在：{target}"
    parts: list[str] = [f"# 交接上下文摘要（目录：{target}）"]

    # 1. Project HANDOFF.md if present
    handoff_file = target / "HANDOFF.md"
    if handoff_file.is_file():
        try:
            full_handoff = handoff_file.read_text(encoding="utf-8", errors="replace")
            content = full_handoff[:4000]
            if len(full_handoff) > 4000:
                content += "\n... (HANDOFF.md 已截断，可用 read_file 查看全文)"
            parts.append(f"\n## HANDOFF.md\n{content}")
        except OSError:
            pass

    # 2. Git status & recent commits if inside a git repository
    if target.is_dir():
        try:
            st = subprocess.run(
                ["git", "status", "-sb"],
                cwd=str(target),
                env=_build_dev_env(include_secrets=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            if st.returncode == 0 and st.stdout.strip():
                parts.append(f"\n## Git 状态\n```\n{st.stdout.strip()[:2000]}\n```")
                lg = subprocess.run(
                    ["git", "log", "-n", "5", "--oneline"],
                    cwd=str(target),
                    env=_build_dev_env(include_secrets=False),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                )
                if lg.returncode == 0 and lg.stdout.strip():
                    parts.append(f"\n## 最近 5 次提交\n```\n{lg.stdout.strip()}\n```")
        except Exception:
            pass

    # 3. Optional: detect local Antigravity brain plans (~/.gemini/antigravity/brain/) only when explicitly requested
    brain_root = Path.home() / ".gemini" / "antigravity" / "brain"
    if include_antigravity and brain_root.is_dir():
        md_candidates: list[tuple[float, Path]] = []
        try:
            for conv_dir in brain_root.iterdir():
                if not conv_dir.is_dir() or conv_dir.name.startswith("."):
                    continue
                for md in conv_dir.glob("*.md"):
                    if md.name.startswith(".") or not md.is_file():
                        continue
                    try:
                        md_candidates.append((md.stat().st_mtime, md))
                    except OSError:
                        continue
            md_candidates.sort(key=lambda item: item[0], reverse=True)
            if md_candidates:
                parts.append("\n## 本地 Antigravity 最近更新的计划/进度文档（Top 3）")
                for mtime, md_path in md_candidates[:3]:
                    ts_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
                    try:
                        raw_md = md_path.read_text(encoding="utf-8", errors="replace").strip()
                        excerpt = raw_md[:1200]
                        if len(raw_md) > 1200:
                            excerpt += "\n... (已截断，可用 read_file 查看全文)"
                    except OSError:
                        excerpt = "(无法读取)"
                    parts.append(f"\n### {md_path.parent.name}/{md_path.name} ({ts_str})\n路径：{md_path}\n{excerpt}")
        except OSError:
            pass

    record_activity(
        "get_recent_handoff",
        str(target),
        "读取交接上下文",
        category="read",
        print_to_terminal=False,
        project_hint=str(target),
    )
    if len(parts) == 1:
        parts.append("\n未在当前目录发现 HANDOFF.md 或 Git 仓库。")
    return redact_secrets("\n".join(parts))


async def get_recent_handoff(project_path: str = "", include_antigravity: bool = False) -> str:
    """Internal compatibility helper (merged into read_handoff(action='recent') in v2.0.0)."""
    return await asyncio.to_thread(_get_recent_handoff_sync, project_path, include_antigravity)


def _list_project_memory_sync(
    project_path: str = "",
    query: str = "",
    tag: str = "",
    limit: int = 25,
    include_antigravity: bool = True,
    sid: str = "",
    cname: str = "",
) -> str:
    try:
        target = _resolve_path(project_path)
        if not target.exists():
            return f"错误：路径不存在：{target}"
        project_root, entries = discover_project_memories(target, include_antigravity=include_antigravity)
    except OSError as exc:
        return f"错误：扫描项目记忆失败：{exc}"
    record_activity(
        "list_project_memory",
        str(project_root),
        f"共 {len(entries)} 条" + (f" · 搜索 {query[:30]}" if query.strip() else ""),
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(project_root),
    )
    if not entries:
        return (
            f"项目：{project_root}\n"
            f"未发现本地跨会话记忆（已自动扫描 .web-ai-memory、MEMORY.md、memory-bank、Claude Code、Antigravity、Cursor、Trae、Qoder、ZCode、Cline、Windsurf 等）。\n"
            f"可通过 project_memory(action=\"save\", ...) 在该项目沉淀首条踩坑经验或决策记录。"
        )

    filtered = entries
    tag_clean = tag.strip().lower()
    if tag_clean:
        filtered = [e for e in filtered if tag_clean in e.tags or tag_clean == e.source.lower()]

    q_tokens = [tok for tok in query.strip().lower().split() if tok]
    if q_tokens:
        matched = []
        for e in filtered:
            hay = f"{e.memory_id} {e.title} {e.summary} {e.source} {' '.join(e.tags)}".lower()
            if all(tok in hay for tok in q_tokens):
                matched.append(e)
        filtered = matched

    limit = max(1, min(limit, 100))
    shown = filtered[:limit]
    lines: list[str] = [
        f"项目：{project_root}（共发现 {len(entries)} 条记忆，当前匹配 {len(filtered)} 条，显示前 {len(shown)} 条）"
    ]
    if not shown:
        lines.append("没有匹配的记忆条目，请换个关键词或清空 query/tag 查看完整索引。")
        return "\n".join(lines)

    for e in shown:
        tag_str = f" #{' #'.join(e.tags[:4])}" if e.tags else ""
        lines.append(f"- `{e.memory_id}` [{e.source}] {e.title}{tag_str} ({e.updated_at})")
        if q_tokens or tag_clean:
            lines.append(f"  摘要：{e.summary}")
    if len(filtered) > len(shown):
        lines.append(f"\n[还有 {len(filtered) - len(shown)} 条未显示，请传 query 精准筛选或调大 limit]")
    lines.append("\n按需读取单条完整正文请调用：project_memory(action=\"read\", memory_id=\"<上方ID>\", project_path=\"...\")")
    return redact_secrets("\n".join(lines))


async def list_project_memory(
    project_path: str = "",
    query: str = "",
    tag: str = "",
    limit: int = 25,
    include_antigravity: bool = True,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into read_project_memory() in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    res = await asyncio.to_thread(_list_project_memory_sync, project_path, query, tag, limit, include_antigravity, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, project_path, remember=False) if (not is_err and str(project_path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _read_project_memory_sync(memory_id: str, project_path: str = "", sid: str = "", cname: str = "") -> str:
    cleaned_id = memory_id.strip()
    if not cleaned_id:
        return "错误：memory_id 不能为空。"
    try:
        target = _resolve_path(project_path)
        if not target.exists():
            return f"错误：路径不存在：{target}"
        prefer_fast = not cleaned_id.lower().startswith("agy-")
        project_root, entries = discover_project_memories(target, include_antigravity=not prefer_fast)
    except OSError as exc:
        return f"错误：扫描项目记忆失败：{exc}"

    def _match(pool):
        res = [e for e in pool if e.memory_id == cleaned_id]
        if not res:
            low = cleaned_id.lower()
            res = [
                e
                for e in pool
                if e.memory_id.lower() == low
                or e.file_path.stem.lower() == low
                or e.title.lower() == low
            ]
        return res

    exact = _match(entries)
    if not exact and prefer_fast:
        try:
            project_root, entries = discover_project_memories(target, include_antigravity=True)
            exact = _match(entries)
        except OSError as exc:
            return f"错误：扫描项目记忆失败：{exc}"

    if not exact:
        return f"错误：在项目 {project_root} 中未找到记忆 '{cleaned_id}'。请先调用 project_memory(action='list') 查看可用 ID。"
    if len(exact) > 1:
        ids = ", ".join(e.memory_id for e in exact[:6])
        return f"错误：'{cleaned_id}' 匹配到多条记忆（{ids}），请传入完整 memory_id。"

    entry = exact[0]
    try:
        body = read_memory_content(entry)
    except (OSError, PermissionError) as exc:
        return f"错误：读取记忆文件失败 {entry.file_path}：{exc}"

    record_activity(
        "read_project_memory",
        str(entry.file_path),
        f"{entry.memory_id} [{entry.source}]",
        category="read",
        print_to_terminal=False,
        session_id=sid,
        client_name=cname,
        project_hint=str(project_root),
    )
    return redact_secrets(
        f"记忆 ID：{entry.memory_id}\n"
        f"来源：{entry.source}\n"
        f"路径：{entry.file_path}\n"
        f"更新时间：{entry.updated_at}\n\n"
        f"{body}"
    )


async def read_project_memory(
    memory_id: str = "",
    project_path: str = "",
    query: str = "",
    tag: str = "",
    limit: int = 25,
    include_antigravity: bool = True,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into `project_memory` in v2.8.0)."""
    sid, cname = _extract_session_info(ctx)
    if str(memory_id or "").strip():
        res = await asyncio.to_thread(_read_project_memory_sync, memory_id, project_path, sid, cname)
    else:
        res = await asyncio.to_thread(_list_project_memory_sync, project_path, query, tag, limit, include_antigravity, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = _scope_sid_for_path(sid, project_path, remember=False) if (not is_err and str(project_path or "").strip()) else ""
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


def _save_project_memory_sync(
    title: str,
    content: str,
    project_path: str = "",
    category: str = "pitfall",
    tags: str = "",
    memory_id: str = "",
    sid: str = "",
    cname: str = "",
) -> str:
    if not title.strip() or not content.strip():
        return "错误：title 和 content 不能为空。"
    try:
        target = _resolve_path(project_path)
        if not target.exists():
            return f"错误：路径不存在：{target}"
    except OSError as exc:
        return f"错误：检查路径失败：{exc}"
    if is_protected_write_path(target):
        return f"安全拦截：禁止写入受保护系统目录：{target}"

    tag_list = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
    try:
        saved_path, saved_id = save_memory_entry(
            target,
            title,
            content,
            category=category,
            tags=tag_list,
            memory_id=memory_id,
        )
    except Exception as exc:
        return f"错误：保存项目记忆失败：{exc}"

    invalidate_read_cache([saved_path])
    record_activity(
        "save_project_memory",
        str(saved_path),
        f"{saved_id} · {title.strip()[:50]}",
        category="mutation",
        detail=f"# {title.strip()}\n\n{content.strip()[:2000]}",
        session_id=sid,
        client_name=cname,
        project_hint=str(saved_path.parent.parent),
    )
    return f"已保存项目记忆：{saved_id}\n路径：{saved_path}\n（换新会话、换账号或换其他网页 AI 后，可通过 project_memory 按需检索此记忆）"


async def save_project_memory(
    title: str,
    content: str,
    project_path: str = "",
    category: str = "pitfall",
    tags: str = "",
    memory_id: str = "",
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into `project_memory` in v2.8.0)."""
    sid, cname = _extract_session_info(ctx)
    perm_err = _check_permission(
        "save_project_memory",
        str(_resolve_path(project_path)),
        required="edit",
        sid=sid,
        cname=cname,
        detail=f"title={title}",
        project_hint=str(_resolve_path(project_path)),
    )
    if perm_err:
        return perm_err
    res = await asyncio.to_thread(_save_project_memory_sync, title, content, project_path, category, tags, memory_id, sid, cname)
    is_err = _is_tool_error_result(res)
    gate_sid = "" if is_err else _scope_sid_for_path(sid, project_path)
    return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)


@mcp.tool(annotations=EDIT_ANNOTATIONS)
async def project_memory(
    action: str = "",
    project_path: str = "",
    memory_id: str = "",
    query: str = "",
    tag: str = "",
    limit: int = 25,
    include_antigravity: bool = True,
    title: str = "",
    content: str = "",
    category: str = "pitfall",
    tags: str = "",
    ctx: Context | None = None,
) -> str:
    """Read, search, or save cross-agent project memory cards (`.web-ai-memory/`). `action='list'` (index only), `'read'` (with `memory_id`), or `'save'` (with `title` + `content`); when omitted, auto-infers from `title`/`content`/`memory_id`."""
    act = str(action or "").strip().lower()
    if not act:
        act = "save" if (title.strip() and content.strip()) else ("read" if memory_id.strip() else "list")
    if act == "save":
        return await save_project_memory(
            title=title,
            content=content,
            project_path=project_path,
            category=category,
            tags=tags,
            memory_id=memory_id,
            ctx=ctx,
        )
    if act in {"list", "read"}:
        return await read_project_memory(
            memory_id=memory_id if act == "read" else "",
            project_path=project_path,
            query=query,
            tag=tag,
            limit=limit,
            include_antigravity=include_antigravity,
            ctx=ctx,
        )
    return f"错误：不支持的 action='{action}'，仅支持 'list'、'read' 或 'save'。"


def _resolve_work_gate_sid(
    base_sid: str,
    action: str,
    cwd: str,
    planned_files: list[str] | None,
) -> str:
    act = str(action or "status").strip().lower()
    cwd_clean = str(cwd or "").strip()
    if cwd_clean:
        return _scope_sid_for_path(base_sid, cwd_clean, remember=False)
    if act == "submit_plan" and planned_files:
        for item in planned_files:
            p_str = str(item or "").strip()
            if p_str:
                return _scope_sid_for_path(base_sid, p_str, remember=False)
    return _get_last_gate_sid(base_sid)


@mcp.tool(annotations=EDIT_ANNOTATIONS)
async def work_gate(
    action: str = "status",
    goal: str = "",
    current_state: str = "",
    alternatives: str = "",
    sibling_scan: str = "",
    planned_files: list[str] | None = None,
    verify_plan: str = "",
    passed: bool = True,
    summary: str = "",
    reason: str = "",
    cwd: str = "",
    ctx: Context | None = None,
) -> str:
    """Auto-Orchestrator gate (optional `cwd`): `status`, `submit_plan` (`goal`, `current_state`, `alternatives`, `sibling_scan`, `planned_files`, `verify_plan`), `approve_plan`, `mark_review` (`passed`, `summary`), `bypass_commit` (`reason`), or `reset`."""
    sid, cname = _extract_session_info(ctx)
    act = str(action or "status").strip().lower()
    cwd_clean = str(cwd or "").strip()
    effective_planned_files = planned_files

    if act == "submit_plan" and planned_files:
        base_dir = _resolve_path(cwd_clean) if cwd_clean else None
        resolved_files: list[str] = []
        plan_scopes: list[str] = []
        seen_scope_keys: set[str] = set()
        if base_dir is not None:
            cwd_scope = str(_resolve_project_scope(base_dir))
            if cwd_scope:
                key = os.path.normcase(cwd_scope)
                seen_scope_keys.add(key)
                plan_scopes.append(cwd_scope)
        for item in planned_files:
            p_str = str(item or "").strip()
            if not p_str:
                continue
            p_obj = Path(p_str).expanduser()
            if base_dir is not None and not p_obj.is_absolute():
                resolved_p = (base_dir / p_obj).resolve(strict=False)
                resolved_files.append(str(resolved_p))
            else:
                resolved_p = _resolve_path(p_str)
                resolved_files.append(p_str)
            p_scope = str(_resolve_project_scope(resolved_p))
            if p_scope:
                key = os.path.normcase(p_scope)
                if key not in seen_scope_keys:
                    seen_scope_keys.add(key)
                    plan_scopes.append(p_scope)
        if len(plan_scopes) > 1:
            scope_list = "、".join(plan_scopes)
            return (
                f"错误：submit_plan 的 planned_files 跨多个项目目录（{scope_list}），"
                "请按项目分别提交计划（并传入对应的 cwd）。"
                + _collect_bg_job_notifications(sid, include_heartbeat=False)
            )
        if base_dir is not None:
            effective_planned_files = resolved_files

    gate_sid = _resolve_work_gate_sid(sid, action, cwd, effective_planned_files)
    gate_state_out: dict[str, Any] = {}
    res = await asyncio.to_thread(
        execute_work_gate,
        action=action,
        sid=gate_sid,
        cname=cname,
        base_sid=sid,
        goal=goal,
        current_state=current_state,
        alternatives=alternatives,
        sibling_scan=sibling_scan,
        planned_files=effective_planned_files,
        verify_plan=verify_plan,
        passed=passed,
        summary=summary,
        reason=reason,
        resolve_path_fn=_resolve_path,
        record_activity_fn=record_activity,
        check_permission_fn=_check_permission,
        state_out=gate_state_out,
    )
    is_err = _is_tool_error_result(res)
    if act != "status" and not is_err and gate_state_out.get("mutated"):
        _remember_gate_scope(sid, gate_sid)
    return res + _collect_bg_job_notifications(
        sid,
        gate_sid="" if is_err else gate_sid,
        include_heartbeat=not is_err,
    )


def _format_guide_or_skill_file(main_file: Path, include_supporting_files: bool) -> str:
    if is_protected_secret_file(main_file):
        return f"安全拦截：禁止读取隔离密钥文件：{main_file}"
    try:
        main_content = main_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"错误：无法读取 {main_file}：{exc}"

    parts: list[str] = [f"# {main_file.parent.name if main_file.name == 'SKILL.md' else main_file.name}", f"路径：{main_file}\n", main_content]

    if not include_supporting_files or main_file.name != "SKILL.md":
        return redact_secrets("\n".join(parts))

    skill_dir = main_file.parent
    supporting_files: list[Path] = []
    for root_str, dirnames, filenames in os.walk(skill_dir):
        root_path = Path(root_str)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES and not d.startswith("._"))
        for fname in sorted(filenames):
            if fname.startswith("._") or fname == ".DS_Store":
                continue
            fpath = root_path / fname
            if fpath == main_file or is_protected_secret_file(fpath):
                continue
            supporting_files.append(fpath)

    if not supporting_files:
        return redact_secrets("\n".join(parts))

    parts.append("\n## 附属文件列表")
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
            parts.append("\n[其余附属文件可通过 read_file 按上方完整路径按需读取]")
            break
        rel = sf.relative_to(skill_dir)
        parts.append(f"\n### 附属文件：{rel}\n```\n{txt}\n```")
        used_chars += len(txt)

    return redact_secrets("\n".join(parts))


@mcp.resource("local-mcp://rules/index", mime_type="text/markdown")
async def resource_rules_index() -> str:
    """Standard MCP Resource: compact index of discovered global and workspace rule documents."""
    def _build() -> str:
        _, guides = discover_all(project_path=get_default_workspace(), include_builtin=False)
        safe_guides = [g for g in guides if not is_protected_secret_file(g.file_path)]
        if not safe_guides:
            return "# Local Rules Index\n\n(No global or workspace rule documents found.)"
        lines = [f"# Local Rules Index ({len(safe_guides)} files)\n"]
        for g in safe_guides[:50]:
            lines.append(f"- [{g.source}] `{g.name}` -> `{g.file_path}`")
        if len(safe_guides) > 50:
            lines.append(f"\n... ({len(safe_guides) - 50} more; use `list_skills` to inspect)")
        return redact_secrets("\n".join(lines))

    return await asyncio.to_thread(_build)


@mcp.resource("local-mcp://skills/index", mime_type="text/markdown")
async def resource_skills_index() -> str:
    """Standard MCP Resource: compact index of discovered local skills (without full bodies)."""
    def _build() -> str:
        skills, _ = discover_all(project_path=get_default_workspace(), include_builtin=True)
        if not skills:
            return "# Local Skills Index\n\n(No local skills found.)"
        lines = [f"# Local Skills Index ({len(skills)} skills)\n"]
        for s in skills[:50]:
            desc = (s.description or "").replace("\r", " ").replace("\n", " ")[:140]
            lines.append(f"- `{s.name}` [{s.source}]: {desc}")
        if len(skills) > 50:
            lines.append(f"\n... ({len(skills) - 50} more; use `skills(query=...)` to filter)")
        return redact_secrets("\n".join(lines))

    return await asyncio.to_thread(_build)


@mcp.resource("local-mcp://skills/{skill_name}", mime_type="text/markdown")
async def resource_skill_detail(skill_name: str) -> str:
    """Standard MCP Resource: read a single discovered skill's SKILL.md by exact name."""
    cleaned = skill_name.strip()
    if not cleaned or "\x00" in cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        return "错误：非法的 skill_name（仅支持技能名，不支持路径）。"

    def _build() -> str:
        skills, _ = discover_all(project_path=get_default_workspace(), include_builtin=True)
        low = cleaned.lower()
        exact = [s for s in skills if s.name.lower() == low or s.skill_dir.name.lower() == low]
        if not exact:
            return f"未找到技能 '{cleaned}'。"
        return _format_guide_or_skill_file(exact[0].skill_md_path, include_supporting_files=False)

    return await asyncio.to_thread(_build)


@mcp.resource("local-mcp://memory/{project_name}", mime_type="text/markdown")
async def resource_project_memory_index(project_name: str) -> str:
    """Standard MCP Resource: compact on-demand memory index for a project folder inside DEFAULT_WORKSPACE."""
    cleaned = project_name.strip()
    if not cleaned or "\x00" in cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or cleaned in {".", "~"}:
        return "错误：非法的 project_name（仅支持工作区内的单层项目目录名）。"

    def _build() -> str:
        try:
            ws = get_default_workspace().resolve()
            candidate = (ws / cleaned).resolve()
            if candidate == ws or not candidate.is_relative_to(ws) or not candidate.is_dir():
                return f"错误：工作区内未找到项目目录 '{cleaned}'。"
        except (OSError, RuntimeError, ValueError):
            return f"错误：无法访问项目目录 '{cleaned}'。"
        return _list_project_memory_sync(project_path=str(candidate), limit=25, include_antigravity=False)

    return await asyncio.to_thread(_build)


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def ask_local_ai(
    prompt: str = "",
    files: list[str] | None = None,
    tasks: list[dict[str, Any]] | None = None,
    backend: str = DEFAULT_SUBAGENT_BACKEND,
    account_id: str = DEFAULT_SUBAGENT_ACCOUNT_ID,
    model: str = "",
    thinking_level: str = "HIGH",
    max_concurrency: int = 3,
    timeout_seconds: int = 180,
    sync_swarm_board: bool = False,
    goal: str = "",
    ctx: Context | None = None,
) -> str:
    """Ask a local multimodal AI (via user-configured `LOCAL_MCP_EXTERNAL_AI_CMD` or built-in headless AI Studio Web) to inspect local screenshots, images, PDFs, or text files.

    Pass `prompt` + optional `files` for a single visual/file query, OR `tasks=[{prompt, id?, role?, files?}, ...]` (up to 5 tasks).
    `backend`: `aistudio_web` (default, invokes configured `LOCAL_MCP_EXTERNAL_AI_CMD` or built-in headless AI Studio Web) or `aistudio_only`. REST API backends are disabled.
    `model`: leave empty to use the server's configured `AI_STUDIO_MODEL` / `GEMINI_MODEL` default.
    """
    sid, cname = _extract_session_info(ctx)
    t0 = time.monotonic()

    has_tasks = isinstance(tasks, list) and len(tasks) > 0
    has_prompt = bool(str(prompt or "").strip())
    if has_tasks and has_prompt:
        return "错误：不能同时传入 `prompt` 和 `tasks`，请二选一。" + _collect_bg_job_notifications(sid, include_heartbeat=False)

    def _normalize_task_files(raw_files: Any) -> list[str]:
        if raw_files is None:
            return []
        items = [raw_files] if isinstance(raw_files, str) else (list(raw_files) if isinstance(raw_files, list) else [])
        resolved_list: list[str] = []
        for fp in items:
            s = str(fp or "").strip()
            if not s:
                continue
            p = Path(os.path.expanduser(s))
            if not p.is_absolute():
                p = (get_default_workspace() / p)
            resolved_list.append(str(p))
        return resolved_list

    effective_tasks: list[dict[str, Any]]
    if has_tasks:
        effective_tasks = []
        for item in tasks or []:
            if isinstance(item, dict):
                copied = dict(item)
                if "files" in copied:
                    copied["files"] = _normalize_task_files(copied.get("files"))
                effective_tasks.append(copied)
            else:
                effective_tasks.append(item)
    elif has_prompt:
        effective_tasks = [
            {
                "id": "ask-1",
                "role": "本地 AI 视觉/文件分析",
                "prompt": str(prompt).strip(),
                "files": _normalize_task_files(files),
            }
        ]
    else:
        return "错误：必须提供 `prompt` 或非空 `tasks` 列表。" + _collect_bg_job_notifications(sid, include_heartbeat=False)

    task_count = len(effective_tasks)
    backend_label = str(backend or DEFAULT_SUBAGENT_BACKEND).strip()
    target_label = f"{backend_label} ({account_id}) · {task_count} 路"
    perm_err = _check_permission("ask_local_ai", target_label, required="read", sid=sid, cname=cname)
    if perm_err:
        return perm_err

    if sync_swarm_board and effective_tasks:
        board_tasks = []
        for idx, item in enumerate(effective_tasks, 1):
            if isinstance(item, dict):
                tid = str(item.get("id") or f"task-{idx}").strip()
                role = str(item.get("role") or f"本地 AI 任务 {idx}").strip()
                board_tasks.append({"id": tid, "title": role, "owner": f"{backend_label}:{tid}", "status": "todo"})
        if board_tasks:
            init_swarm_board(goal.strip() or f"本地 AI 调度 ({backend_label}, {len(board_tasks)} 路)", board_tasks)

    def _on_update(tid: str, role: str, status: str, note: str) -> None:
        if not sync_swarm_board:
            return
        try:
            update_swarm_task(tid, status=status, owner=f"{backend_label}:{tid}", note=note)
        except Exception:
            pass

    try:
        report = await run_parallel_web_subagents(
            effective_tasks,
            backend=backend,
            account_id=account_id,
            model=model,
            thinking_level=thinking_level,
            max_concurrency=max_concurrency,
            timeout_seconds=timeout_seconds,
            temporary=True,
            on_task_update=_on_update if sync_swarm_board else None,
        )
    except Exception as exc:
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        err_text = redact_secrets(str(exc))
        record_activity(
            "ask_local_ai",
            target_label,
            f"本地 AI 调用失败：{err_text[:120]}",
            status="error",
            category="read",
            detail=err_text,
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return f"错误：{err_text}" + _collect_bg_job_notifications(sid, include_heartbeat=False)

    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    status_str = "ok" if report["failed"] == 0 else ("error" if report["succeeded"] == 0 else "ok")
    summary = f"完成 {report['succeeded']}/{report['total']} 路（{report['account_id']}，耗时 {report['elapsed_seconds']}s）"
    record_activity(
        "ask_local_ai",
        target_label,
        summary,
        status=status_str,
        category="read",
        session_id=sid,
        client_name=cname,
        duration_ms=dur_ms,
    )

    lines = [
        f"## 本地 AI 执行结果（后端：{report.get('backend', backend_label)}，账号：{report['account_id']}，模型：{report['model']}，成功 {report['succeeded']}/{report['total']}，总耗时 {report['elapsed_seconds']}s）",
    ]
    for r in report["results"]:
        if r["status"] == "ok":
            chan = f"{r['provider']}/{r['account_id']}，" if r.get("provider") else ""
            lines.append(f"\n### [{r['id']}] {r['role']}（成功，{chan}{r['elapsed_seconds']}s）\n{r['text']}")
        else:
            lines.append(f"\n### [{r['id']}] {r['role']}（失败，{r['elapsed_seconds']}s）\n错误：{r['error']}")
    return "\n".join(lines) + _collect_bg_job_notifications(sid)


async def session_handoff(
    action: str = "load",
    project: str = "",
    goal: str = "",
    summary: str = "",
    completed: list[str] | None = None,
    pending: list[str] | None = None,
    next_step: str = "",
    modified_files: list[str] | None = None,
    project_path: str = "",
    account_hint: str = "",
    write_markdown: bool = False,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (split into read_handoff + write_handoff in v2.0.0)."""
    sid, cname = _extract_session_info(ctx)
    act = str(action or "load").strip().lower()
    proj_str = str(project or "").strip()
    proj_path_str = str(project_path or "").strip()
    handoff_gate_sid = _scope_sid_for_path(sid, proj_path_str, remember=False) if proj_path_str else ""
    t0 = time.monotonic()

    if act == "load":
        entry, md = await asyncio.to_thread(load_session_handoff, proj_str)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "session_handoff",
            proj_str or (entry.get("project") if entry else "latest"),
            "读取跨账号接力快照" if entry else "未找到接力快照",
            status="ok",
            category="read",
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        entry_path = str((entry or {}).get("project_path") or "").strip()
        load_gate_sid = handoff_gate_sid or (
            _scope_sid_for_path(sid, entry_path, remember=False) if entry_path else ""
        )
        return md + _collect_bg_job_notifications(sid, gate_sid=load_gate_sid)

    if act == "list":
        items = await asyncio.to_thread(list_session_handoffs)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "session_handoff",
            "list",
            f"共 {len(items)} 条接力快照",
            status="ok",
            category="read",
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        if not items:
            return "当前没有已保存的跨账号接力快照。" + _collect_bg_job_notifications(sid, gate_sid=handoff_gate_sid)
        lines = ["## 已保存的跨账号接力快照"]
        for it in items:
            lines.append(
                f"- `{it['project']}`（{it['updated_at_iso']}）| 目标：{it['goal'] or '无'} | 下一步：{it['next_step'] or '无'}"
            )
        return "\n".join(lines) + _collect_bg_job_notifications(sid, gate_sid=handoff_gate_sid)

    if act == "save":
        perm_err = _check_permission(
            "session_handoff",
            proj_str or proj_path_str or "session_handoff",
            required="edit",
            sid=sid,
            cname=cname,
        )
        if perm_err:
            return perm_err + _collect_bg_job_notifications(sid, include_heartbeat=False)
        effective_project_path = proj_path_str
        if write_markdown:
            resolved_dir = _resolve_path(proj_path_str)
            md_target = resolved_dir / "ACTIVE_SESSIONS.md"
            if (
                is_protected_write_path(resolved_dir)
                or is_protected_secret_file(md_target)
                or _find_symlink_in_path(md_target) is not None
            ):
                return (
                    f"安全拦截：禁止在受保护或符号链接路径 `{md_target}` 写入 ACTIVE_SESSIONS.md。"
                    + _collect_bg_job_notifications(sid, include_heartbeat=False)
                )
            effective_project_path = str(resolved_dir)
        swarm_snap = get_swarm_snapshot()
        try:
            entry, md_path = await asyncio.to_thread(
                save_session_handoff,
                project=proj_str,
                goal=str(goal or ""),
                summary=str(summary or ""),
                completed=completed,
                pending=pending,
                next_step=str(next_step or ""),
                modified_files=modified_files,
                project_path=effective_project_path,
                account_hint=str(account_hint or ""),
                swarm_snapshot=swarm_snap,
                write_markdown=write_markdown,
            )
        except (OSError, ValueError) as exc:
            return f"错误：保存跨账号接力快照失败：{exc}" + _collect_bg_job_notifications(sid, include_heartbeat=False)
        if md_path:
            invalidate_read_cache([md_path])
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "session_handoff",
            entry["project"],
            f"已保存跨账号接力快照" + ("（含 ACTIVE_SESSIONS.md）" if md_path else ""),
            status="ok",
            category="mutation",
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        extra = f"\n- 已同步导出：`{md_path}`" if md_path else ""
        save_gate_sid = handoff_gate_sid or (
            _scope_sid_for_path(sid, effective_project_path, remember=False) if effective_project_path else ""
        )
        return (
            f"已保存项目 `{entry['project']}` 的跨账号接力快照（{entry['updated_at_iso']}）。"
            f"{extra}\n切换新账号或新会话后，直接调用 `handoff(action='load', project='{entry['project']}')` 即可无缝接棒。"
            + _collect_bg_job_notifications(sid, gate_sid=save_gate_sid)
        )

    if act == "clear":
        perm_err = _check_permission(
            "session_handoff",
            proj_str or "all",
            required="edit",
            sid=sid,
            cname=cname,
        )
        if perm_err:
            return perm_err + _collect_bg_job_notifications(sid, include_heartbeat=False)
        msg = await asyncio.to_thread(clear_session_handoff, proj_str)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        record_activity(
            "session_handoff",
            proj_str or "all",
            msg,
            status="ok",
            category="mutation",
            session_id=sid,
            client_name=cname,
            duration_ms=dur_ms,
        )
        return msg + _collect_bg_job_notifications(sid, gate_sid=handoff_gate_sid)

    return "错误：action 必须是 `load`、`save`、`list` 或 `clear` 之一。" + _collect_bg_job_notifications(sid, include_heartbeat=False)


async def read_handoff(
    action: str = "load",
    project: str = "",
    project_path: str = "",
    include_antigravity: bool = False,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into `handoff` in v2.8.0)."""
    act = str(action or "load").strip().lower()
    if act == "recent":
        sid, _ = _extract_session_info(ctx)
        res = await asyncio.to_thread(_get_recent_handoff_sync, project_path, include_antigravity)
        is_err = _is_tool_error_result(res)
        gate_sid = _scope_sid_for_path(sid, project_path, remember=False) if (not is_err and str(project_path or "").strip()) else ""
        return res + _collect_bg_job_notifications(sid, gate_sid=gate_sid, include_heartbeat=not is_err)
    if act in {"load", "list"}:
        return await session_handoff(action=act, project=project, project_path=project_path, ctx=ctx)
    return "错误：action 必须是 `load`、`list` 或 `recent` 之一。"


async def write_handoff(
    action: str = "save",
    project: str = "",
    goal: str = "",
    summary: str = "",
    completed: list[str] | None = None,
    pending: list[str] | None = None,
    next_step: str = "",
    modified_files: list[str] | None = None,
    project_path: str = "",
    account_hint: str = "",
    write_markdown: bool = False,
    ctx: Context | None = None,
) -> str:
    """Internal compatibility helper (merged into `handoff` in v2.8.0)."""
    act = str(action or "save").strip().lower()
    if act not in {"save", "clear"}:
        return "错误：action 必须是 `save` 或 `clear` 之一。"
    return await session_handoff(
        action=act,
        project=project,
        goal=goal,
        summary=summary,
        completed=completed,
        pending=pending,
        next_step=next_step,
        modified_files=modified_files,
        project_path=project_path,
        account_hint=account_hint,
        write_markdown=write_markdown,
        ctx=ctx,
    )


@mcp.tool(annotations=EDIT_ANNOTATIONS)
async def handoff(
    action: str = "load",
    project: str = "",
    project_path: str = "",
    goal: str = "",
    summary: str = "",
    completed: list[str] | None = None,
    pending: list[str] | None = None,
    next_step: str = "",
    modified_files: list[str] | None = None,
    account_hint: str = "",
    write_markdown: bool = False,
    include_antigravity: bool = False,
    ctx: Context | None = None,
) -> str:
    """Cross-window/cross-account session handoff: `action='load'` (default), `'list'`, `'recent'` (`HANDOFF.md` + git), `'save'`, or `'clear'`."""
    act = str(action or "load").strip().lower()
    if act in {"load", "list", "recent"}:
        return await read_handoff(
            action=act,
            project=project,
            project_path=project_path,
            include_antigravity=include_antigravity,
            ctx=ctx,
        )
    if act in {"save", "clear"}:
        return await write_handoff(
            action=act,
            project=project,
            goal=goal,
            summary=summary,
            completed=completed,
            pending=pending,
            next_step=next_step,
            modified_files=modified_files,
            project_path=project_path,
            account_hint=account_hint,
            write_markdown=write_markdown,
            ctx=ctx,
        )
    return "错误：action 必须是 `load`、`list`、`recent`、`save` 或 `clear` 之一。"


_LAN_ALLOWED_PATHS = frozenset(
    {
        "/activity",
        "/activity/events",
        "/activity/checkpoints/diff",
        "/activity/artifact-preview",
        "/favicon.ico",
        "/favicon.png",
        "/apple-touch-icon.png",
    }
)
_SECRET_PATH_LOG_RE = re.compile(r"(/(?:m|mcp)/)[^/\s?]+")


class _RedactSecretPathFilter(logging.Filter):
    """Mask /m/<token> and /mcp/<secret> segments in uvicorn access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple) and record.args:
                record.args = tuple(
                    _SECRET_PATH_LOG_RE.sub(r"\1[REDACTED]", a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.msg, str) and ("/m/" in record.msg or "/mcp/" in record.msg):
                record.msg = _SECRET_PATH_LOG_RE.sub(r"\1[REDACTED]", record.msg)
        except Exception:
            pass
        return True


_PROXY_HEADER_NAMES = frozenset(
    {
        b"cf-connecting-ip",
        b"cf-ray",
        b"cf-visitor",
        b"tailscale-user-login",
        b"tailscale-user-name",
        b"tailscale-user-profile-pic",
        b"x-forwarded-for",
        b"x-forwarded-host",
        b"x-forwarded-proto",
        b"x-real-ip",
        b"true-client-ip",
        b"forwarded",
        b"via",
    }
)


_MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB hard cap on HTTP request bodies


class _BodyTooLargeError(Exception):
    pass


async def _send_plain_response(
    send: Any,
    status: int,
    body: bytes,
    *,
    head_only: bool = False,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
    content_type: bytes = b"text/plain; charset=utf-8",
) -> None:
    headers = [
        (b"content-type", content_type),
        (b"cache-control", b"no-store"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": b"" if head_only else body, "more_body": False})


_READONLY_ALLOWED_RPC_METHODS = frozenset(
    {
        "initialize",
        "ping",
        "tools/list",
        "resources/list",
        "prompts/list",
    }
)


class _LanReadOnlyGateMiddleware:
    """Enforce ASGI allowlists, constant-time /mcp/<secret> or Bearer auth, read-only token gating, and 16 MiB body cap."""

    def __init__(
        self,
        app: Any,
        *,
        mcp_path: str = "",
        secret: str = "",
        readonly_secret: str = "",
        max_body_bytes: int = _MAX_HTTP_BODY_BYTES,
    ) -> None:
        self.app = app
        self.mcp_path = str(mcp_path or "")
        self._mcp_path_bytes = self.mcp_path.encode("utf-8")
        derived_secret = self.mcp_path[len("/mcp/") :] if self.mcp_path.startswith("/mcp/") else ""
        eff_secret = str(secret or derived_secret).strip()
        self._secret_bytes = eff_secret.encode("utf-8") if eff_secret else b""
        eff_ro = str(readonly_secret or "").strip()
        # Prevent accidental collision if readonly_secret equals full secret
        if eff_ro and self._secret_bytes and hmac.compare_digest(eff_ro.encode("utf-8"), self._secret_bytes):
            eff_ro = ""
        self._readonly_secret_bytes = eff_ro.encode("utf-8") if eff_ro else b""
        self._readonly_mcp_path_bytes = f"/mcp/{eff_ro}".encode("utf-8") if eff_ro else b""
        self.max_body_bytes = max(1024, int(max_body_bytes))
        self._too_large_body = (
            f"413 Payload Too Large: request body exceeds {self.max_body_bytes} bytes limit"
        ).encode("utf-8")

    def _matches_mcp_path(self, path: str) -> bool:
        if not self._mcp_path_bytes:
            return False
        return hmac.compare_digest(path.encode("utf-8"), self._mcp_path_bytes)

    @staticmethod
    def _extract_bearer_token(raw_headers: Any) -> bytes | None:
        found: list[bytes] = []
        for k, v in raw_headers or ():
            if isinstance(k, (bytes, bytearray)) and bytes(k).lower() == b"authorization":
                found.append(bytes(v).strip())
        if len(found) != 1:
            return None
        val = found[0]
        parts = val.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            return None
        tok = parts[1].strip()
        return tok if tok else None

    def _classify_mcp_auth(self, path: str, raw_headers: Any) -> tuple[str, bool]:
        """Classify /mcp* request into (role, rewrite_to_mcp_path)."""
        if self._matches_mcp_path(path):
            return ("full", False)
        path_bytes = path.encode("utf-8")
        if self._readonly_mcp_path_bytes and hmac.compare_digest(path_bytes, self._readonly_mcp_path_bytes):
            return ("readonly", True)
        if path in ("/mcp", "/mcp/"):
            tok = self._extract_bearer_token(raw_headers)
            if tok and self._secret_bytes and hmac.compare_digest(tok, self._secret_bytes):
                return ("full", True)
            if tok and self._readonly_secret_bytes and hmac.compare_digest(tok, self._readonly_secret_bytes):
                return ("readonly", True)
            return ("unauthorized", False)
        return ("forbidden", False)

    @staticmethod
    def _check_readonly_rpc_payload(body: bytes) -> tuple[bool, Any, str]:
        """Validate JSON-RPC payload for read-only token (fail-closed)."""
        from mcp_server.toolsets import READONLY_TOOLS

        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False, None, "Forbidden: invalid JSON-RPC body for read-only token"

        items = parsed if isinstance(parsed, list) else [parsed]
        if not items:
            return False, None, "Forbidden: empty JSON-RPC batch for read-only token"

        for item in items:
            if not isinstance(item, dict):
                return False, None, "Forbidden: malformed JSON-RPC entry for read-only token"
            rpc_id = item.get("id")
            method = item.get("method")
            if not isinstance(method, str) or not method:
                return False, rpc_id, "Forbidden: missing JSON-RPC method for read-only token"
            if method in _READONLY_ALLOWED_RPC_METHODS or method.startswith("notifications/"):
                continue
            if method == "tools/call":
                params = item.get("params")
                tool_name = params.get("name") if isinstance(params, dict) else None
                if isinstance(tool_name, str) and tool_name in READONLY_TOOLS:
                    continue
                return (
                    False,
                    rpc_id,
                    f"Forbidden: read-only token cannot invoke tool '{tool_name or ''}'",
                )
            return False, rpc_id, f"Forbidden: read-only token cannot invoke method '{method}'"
        return True, None, ""

    async def _call_readonly_mcp(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        method = str(scope.get("method") or "").upper()
        head_only = method == "HEAD"
        if method != "POST":
            await self._call_with_body_limit(scope, receive, send)
            return

        raw_headers = scope.get("headers") or ()
        seen_cl: int | None = None
        for k, v in raw_headers:
            if isinstance(k, (bytes, bytearray)) and bytes(k).lower() == b"content-length":
                try:
                    cl_val = int(bytes(v).strip())
                except ValueError:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if cl_val < 0:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if seen_cl is not None and seen_cl != cl_val:
                    await _send_plain_response(
                        send, 400, b"400 Bad Request: conflicting Content-Length headers", head_only=head_only
                    )
                    return
                seen_cl = cl_val
                if cl_val > self.max_body_bytes:
                    await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)
                    return

        chunks: list[bytes] = []
        total = 0
        while True:
            msg = await receive()
            if msg.get("type") == "http.disconnect":
                return
            if msg.get("type") == "http.request":
                chunk = msg.get("body") or b""
                total += len(chunk)
                if total > self.max_body_bytes:
                    await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)
                    return
                chunks.append(chunk)
                if not msg.get("more_body", False):
                    break
        full_body = b"".join(chunks)

        allowed, rpc_id, reason = self._check_readonly_rpc_payload(full_body)
        if not allowed:
            err_payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32003, "message": reason},
                },
                ensure_ascii=False,
            ).encode("utf-8")
            await _send_plain_response(
                send,
                403,
                err_payload,
                head_only=head_only,
                content_type=b"application/json; charset=utf-8",
            )
            return

        sent_body = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": full_body, "more_body": False}
            return {"type": "http.disconnect"}

        await self.app(scope, replay_receive, send)

    async def _call_with_body_limit(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        head_only = str(scope.get("method") or "").upper() == "HEAD"
        raw_headers = scope.get("headers") or ()
        seen_cl: int | None = None
        for k, v in raw_headers:
            if isinstance(k, (bytes, bytearray)) and bytes(k).lower() == b"content-length":
                try:
                    cl_val = int(bytes(v).strip())
                except ValueError:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if cl_val < 0:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if seen_cl is not None and seen_cl != cl_val:
                    await _send_plain_response(
                        send, 400, b"400 Bad Request: conflicting Content-Length headers", head_only=head_only
                    )
                    return
                seen_cl = cl_val
                if cl_val > self.max_body_bytes:
                    await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)
                    return

        received_bytes = 0
        body_too_large = False
        response_started = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal received_bytes, body_too_large
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                received_bytes += len(chunk)
                if received_bytes > self.max_body_bytes:
                    body_too_large = True
                    raise _BodyTooLargeError()
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if body_too_large and not response_started:
                # Suppress downstream 500 if Starlette caught _BodyTooLargeError internally
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _BodyTooLargeError:
            body_too_large = True
            if response_started:
                raise

        if body_too_large and not response_started:
            await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        client_host = client[0] if isinstance(client, (list, tuple)) and client else ""
        is_loopback = is_loopback_host(client_host)
        raw_headers = scope.get("headers") or ()
        has_proxy_hdr = any(
            isinstance(k, (bytes, bytearray)) and bytes(k).lower() in _PROXY_HEADER_NAMES and bool(v)
            for k, v in raw_headers
        )
        path = str(scope.get("path") or "")

        # Constant-time secret verification for any /mcp or /mcp/... route (both loopback and tunnel)
        mcp_role = ""
        if scope_type == "http" and self._mcp_path_bytes and (path == "/mcp" or path.startswith("/mcp/")):
            mcp_role, rewrite_path = self._classify_mcp_auth(path, raw_headers)
            if mcp_role == "unauthorized":
                await _send_plain_response(
                    send,
                    401,
                    b"401 Unauthorized: valid Bearer token required",
                    extra_headers=[(b"www-authenticate", b'Bearer realm="mcp"')],
                )
                return
            if mcp_role not in ("full", "readonly"):
                status = 404 if (is_loopback and not has_proxy_hdr) else 403
                msg = b"404 Not Found" if status == 404 else b"403 Forbidden: remote access is restricted"
                await _send_plain_response(send, status, msg)
                return
            if rewrite_path:
                scope = dict(scope, path=self.mcp_path, raw_path=self._mcp_path_bytes)

        if is_loopback and not has_proxy_hdr:
            if scope_type == "http":
                if mcp_role == "readonly":
                    await self._call_readonly_mcp(scope, receive, send)
                else:
                    await self._call_with_body_limit(scope, receive, send)
            else:
                await self.app(scope, receive, send)
            return
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 4403})
            return
        method = str(scope.get("method") or "").upper()
        # Cloudflare Tunnel (loopback + proxy headers) may also reach the authenticated MCP endpoint
        if is_loopback and has_proxy_hdr and mcp_role in ("full", "readonly"):
            if mcp_role == "readonly":
                await self._call_readonly_mcp(scope, receive, send)
            else:
                await self._call_with_body_limit(scope, receive, send)
            return
        is_mobile_login = path.startswith("/m/") and len(path) > 3 and "/" not in path[3:]
        if method in ("GET", "HEAD") and (path in _LAN_ALLOWED_PATHS or is_mobile_login):
            await self._call_with_body_limit(scope, receive, send)
            return
        await _send_plain_response(send, 403, b"403 Forbidden: remote access is restricted")


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Streamable HTTP MCP Server for Gemini Web")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--print-secret", action="store_true", help="Print the 32-char secret and exit")
    parser.add_argument("--rotate-secret", action="store_true", help="Regenerate a new 32-char secret and exit")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Run zero-quota local environment, model, and account health check and exit",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON (used with --doctor)",
    )
    parser.add_argument(
        "--require-change-summary",
        action="store_true",
        help="Optional: instruct Gemini to append a modified-file summary at the end of every reply (default: off)",
    )
    parser.add_argument(
        "--allow-gui-sudo",
        action="store_true",
        help="Optional (macOS only): expose run_admin_command via native macOS password/Touch ID prompt (default: off)",
    )
    parser.add_argument(
        "--enable-delegate",
        action="store_true",
        help="Optional: enable Delegate Mode (get_pending_task / report_task_done + /activity/delegate/* control plane, default: off)",
    )
    args = parser.parse_args()

    if args.doctor:
        restore_watcher_config()
        report = _run_environment_doctor()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            summary = report.get("summary") or {}
            print(
                f"[web-ai-local-mcp v{SERVER_VERSION} Doctor] status={summary.get('status', 'ok')} "
                f"(ok={summary.get('ok', 0)} warn={summary.get('warn', 0)} error={summary.get('error', 0)}, "
                f"{report.get('elapsed_ms', 0)}ms)"
            )
            icons = {"ok": "OK", "warn": "WARN", "error": "ERR"}
            for chk in report.get("checks") or []:
                tag = icons.get(str(chk.get("status") or ""), "INFO")
                print(f"  [{tag}] {chk.get('name', '')}: {chk.get('summary', '')}")
                if chk.get("detail"):
                    print(f"        {chk['detail']}")
        raise SystemExit(1 if (report.get("summary") or {}).get("status") == "error" else 0)

    if args.rotate_secret:
        print(get_or_create_secret(rotate=True))
        return

    secret = get_or_create_secret(rotate=False)
    if args.print_secret:
        print(secret)
        return

    global _SERVER_BIND_HOST, _SERVER_BIND_PORT
    _SERVER_BIND_HOST = str(args.host or "127.0.0.1").strip() or "127.0.0.1"
    _SERVER_BIND_PORT = int(args.port or 8765)

    set_activity_hook(record_activity)
    restore_watcher_config()

    from mcp_server.toolsets import apply_toolset_filter

    toolset_info = apply_toolset_filter(mcp)
    if toolset_info.get("unknown"):
        print(
            f"[web-ai-local-mcp] WARNING: unknown MCP_TOOLSETS ignored (fail-closed): "
            f"{','.join(toolset_info['unknown'])}",
            flush=True,
        )
    if toolset_info.get("removed"):
        print(
            f"[web-ai-local-mcp] Active toolsets={toolset_info['spec']} "
            f"(readonly={toolset_info['readonly']}, enabled={len(toolset_info['enabled'])}, "
            f"removed={len(toolset_info['removed'])})",
            flush=True,
        )

    mcp_path = f"/mcp/{secret}"
    masked_secret = f"{secret[:4]}****{secret[-4:]}" if len(secret) >= 8 else "****"
    print(f"[web-ai-local-mcp] Listening on http://{args.host}:{args.port}/mcp/{masked_secret}", flush=True)
    print(f"[web-ai-local-mcp] Default workspace: {get_default_workspace()}", flush=True)

    import uvicorn

    access_logger = logging.getLogger("uvicorn.access")
    access_logger.addFilter(_RedactSecretPathFilter())

    starlette_app = mcp.streamable_http_app(
        streamable_http_path=mcp_path,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=args.host,
    )
    readonly_secret = os.environ.get("MCP_READONLY_SECRET", "").strip()
    if readonly_secret:
        print("[web-ai-local-mcp] Read-only MCP token enabled (Authorization: Bearer or /mcp/<readonly-token>)", flush=True)
    gated_app = _LanReadOnlyGateMiddleware(
        starlette_app,
        mcp_path=mcp_path,
        secret=secret,
        readonly_secret=readonly_secret,
    )
    uvicorn.run(
        gated_app,
        host=args.host,
        port=args.port,
        log_level=mcp.settings.log_level.lower(),
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
