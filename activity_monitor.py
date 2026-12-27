"""Activity logger and localhost-only project-grouped live diff monitor for web-ai-local-mcp."""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import os
import re
import stat
import threading
import time
import zlib
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from starlette.requests import Request

from safety import get_default_workspace
from activity_scope import infer_project_identity, project_activity_key, _scope_digest
from secrets_guard import redact_secrets

BASE_DIR = Path(__file__).resolve().parent
ACTIVITY_LOG_FILE = BASE_DIR / "activity.log"
ACTIVITY_JSONL_FILE = BASE_DIR / "activity.jsonl"
ARCHIVE_DIR = BASE_DIR / "logs" / "archive"
GROUP_NAMES_FILE = BASE_DIR / "group_names.json"
MAX_MEMORY_EVENTS = 300
MAX_ROLLBACK_SNAPSHOTS = 80
MAX_ROLLBACK_BYTES = 2 * 1024 * 1024
ARCHIVE_AFTER_DAYS = 30
MAX_TEXT_LOG_BYTES = 5 * 1024 * 1024

GROUP_COLORS = [
    "#5b46e8",  # indigo-violet
    "#2563eb",  # cobalt blue
    "#0f766e",  # teal
    "#d97706",  # amber
    "#dc2626",  # crimson
    "#7c3aed",  # purple
    "#0284c7",  # sky
    "#be185d",  # rose
]

_LOCK = threading.Lock()
_EVENTS: deque[dict[str, Any]] = deque(maxlen=MAX_MEMORY_EVENTS)
_EVENT_SEQ = 0
_ROLLBACK_STORE: dict[int, dict[str, Any]] = {}
_ROLLBACK_ORDER: deque[int] = deque()
_GROUP_REGISTRY: dict[str, dict[str, Any]] = {}
_GROUP_SEQ = 0
_CUSTOM_NAMES: dict[str, str] = {}
_LAST_ARCHIVE_DAY: str = ""
_STATE_VERSION = 0
_SNAPSHOT_CACHE_VERSION = -1
_SNAPSHOT_CACHE: dict[tuple[bool, str, bool], tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]] = {}


def _bump_state_version_locked() -> None:
    global _STATE_VERSION, _SNAPSHOT_CACHE_VERSION
    _STATE_VERSION += 1
    if _SNAPSHOT_CACHE:
        _SNAPSHOT_CACHE.clear()
    _SNAPSHOT_CACHE_VERSION = _STATE_VERSION


def claim_rollback_snapshot(event_id: int) -> tuple[str, dict[str, Any] | None]:
    """Atomically claim an in-memory rollback snapshot to prevent concurrent double-rollback."""
    eid = int(event_id)
    with _LOCK:
        snap = _ROLLBACK_STORE.get(eid)
        if snap is None:
            return "not_found", None
        if snap.get("rolled_back"):
            return "already_rolled_back", None
        if snap.get("rolling_back"):
            return "in_progress", None
        snap["rolling_back"] = True
        return "claimed", dict(snap)


def release_rollback_claim(event_id: int) -> None:
    """Release an in-progress rollback claim when rollback aborts due to conflict or error."""
    eid = int(event_id)
    with _LOCK:
        snap = _ROLLBACK_STORE.get(eid)
        if snap is not None and not snap.get("rolled_back"):
            snap["rolling_back"] = False


def commit_rollback_snapshot(event_id: int) -> None:
    """Mark a claimed rollback snapshot as consumed and free its stored before_bytes."""
    eid = int(event_id)
    with _LOCK:
        snap = _ROLLBACK_STORE.get(eid)
        if snap is not None:
            snap["rolling_back"] = False
            snap["rolled_back"] = True
            snap["before_bytes"] = None
        for ev in _EVENTS:
            if ev.get("id") == eid:
                ev["can_rollback"] = False
                ev["rolled_back"] = True
                break
        _bump_state_version_locked()


def archive_old_logs_locked(today: date | None = None) -> int:
    """Compress activity.jsonl records older than ARCHIVE_AFTER_DAYS into daily .jsonl.gz files."""
    global _LAST_ARCHIVE_DAY
    ref_day = today or datetime.now().date()
    today_str = ref_day.isoformat()
    if _LAST_ARCHIVE_DAY == today_str:
        return 0

    archived_count = 0
    succeeded = True
    if ACTIVITY_JSONL_FILE.is_file():
        cutoff = ref_day - timedelta(days=ARCHIVE_AFTER_DAYS)
        to_archive: dict[str, list[str]] = {}
        keep_lines: list[str] = []
        tmp_path = ACTIVITY_JSONL_FILE.with_suffix(".jsonl.tmp")
        try:
            with ACTIVITY_JSONL_FILE.open("r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    day_key = ""
                    try:
                        obj = json.loads(stripped)
                        iso_val = str(obj.get("iso_time") or "")
                        if len(iso_val) >= 10:
                            parsed = date.fromisoformat(iso_val[:10])
                            if parsed < cutoff:
                                day_key = parsed.isoformat()
                    except Exception:
                        pass
                    if day_key:
                        to_archive.setdefault(day_key, []).append(stripped)
                    else:
                        keep_lines.append(stripped)

            if to_archive:
                ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(ARCHIVE_DIR, 0o700)
                except OSError:
                    pass
                # Write new trimmed activity.jsonl first to temp file before committing archives
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as tf:
                    for ln in keep_lines:
                        tf.write(ln + "\n")
                    tf.flush()
                    try:
                        os.fsync(tf.fileno())
                    except OSError:
                        pass

                def _archive_line_key(raw_ln: str) -> tuple[Any, ...]:
                    try:
                        obj = json.loads(raw_ln)
                        if isinstance(obj, dict):
                            ev_id = obj.get("id")
                            iso_t = obj.get("iso_time")
                            if isinstance(ev_id, (str, int)) and not isinstance(ev_id, bool) and iso_t:
                                return (
                                    "ev",
                                    str(ev_id),
                                    str(iso_t),
                                    str(obj.get("action") or ""),
                                    str(obj.get("task_id") or ""),
                                    str(obj.get("run_id") or ""),
                                )
                    except Exception:
                        pass
                    return ("raw", raw_ln.rstrip("\r\n"))

                for day_key, lines in sorted(to_archive.items()):
                    gz_path = ARCHIVE_DIR / f"{day_key}.jsonl.gz"
                    merged_map: dict[tuple[Any, ...], str] = {}
                    corrupt_existing = False
                    if gz_path.is_file():
                        try:
                            with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as existing_gz:
                                for ex_ln in existing_gz:
                                    ex_s = ex_ln.strip()
                                    if not ex_s:
                                        continue
                                    merged_map[_archive_line_key(ex_s)] = ex_s
                        except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
                            # 保留已成功解码的前半段行，并将损坏原归档备份后再重建
                            corrupt_existing = True
                            try:
                                backup_path = ARCHIVE_DIR / f"{day_key}.jsonl.gz.corrupt.{int(time.time())}"
                                os.replace(gz_path, backup_path)
                            except OSError:
                                pass

                    added_for_day = 0
                    updated_for_day = 0
                    for ln in lines:
                        k = _archive_line_key(ln)
                        if k not in merged_map:
                            added_for_day += 1
                            merged_map[k] = ln
                        elif merged_map[k] != ln:
                            updated_for_day += 1
                            merged_map[k] = ln

                    if added_for_day > 0 or updated_for_day > 0 or corrupt_existing or not gz_path.is_file():
                        gz_tmp = ARCHIVE_DIR / f"{day_key}.jsonl.gz.tmp"
                        try:
                            gz_fd = os.open(gz_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                            with os.fdopen(gz_fd, "wb") as raw_gz:
                                with gzip.GzipFile(fileobj=raw_gz, mode="wb") as gz:
                                    gz.write(("\n".join(merged_map.values()) + "\n").encode("utf-8"))
                                raw_gz.flush()
                                try:
                                    os.fsync(raw_gz.fileno())
                                except OSError:
                                    pass
                            os.replace(gz_tmp, gz_path)
                        finally:
                            try:
                                gz_tmp.unlink(missing_ok=True)
                            except OSError:
                                pass
                    archived_count += added_for_day
                os.replace(tmp_path, ACTIVITY_JSONL_FILE)
        except OSError:
            succeeded = False
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    # Keep plain-text activity.log bounded if it grows beyond MAX_TEXT_LOG_BYTES
    tmp_log = ACTIVITY_LOG_FILE.with_suffix(".log.tmp")
    try:
        if ACTIVITY_LOG_FILE.is_file() and ACTIVITY_LOG_FILE.stat().st_size > MAX_TEXT_LOG_BYTES:
            tail_lines = ACTIVITY_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-2000:]
            fd = os.open(tmp_log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as tf:
                tf.write("\n".join(tail_lines) + "\n")
            os.replace(tmp_log, ACTIVITY_LOG_FILE)
    except OSError:
        succeeded = False
    finally:
        try:
            tmp_log.unlink(missing_ok=True)
        except OSError:
            pass

    if succeeded:
        _LAST_ARCHIVE_DAY = today_str

    return archived_count


def _shorten_path(raw_path: str) -> str:
    """Shorten paths under the active default workspace or HOME for readable display."""
    if not raw_path:
        return ""
    try:
        p = Path(raw_path)
        ws = get_default_workspace()
        if p.is_relative_to(ws):
            return str(p.relative_to(ws))
        try:
            p_res = p.resolve()
            if p_res.is_relative_to(ws):
                return str(p_res.relative_to(ws))
        except OSError:
            pass
        home = Path.home()
        if p.is_relative_to(home):
            return "~/" + str(p.relative_to(home))
    except Exception:
        pass
    return raw_path


def _extract_cwd_from_detail(detail: str) -> str:
    """Extract '(cwd: ...)' from run_command detail text when reloading history."""
    if not detail:
        return ""
    for line in detail.splitlines()[:10]:
        s = line.strip()
        if s.startswith("(cwd: ") and s.endswith(")"):
            return s[6:-1].strip()
    return ""


def _infer_project_identity(*paths: str) -> tuple[str, str] | None:
    return infer_project_identity(get_default_workspace(), *paths)


def activity_scope_identity(path: str) -> str:
    """Internal opaque scope identity; never includes the absolute path."""
    identity = _infer_project_identity(path)
    return _scope_digest(identity[1]) if identity is not None else ""


def _project_activity_key(identity: tuple[str, str]) -> str:
    return project_activity_key(identity)


def _project_key_parts(key: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"project:([0-9a-f]{64}):([^\x00-\x1f\x7f/\\]{1,100})", key)
    return (match[1], match[2]) if match else None


def _plain_group_label(key: str) -> str:
    parts = _project_key_parts(key)
    return parts[1] if parts else key


def _infer_project_key(*paths: str) -> str:
    identity = _infer_project_identity(*paths)
    return identity[0] if identity is not None else "其他操作"


def _unassigned_activity_group(action: str) -> str:
    if action in {"delegate_aistudio_web", "delegate_aistudio_followup"}:
        return "未归属 · AI Studio"
    if action in {"delegate_task", "get_pending_task", "report_task_done"}:
        return "未归属 · 网页委派"
    if action in {"start_background_command", "get_background_job", "wait_background_job",
                  "list_background_jobs", "stop_background_job", "send_job_input", "control_background_job", "background_job"}:
        return "未归属 · 后台任务"
    if action in {"run_command", "batch_run_commands", "run_admin_command"}:
        return "未归属 · 命令"
    if action in {"read_file", "batch_read_files", "get_file_info", "get_file_outline",
                  "read_image", "list_files", "search_files", "batch_search_files", "search_and_read"}:
        return "未归属 · 文件读取"
    return "其他操作"


def combine_activity_groups(groups: list[str], action: str) -> str:
    distinct = set(groups)
    if not distinct:
        return _unassigned_activity_group(action)
    if len(distinct) == 1:
        return next(iter(distinct))
    if any(g.startswith("未归属 · ") or g in {"其他操作", "跨范围操作"} for g in distinct):
        return "跨范围操作"
    return "跨项目操作"


def activity_group_key(action: str, target: str = "", project_hint: str = "",
                       project_hints: list[str] | None = None) -> str:
    """Use provided scope metadata; never infer a project from a prompt or command."""
    if project_hints is not None:
        identities = [_infer_project_identity(p) for p in project_hints]
        known = {identity for identity in identities if identity is not None}
        if not known:
            return _unassigned_activity_group(action)
        if any(identity is None for identity in identities):
            return "跨范围操作"
        if len(known) > 1:
            return "跨项目操作"
        return _project_activity_key(next(iter(known)))
    identity = _infer_project_identity(project_hint or target)
    return _project_activity_key(identity) if identity is not None else _unassigned_activity_group(action)


def _historical_activity_group(item: dict[str, Any]) -> str:
    action = str(item.get("action") or "")
    group = item.get("session_id")
    # Today's workspace may no longer be the one used at write time. The old
    # group is authoritative; missing metadata stays unassigned rather than
    # guessing from an opaque session/job ID or a newly changed workspace.
    if isinstance(group, str) and group and group != "其他操作":
        if not any(ch in group for ch in "\x00\r\n/\\") and len(group) <= 256:
            return group
    if action in {"run_command", "start_background_command", "run_admin_command"}:
        cwd_hint = _extract_cwd_from_detail(str(item.get("detail") or ""))
        if cwd_hint:
            ident = _infer_project_identity(cwd_hint)
            if ident is not None and ident[0] == "工作区通用":
                return ident[0]
    return _unassigned_activity_group(action)


def _format_group_label(info: dict[str, Any]) -> str:
    custom = (info.get("custom_name") or "").strip()
    if custom:
        return custom
    key = str(info.get("group_key") or "其他操作")
    label = _plain_group_label(key)
    siblings = [other for other in _GROUP_REGISTRY if other != key and _plain_group_label(other) == label]
    if not siblings:
        return label
    parts = _project_key_parts(key)
    if parts:
        return f"{label} · {parts[0][:8]}"
    if any(_project_key_parts(other) for other in siblings):
        # No proof which canonical root produced old basename-only records.
        return f"{label}（历史）"
    return label


def _load_custom_names() -> None:
    if not GROUP_NAMES_FILE.is_file():
        return
    try:
        data = json.loads(GROUP_NAMES_FILE.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    _CUSTOM_NAMES[k] = v.strip()[:40]
    except Exception:
        pass


def _save_custom_names_locked() -> None:
    try:
        GROUP_NAMES_FILE.write_text(
            json.dumps(_CUSTOM_NAMES, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def _register_group_locked(group_key: str) -> dict[str, Any]:
    global _GROUP_SEQ
    key = (group_key or "其他操作").strip() or "其他操作"
    existing = _GROUP_REGISTRY.get(key)
    if existing is not None:
        if key in _CUSTOM_NAMES:
            existing["custom_name"] = _CUSTOM_NAMES[key]
        existing["group_label"] = _format_group_label(existing)
        return existing

    _GROUP_SEQ += 1
    color = GROUP_COLORS[(_GROUP_SEQ - 1) % len(GROUP_COLORS)]
    info = {
        "group_key": key,
        "custom_name": _CUSTOM_NAMES.get(key, ""),
        "group_color": color,
    }
    _GROUP_REGISTRY[key] = info
    label = _plain_group_label(key)
    for item in _GROUP_REGISTRY.values():
        if _plain_group_label(str(item["group_key"])) == label:
            item["group_label"] = _format_group_label(item)
    return info


def _load_recent_from_disk() -> None:
    """Archive logs older than 30 days, then preload custom names and recent events from disk."""
    global _EVENT_SEQ
    _load_custom_names()
    archive_old_logs_locked()
    if not ACTIVITY_JSONL_FILE.is_file():
        return
    try:
        max_tail_bytes = 512 * 1024
        with ACTIVITY_JSONL_FILE.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size > max_tail_bytes:
                f.seek(size - max_tail_bytes)
                f.readline()  # discard partial first line
            else:
                f.seek(0)
            raw = f.read().decode("utf-8", errors="replace")
        for line in raw.splitlines()[-MAX_MEMORY_EVENTS:]:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    gkey = _historical_activity_group(item)
                    ginfo = _register_group_locked(gkey)
                    item["session_id"] = ginfo["group_key"]
                    item["session_label"] = ginfo["group_label"]
                    item["session_color"] = ginfo["group_color"]
                    _EVENTS.append(item)
                    _EVENT_SEQ = max(_EVENT_SEQ, int(item.get("id", 0)))
            except Exception:
                continue
    except OSError:
        pass


_load_recent_from_disk()


def rename_session(session_id: str, new_name: str) -> dict[str, Any]:
    """Set or clear a custom display name for a project group."""
    key = (session_id or "其他操作").strip() or "其他操作"
    cleaned = (new_name or "").strip()[:40]
    with _LOCK:
        if cleaned:
            _CUSTOM_NAMES[key] = cleaned
        else:
            _CUSTOM_NAMES.pop(key, None)
        _save_custom_names_locked()

        info = _register_group_locked(key)
        info["custom_name"] = cleaned
        info["group_label"] = _format_group_label(info)
        _bump_state_version_locked()
        return {
            "session_id": info["group_key"],
            "session_label": info["group_label"],
            "custom_name": info["custom_name"],
            "session_color": info["group_color"],
        }


def _terminal_log_all_enabled() -> bool:
    """Return True when terminal activity.log should include read-only operations as well."""
    raw = os.environ.get("MCP_TERMINAL_LOG_ALL", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def record_activity(
    action: str,
    target: str,
    summary: str,
    *,
    category: str = "mutation",
    detail: str = "",
    status: str = "ok",
    print_to_terminal: bool = True,
    session_id: str = "",
    client_name: str = "",
    project_hint: str = "",
    project_hints: list[str] | None = None,
    group_key: str = "",
    activity_phase: str = "",
    duration_ms: int | None = None,
    rollback_snapshot: dict[str, Any] | None = None,
    task_id: str = "",
    run_id: str = "",
) -> dict[str, Any]:
    """Record a tool event grouped cleanly by project/repo."""
    global _EVENT_SEQ
    now = datetime.now()
    ts_display = now.strftime("%H:%M:%S")
    ts_iso = now.isoformat(timespec="seconds")
    short_target = redact_secrets(_shorten_path(target))
    safe_summary = redact_secrets(summary)
    safe_detail = redact_secrets(detail[:131072])[:12000] if detail else ""
    gkey = group_key or activity_group_key(action, target, project_hint, project_hints)

    icons = {
        "edit_file": "✏️  修改文件",
        "batch_edit_files": "✏️  批量修改",
        "batch_edit_and_verify": "🧪 修改并验证",
        "write_file": "📝 写入文件",
        "rollback_file": "↩️ 撤销改动",
        "run_command": "💻 执行命令",
        "batch_run_commands": "⚡ 并行命令",
        "start_background_command": "🚀 后台任务",
        "get_background_job": "⏳ 查询进度",
        "wait_background_job": "⏱️ 等待后台",
        "list_background_jobs": "📋 后台列表",
        "stop_background_job": "🛑 停止任务",
        "send_job_input": "⌨️ 后台输入",
        "control_background_job": "🎛️ 控制后台",
        "background_job": "🎛️ 后台任务",
        "run_admin_command": "🔐 管理员命令",
        "high_risk_approval": "🛡️ 高危确认",
        "read_file": "📖 读取文件",
        "batch_read_files": "📚 批量读取",
        "get_file_info": "📄 文件信息",
        "get_file_outline": "🗂️ 代码大纲",
        "read_image": "🖼️  查看图片",
        "capture_simulator": "📱 模拟器截图",
        "list_files": "📂 查看目录",
        "inspect_project": "🧭 项目速览",
        "codegraph_explore": "🕸️ 代码图谱",
        "check_diagnostics": "🩺 编译诊断",
        "build_context_pack": "📦 上下文包",
        "run_readonly_script": "🐍 代码模式",
        "search_files": "🔍 搜索代码",
        "batch_search_files": "🔎 批量搜索",
        "search_and_read": "🎯 搜索并直读",
        "permission_change": "🛡️ 权限切换",
        "worktree_manage": "🌿 隔离分支",
        "swarm": "🐝 Swarm 协作板",
        "swarm_board": "🐝 Swarm 协作板",
        "ask_local_ai": "🧠 本地 AI",
        "run_local_subagents": "🤖 本地子代理",
        "ask_user_question": "💬 本地提问",
        "session_handoff": "🔄 跨号接力",
        "handoff": "🤝 跨窗接力",
        "read_handoff": "🤝 读取接力",
        "write_handoff": "💾 保存接力",
        "hot_restart": "🔄 服务热重启",
        "workspace_switch": "📂 切换工作区",
        "delegate_task": "📨 派发委派任务",
        "delegate_aistudio_web": "🧪 AI Studio 复审",
        "delegate_aistudio_followup": "🔁 AI Studio 追问",
        "get_pending_task": "📥 领取委派任务",
        "report_task_done": "✅ 回传委派报告",
        "skills": "📚 本地 Skills",
        "list_skills": "📚 查看 Skills",
        "read_skill": "📘 读取 Skill",
        "get_recent_handoff": "🤝 读取交接",
        "list_project_memory": "🧠 查看记忆",
        "project_memory": "🧠 项目记忆",
        "read_project_memory": "📖 读取记忆",
        "save_project_memory": "💾 保存记忆",
    }
    label = icons.get(action, f"🔧 {action}")
    if status == "blocked":
        label = f"🚫 已拦截·{label}"
    elif status != "ok":
        label = f"⚠️  {label}"

    clean_duration: int | None = None
    if duration_ms is not None:
        try:
            clean_duration = max(0, int(duration_ms))
        except (TypeError, ValueError):
            clean_duration = None

    with _LOCK:
        if _LAST_ARCHIVE_DAY != now.date().isoformat():
            archive_old_logs_locked(now.date())
        _EVENT_SEQ += 1
        ginfo = _register_group_locked(gkey)
        event: dict[str, Any] = {
            "id": _EVENT_SEQ,
            "time": ts_display,
            "iso_time": ts_iso,
            "action": action,
            "label": label,
            "category": category,
            "target": short_target,
            "full_target": redact_secrets(target),
            "summary": safe_summary,
            "detail": safe_detail,
            "status": status,
            "session_id": ginfo["group_key"],
            "session_label": ginfo["group_label"],
            "session_color": ginfo["group_color"],
            "client_name": client_name,
        }
        if clean_duration is not None:
            event["duration_ms"] = clean_duration
        if activity_phase in {"running", "stalled", "finished", "partial", "failed"}:
            event["activity_phase"] = activity_phase
        clean_tid = str(task_id or "").strip()
        if clean_tid and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", clean_tid):
            event["task_id"] = clean_tid
        clean_rid = str(run_id or "").strip()
        if clean_rid and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", clean_rid):
            event["run_id"] = clean_rid

        try:
            fd = os.open(ACTIVITY_JSONL_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as jf:
                jf.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass

        if rollback_snapshot is not None and status == "ok":
            before_existed = bool(rollback_snapshot.get("before_existed"))
            before_bytes = rollback_snapshot.get("before_bytes")
            valid_before = (not before_existed) or (
                isinstance(before_bytes, (bytes, bytearray)) and len(before_bytes) <= MAX_ROLLBACK_BYTES
            )
            snap_copy = {
                "event_id": _EVENT_SEQ,
                "action": action,
                "target_path": str(rollback_snapshot.get("target_path") or ""),
                "before_existed": before_existed,
                "before_bytes": bytes(before_bytes) if (before_existed and isinstance(before_bytes, (bytes, bytearray))) else None,
                "after_sha256": str(rollback_snapshot.get("after_sha256") or ""),
                "rolling_back": False,
                "rolled_back": False,
            }
            if valid_before and snap_copy["target_path"] and snap_copy["after_sha256"]:
                _ROLLBACK_STORE[_EVENT_SEQ] = snap_copy
                _ROLLBACK_ORDER.append(_EVENT_SEQ)
                while len(_ROLLBACK_STORE) > MAX_ROLLBACK_SNAPSHOTS and _ROLLBACK_ORDER:
                    old_id = _ROLLBACK_ORDER.popleft()
                    _ROLLBACK_STORE.pop(old_id, None)
                    for old_ev in _EVENTS:
                        if old_ev.get("id") == old_id:
                            old_ev["can_rollback"] = False
                            break
                event["can_rollback"] = True
                event["rolled_back"] = False

        _EVENTS.append(event)
        _bump_state_version_locked()

        should_print = print_to_terminal or _terminal_log_all_enabled() or (status != "ok")
        if should_print:
            log_line = f"[{ts_display}] [{ginfo['group_label']}] {label}：{short_target}"
            if safe_summary:
                log_line += f"（{safe_summary}）"
            try:
                lfd = os.open(str(ACTIVITY_LOG_FILE), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(lfd, "a", encoding="utf-8") as lf:
                    lf.write(log_line + "\n")
            except OSError:
                pass

    try:
        from mcp_server.tool_metrics import record_tool_call

        record_tool_call(action, duration_ms=clean_duration, is_error=(status != "ok"))
    except Exception:
        pass

    return event


def get_delegate_lifecycle_view(session_id: str = "all", only_errors: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Project-scoped view of durable CLI start/end metadata (not HTTP turn success)."""
    from delegate_records import recent_lifecycles
    records = recent_lifecycles()
    rows: list[dict[str, Any]] = []
    groups: dict[str, dict[str, Any]] = {}
    visible: list[dict[str, Any]] = []
    labels = {"review": "独立代码审查", "verify-and-review": "独立代码审查",
              "visual-acceptance": "独立视觉验收", "verify": "独立测试核验", "custom": "独立委派"}
    statuses = {"running": "进行中", "passed": "通过", "failed": "发现问题",
                "incomplete": "未查完 / 报告不完整", "needs_human": "需要人工",
                "cancelled": "已取消", "error": "执行失败"}
    with _LOCK:
        old_groups = len(_GROUP_REGISTRY)
        for record in records:
            group = str(record["group_key"])
            _register_group_locked(group)
        if len(_GROUP_REGISTRY) != old_groups:
            _bump_state_version_locked()
        infos = {k: dict(v) for k, v in _GROUP_REGISTRY.items()}
    for r in records:
        group = str(r["group_key"])
        state = str(r["state"])
        started = r.get("started_at")
        ended = r.get("finished_at")
        if type(started) not in (int, float) or started <= 0:
            continue
        if state == "running":
            # A killed process may never submit a terminal event. Do not infer
            # success; leave an explicit incomplete/unknown end when it is gone.
            pid = r.get("pid")
            if type(pid) is int and pid > 0:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    state = "incomplete"
                except (PermissionError, OSError, OverflowError):
                    pass
        if only_errors and state in ("running", "passed"):
            continue
        title = labels.get(r.get("mode"), "独立委派")
        info = infos.get(group) or {"group_label": _plain_group_label(group), "group_color": GROUP_COLORS[0], "custom_name": ""}
        phase_list = [("start", started, "开始", "ok")]
        if state != "running" and type(ended) in (int, float):
            phase_list.append(("finish", ended, statuses[state], "ok" if state == "passed" else "error"))
        elif state != "running":
            phase_list.append(("finish_unknown", started, "进程退出，缺少结案回执（结束时刻未知）", "error"))
        for phase, ts, result, status in phase_list:
            if only_errors and status == "ok":
                continue
            try:
                dt = datetime.fromtimestamp(ts)
            except (OverflowError, OSError, ValueError):
                continue
            # JS-safe, stable namespace outside the ordinary activity sequence.
            eid = 10**12 + int(hashlib.sha256((r["run_id"] + phase).encode()).hexdigest()[:12], 16)
            rounds = r.get("rounds")
            duration = r.get("duration_ms")
            suffix = "" if phase == "start" else (" · 追问 " + str(rounds) + " 轮" if type(rounds) is int else " · 追问次数未记录")
            ev = {"id": eid, "time": dt.strftime("%H:%M:%S"), "iso_time": dt.isoformat(timespec="seconds"),
                  "action": "delegate_review", "label": title, "category": "mutation",
                  "target": "委派 #" + r["run_id"][:12], "summary": title + " · " + result + suffix,
                  "detail": "", "status": status, "session_id": group,
                  "session_label": info["group_label"], "session_color": info["group_color"],
                  "activity_phase": "running" if phase == "start" else ("finished" if state == "passed" else "partial" if state == "incomplete" else "failed")}
            if phase == "finish_unknown":
                ev["time"] = "—"
            ev["delegate_phase_order"] = 0 if phase == "start" else 1
            if phase == "finish" and type(duration) is int:
                ev["duration_ms"] = duration
            if session_id in ("", "all", group):
                rows.append(ev)
            g = groups.setdefault(group, {"session_id": group, "session_label": info["group_label"],
                                          "custom_name": info.get("custom_name", ""), "session_color": info["group_color"],
                                          "count": 0, "last_id": 0})
            g["count"] += 1
        if session_id in ("", "all", group):
            # Only bounded, known metadata: no report id, prompt, filesystem paths, PID or raw errors.
            visible.append({"run_id": r["run_id"][:12], "title": title,
                            "session_label": info["group_label"], "session_color": info["group_color"],
                            "state": state, "status_label": statuses[state],
                            "started_at": started, "finished_at": ended if type(ended) in (int, float) else None,
                            "duration_ms": r.get("duration_ms") if type(r.get("duration_ms")) is int else None,
                            "rounds": r.get("rounds") if type(r.get("rounds")) is int else None,
                            "backend": r.get("backend") if r.get("backend") in ("auto","aistudio-web","ai-studio","gemini-web") else "",
                            "has_report": r.get("has_report") is True,
                            "report_complete": r.get("report_complete") if type(r.get("report_complete")) is bool else None,
                            "original_counts": {k:v for k,v in (r.get("original_counts") or {}).items() if k in ("blockers","mediums","minors") and type(v) is int and v >= 0} if isinstance(r.get("original_counts"), dict) else {},
                            "counts": {k: v for k,v in (r.get("counts") or {}).items()
                                       if k in ("blockers","mediums","minors","unchecked") and type(v) is int and v >= 0}
                            if isinstance(r.get("counts"), dict) else {}})
    return rows, list(groups.values()), visible


def get_recent_events(
    only_mutations: bool = False,
    session_id: str = "",
    only_errors: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (events newest-first with live project group labels, active groups summary)."""
    with _LOCK:
        all_items = [dict(e) for e in _EVENTS]
        registry_copy = {k: dict(v) for k, v in _GROUP_REGISTRY.items()}

    for ev in all_items:
        gkey = str(ev.get("session_id") or "其他操作")
        info = registry_copy.get(gkey)
        if info:
            ev["session_label"] = info["group_label"]
            ev["session_color"] = info["group_color"]

    if only_errors:
        base_items = [e for e in all_items if e.get("status") not in ("ok", None, "")]
    elif only_mutations:
        base_items = [e for e in all_items if e.get("category") == "mutation"]
    else:
        base_items = all_items

    counts: dict[str, int] = {}
    last_seen: dict[str, int] = {}
    for ev in base_items:
        gkey = str(ev.get("session_id") or "其他操作")
        counts[gkey] = counts.get(gkey, 0) + 1
        last_seen[gkey] = max(last_seen.get(gkey, 0), int(ev.get("id", 0)))

    groups: list[dict[str, Any]] = []
    for gkey, cnt in counts.items():
        info = registry_copy.get(gkey) or {
            "group_key": gkey,
            "group_label": gkey,
            "custom_name": "",
            "group_color": GROUP_COLORS[0],
        }
        groups.append(
            {
                "session_id": info["group_key"],
                "session_label": info["group_label"],
                "custom_name": info.get("custom_name", ""),
                "session_color": info["group_color"],
                "count": cnt,
                "last_id": last_seen.get(gkey, 0),
            }
        )
    groups.sort(key=lambda s: s["last_id"], reverse=True)

    filtered = base_items
    if session_id and session_id != "all":
        filtered = [e for e in base_items if str(e.get("session_id") or "其他操作") == session_id]
    filtered = list(reversed(filtered))
    return filtered, groups


_FILE_MUTATION_ACTIONS = {"edit_file", "batch_edit_files", "write_file", "save_project_memory"}
_FILE_REVEALABLE_ACTIONS = {
    "edit_file",
    "batch_edit_files",
    "write_file",
    "save_project_memory",
    "read_file",
    "get_file_info",
    "get_file_outline",
    "read_image",
    "capture_simulator",
}
_COMMAND_ACTIONS = {"run_command", "batch_run_commands", "batch_edit_and_verify", "start_background_command", "send_job_input", "control_background_job", "background_job", "run_admin_command", "worktree_manage"}
_ACTION_CLEAN_LABELS = {
    "edit_file": "修改文件",
    "batch_edit_files": "批量修改",
    "batch_edit_and_verify": "修改并验证",
    "write_file": "写入文件",
    "rollback_file": "撤销改动",
    "run_command": "执行命令",
    "batch_run_commands": "并行命令",
    "start_background_command": "后台任务",
    "get_background_job": "查询进度",
    "wait_background_job": "等待后台",
    "list_background_jobs": "后台列表",
    "stop_background_job": "停止任务",
    "send_job_input": "后台输入",
    "control_background_job": "控制后台",
    "background_job": "后台任务",
    "run_admin_command": "管理员命令",
    "high_risk_approval": "高危确认",
    "worktree_manage": "分支工作树",
    "swarm": "Swarm 协作板",
    "swarm_board": "Swarm 协作板",
    "ask_local_ai": "本地 AI",
    "run_local_subagents": "本地子代理",
    "ask_user_question": "本地提问",
    "session_handoff": "跨号接力",
    "handoff": "跨窗接力",
    "read_handoff": "读取接力",
    "write_handoff": "保存接力",
    "hot_restart": "服务热重启",
    "workspace_switch": "切换工作区",
    "delegate_task": "派发委派任务",
    "delegate_aistudio_web": "AI Studio 复审",
    "delegate_aistudio_followup": "AI Studio 追问",
    "get_pending_task": "领取委派任务",
    "report_task_done": "回传委派报告",
    "read_file": "读取文件",
    "batch_read_files": "批量读取",
    "get_file_info": "文件信息",
    "get_file_outline": "代码大纲",
    "read_image": "查看图片",
    "capture_simulator": "模拟器截图",
    "list_files": "查看目录",
    "inspect_project": "项目速览",
    "search_files": "搜索代码",
    "batch_search_files": "批量搜索",
    "search_and_read": "搜索并直读",
    "permission_change": "权限切换",
    "skills": "本地 Skills",
    "list_skills": "查看 Skills",
    "read_skill": "读取 Skill",
    "get_recent_handoff": "读取交接",
    "list_project_memory": "查看记忆",
    "project_memory": "项目记忆",
    "read_project_memory": "读取记忆",
    "save_project_memory": "保存记忆",
}
_ARTIFACT_EXTENSIONS = {
    ".pptx", ".pdf", ".docx", ".xlsx", ".csv",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".html", ".md", ".zip", ".dmg", ".ipa",
}


def is_recorded_file_path(raw_path: str) -> Path | None:
    """Verify an absolute path was recorded in recent successful activity before allowing local reveal."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return None
    want = os.path.normcase(os.path.normpath(cleaned))
    with _LOCK:
        for ev in reversed(_EVENTS):
            if ev.get("status") not in ("ok", None, ""):
                continue
            if str(ev.get("action") or "") not in _FILE_REVEALABLE_ACTIONS:
                continue
            cand = str(ev.get("full_target") or "").strip()
            if not cand:
                continue
            p = Path(cand)
            if not p.is_absolute():
                continue
            if os.path.normcase(os.path.normpath(cand)) == want:
                return p
    return None


_SUMMARY_DIFF_RE = re.compile(r"\+(\d+)\s*/\s*-(\d+)")
_SUMMARY_NEW_LINES_RE = re.compile(r"新建文件，共\s*(\d+)\s*行")


def count_unified_diff_lines(lines: list[str] | tuple[str, ...]) -> tuple[int, int]:
    """Count (+added, -removed) content lines in a unified diff, accurately preserving lines starting with ++/--."""
    in_hunk = False
    added = 0
    removed = 0
    for ln in lines:
        if ln.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if ln.startswith("+"):
            added += 1
        elif ln.startswith("-"):
            removed += 1
    return added, removed


def _extract_diff_line_counts(ev: dict[str, Any]) -> tuple[int, int]:
    """Extract (added_lines, removed_lines) from event summary or unified diff detail."""
    summary = str(ev.get("summary") or "")
    m = _SUMMARY_DIFF_RE.search(summary)
    if m:
        return int(m.group(1)), int(m.group(2))
    m_new = _SUMMARY_NEW_LINES_RE.search(summary)
    if m_new:
        return int(m_new.group(1)), 0
    detail = str(ev.get("detail") or "")
    if detail:
        lines = detail.splitlines()
        if any(ln.startswith("@@ ") for ln in lines):
            return count_unified_diff_lines(lines)
        added = sum(1 for ln in lines if ln.startswith("+"))
        if added > 0:
            return added, 0
    return 0, 0


def _compute_stats_from_items(
    all_items: list[dict[str, Any]],
    session_id: str = "all",
    max_hot_files: int = 15,
) -> dict[str, Any]:
    if session_id and session_id != "all":
        scoped = [e for e in all_items if str(e.get("session_id") or "其他操作") == session_id]
    else:
        scoped = all_items

    total_events = len(scoped)
    total_file_edits = 0
    total_added = 0
    total_removed = 0
    total_commands = 0
    total_errors = 0
    total_duration_ms = 0
    timed_events = 0
    file_map: dict[str, dict[str, Any]] = {}
    artifact_map: dict[str, dict[str, Any]] = {}
    tool_map: dict[str, dict[str, Any]] = {}
    timed_records: list[dict[str, Any]] = []

    for ev in scoped:
        action = str(ev.get("action") or "")
        status = ev.get("status")
        is_ok = status in ("ok", None, "")
        if not is_ok:
            total_errors += 1
        if action in _COMMAND_ACTIONS:
            total_commands += 1

        try:
            ev_id = int(ev.get("id") or 0)
        except (TypeError, ValueError):
            ev_id = 0

        raw_dur = ev.get("duration_ms")
        dur_ms: int | None = None
        if raw_dur is not None:
            try:
                dur_ms = max(0, int(raw_dur))
            except (TypeError, ValueError):
                dur_ms = None

        if action:
            trec = tool_map.get(action)
            if trec is None:
                trec = {
                    "action": action,
                    "label": _ACTION_CLEAN_LABELS.get(action, action),
                    "count": 0,
                    "errors": 0,
                    "timed_count": 0,
                    "total_ms": 0,
                    "max_ms": 0,
                }
                tool_map[action] = trec
            trec["count"] += 1
            if not is_ok:
                trec["errors"] += 1
            if dur_ms is not None:
                trec["timed_count"] += 1
                trec["total_ms"] += dur_ms
                if dur_ms > trec["max_ms"]:
                    trec["max_ms"] = dur_ms
                total_duration_ms += dur_ms
                timed_events += 1
                timed_records.append(
                    {
                        "id": ev_id,
                        "time": str(ev.get("time") or ""),
                        "action": action,
                        "label": trec["label"],
                        "target": str(ev.get("target") or ""),
                        "duration_ms": dur_ms,
                        "status": "ok" if is_ok else "error",
                    }
                )

        if not is_ok:
            continue

        raw_full = str(ev.get("full_target") or "").strip()
        abs_full = raw_full if (raw_full and Path(raw_full).is_absolute()) else ""
        short_t = str(ev.get("target") or abs_full or raw_full).strip()

        if action in _FILE_MUTATION_ACTIONS:
            total_file_edits += 1
            added, removed = _extract_diff_line_counts(ev)
            total_added += added
            total_removed += removed
            key_src = abs_full or short_t
            if not key_src:
                continue
            norm_key = os.path.normcase(os.path.normpath(key_src))
            rec = file_map.get(norm_key)
            if rec is None:
                rec = {
                    "target": short_t,
                    "full_target": abs_full,
                    "name": Path(key_src).name or short_t,
                    "count": 0,
                    "edits": 0,
                    "writes": 0,
                    "added": 0,
                    "removed": 0,
                    "last_id": 0,
                    "last_time": "",
                }
                file_map[norm_key] = rec
            rec["count"] += 1
            rec["added"] += added
            rec["removed"] += removed
            if action in ("edit_file", "batch_edit_files"):
                rec["edits"] += 1
            else:
                rec["writes"] += 1
            if ev_id >= rec["last_id"]:
                rec["last_id"] = ev_id
                rec["last_time"] = str(ev.get("time") or "")
                rec["target"] = short_t
                if abs_full:
                    rec["full_target"] = abs_full

            if Path(key_src).suffix.lower() in _ARTIFACT_EXTENSIONS:
                artifact_map[norm_key] = rec
        elif action in ("read_image", "capture_simulator") and abs_full:
            norm_key = os.path.normcase(os.path.normpath(abs_full))
            if norm_key not in artifact_map:
                artifact_map[norm_key] = {
                    "target": short_t,
                    "full_target": abs_full,
                    "name": Path(abs_full).name or short_t,
                    "count": 1,
                    "edits": 0,
                    "writes": 0,
                    "added": 0,
                    "removed": 0,
                    "last_id": ev_id,
                    "last_time": str(ev.get("time") or ""),
                }

    try:
        cap = max(1, int(max_hot_files))
    except (TypeError, ValueError):
        cap = 15

    hot_files = sorted(
        file_map.values(),
        key=lambda r: (r["added"] + r["removed"], r["count"], r["last_id"]),
        reverse=True,
    )[:cap]

    artifacts = sorted(
        artifact_map.values(),
        key=lambda r: r["last_id"],
        reverse=True,
    )[:20]

    by_tool = []
    for trec in sorted(tool_map.values(), key=lambda r: (r["count"], r["total_ms"]), reverse=True):
        tc = trec["timed_count"]
        by_tool.append(
            {
                "action": trec["action"],
                "label": trec["label"],
                "count": trec["count"],
                "errors": trec["errors"],
                "timed_count": tc,
                "total_ms": trec["total_ms"],
                "avg_ms": int(round(trec["total_ms"] / tc)) if tc > 0 else 0,
                "max_ms": trec["max_ms"],
            }
        )

    slowest = sorted(
        timed_records,
        key=lambda r: (r["duration_ms"], r["id"]),
        reverse=True,
    )[:6]

    return {
        "total_events": total_events,
        "total_file_edits": total_file_edits,
        "total_added": total_added,
        "total_removed": total_removed,
        "total_commands": total_commands,
        "total_errors": total_errors,
        "unique_files": len(file_map),
        "hot_files": hot_files,
        "artifacts": artifacts,
        "tool_metrics": {
            "total_duration_ms": total_duration_ms,
            "timed_events": timed_events,
            "by_tool": by_tool,
            "slowest": slowest,
        },
    }


def get_activity_stats(session_id: str = "all", max_hot_files: int = 15) -> dict[str, Any]:
    """Compute per-project change statistics and hotspot modified files."""
    with _LOCK:
        all_items = [dict(e) for e in _EVENTS]
    return _compute_stats_from_items(all_items, session_id=session_id, max_hot_files=max_hot_files)


def get_activity_snapshot(
    only_mutations: bool = False,
    session_id: str = "",
    only_errors: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Return consistent single-lock snapshot of (events, groups, stats) with idle O(1) caching."""
    global _SNAPSHOT_CACHE_VERSION
    cache_key = (bool(only_mutations), str(session_id or "all"), bool(only_errors))
    with _LOCK:
        cur_ver = _STATE_VERSION
        if _SNAPSHOT_CACHE_VERSION == cur_ver:
            cached = _SNAPSHOT_CACHE.get(cache_key)
            if cached is not None:
                return cached
        all_items = [dict(e) for e in _EVENTS]
        registry_copy = {k: dict(v) for k, v in _GROUP_REGISTRY.items()}

    for ev in all_items:
        gkey = str(ev.get("session_id") or "其他操作")
        info = registry_copy.get(gkey)
        if info:
            ev["session_label"] = info["group_label"]
            ev["session_color"] = info["group_color"]

    if only_errors:
        base_items = [e for e in all_items if e.get("status") not in ("ok", None, "")]
    elif only_mutations:
        base_items = [e for e in all_items if e.get("category") == "mutation"]
    else:
        base_items = all_items

    counts: dict[str, int] = {}
    last_seen: dict[str, int] = {}
    for ev in base_items:
        gkey = str(ev.get("session_id") or "其他操作")
        counts[gkey] = counts.get(gkey, 0) + 1
        try:
            eid = int(ev.get("id", 0))
        except (TypeError, ValueError):
            eid = 0
        last_seen[gkey] = max(last_seen.get(gkey, 0), eid)

    groups: list[dict[str, Any]] = []
    for gkey, cnt in counts.items():
        info = registry_copy.get(gkey) or {
            "group_key": gkey,
            "group_label": gkey,
            "custom_name": "",
            "group_color": GROUP_COLORS[0],
        }
        groups.append(
            {
                "session_id": info["group_key"],
                "session_label": info["group_label"],
                "custom_name": info.get("custom_name", ""),
                "session_color": info["group_color"],
                "count": cnt,
                "last_id": last_seen.get(gkey, 0),
            }
        )
    groups.sort(key=lambda s: s["last_id"], reverse=True)

    filtered = base_items
    if session_id and session_id != "all":
        filtered = [e for e in base_items if str(e.get("session_id") or "其他操作") == session_id]
    filtered = list(reversed(filtered))
    stats = _compute_stats_from_items(all_items, session_id=session_id or "all")
    result = (filtered, groups, stats)
    with _LOCK:
        if _STATE_VERSION == cur_ver:
            if _SNAPSHOT_CACHE_VERSION != cur_ver:
                _SNAPSHOT_CACHE.clear()
                _SNAPSHOT_CACHE_VERSION = cur_ver
            if len(_SNAPSHOT_CACHE) < 16:
                _SNAPSHOT_CACHE[cache_key] = result
    return result


_READ_RESEARCH_ACTIONS = {
    "read_file",
    "batch_read_files",
    "get_file_info",
    "get_file_outline",
    "list_files",
    "search_files",
    "batch_search_files",
    "search_and_read",
    "inspect_project",
    "skills",
    "list_skills",
    "read_skill",
    "list_project_memory",
    "read_project_memory",
    "get_recent_handoff",
    "read_handoff",
    "read_image",
    "capture_simulator",
    "capture_web_page",
}
_BUILD_TEST_CMD_RE = re.compile(
    r"\b(?:xcodebuild|swift\s+(?:build|test)|pytest|py_compile|unittest|npm\s+(?:test|run\s+build)|"
    r"pnpm\s+(?:test|build)|yarn\s+(?:test|build)|cargo\s+(?:build|test)|go\s+(?:build|test)|node\s+--check)\b",
    re.IGNORECASE,
)


def build_live_summary(
    session_id: str = "all",
    running_jobs: list[dict[str, Any]] | None = None,
    pending_approvals: list[dict[str, Any]] | None = None,
    swarm_snap: dict[str, Any] | None = None,
    window_minutes: int = 10,
) -> dict[str, Any]:
    """零延迟、零模型费用的实时状态摘要：归纳当前阶段、涉及文件、改动量、命令与异常信号。"""
    now = datetime.now()
    cutoff = now - timedelta(minutes=max(1, window_minutes))
    running = list(running_jobs or [])
    approvals = list(pending_approvals or [])
    swarm = swarm_snap if isinstance(swarm_snap, dict) else {}

    with _LOCK:
        all_items = [dict(e) for e in _EVENTS]
        registry_copy = {k: dict(v) for k, v in _GROUP_REGISTRY.items()}

    scope_label = "全局"
    if session_id and session_id != "all":
        scoped = [e for e in all_items if str(e.get("session_id") or "其他操作") == session_id]
        running = [j for j in running if str(j.get("session_id") or "") == session_id]
        approvals = [a for a in approvals if not a.get("session_id") or str(a.get("session_id")) == session_id]
        info = registry_copy.get(session_id)
        scope_label = str(info["group_label"]) if info else _plain_group_label(session_id)
    else:
        scoped = all_items

    recent: list[dict[str, Any]] = []
    latest_dt: datetime | None = None
    for ev in scoped:
        raw_iso = ev.get("iso_time")
        iso_raw = raw_iso.strip() if isinstance(raw_iso, str) else ""
        ev_dt: datetime | None = None
        if iso_raw:
            try:
                norm_iso = iso_raw[:-1] + "+00:00" if iso_raw.endswith("Z") else iso_raw
                parsed_dt = datetime.fromisoformat(norm_iso)
                if parsed_dt.tzinfo is not None:
                    parsed_dt = parsed_dt.astimezone().replace(tzinfo=None)
                ev_dt = parsed_dt
            except (ValueError, TypeError):
                ev_dt = None
        if ev_dt is not None:
            if latest_dt is None or ev_dt > latest_dt:
                latest_dt = ev_dt
            if ev_dt >= cutoff:
                recent.append(ev)

    # 统计近期窗口内的文件改动、命令执行与异常
    touched_files: list[str] = []
    seen_files: set[str] = set()
    added_total = 0
    removed_total = 0
    edit_count = 0
    read_count = 0
    cmd_total = 0
    cmd_failed = 0
    build_cmd_count = 0
    anomalies: list[dict[str, Any]] = []

    for apr in approvals:
        anomalies.append(
            {
                "kind": "approval",
                "label": f"待审批：{apr.get('reason') or apr.get('command', '')}",
                "approval_id": str(apr.get("id") or ""),
            }
        )

    stalled_jobs = [j for j in running if j.get("stalled")]
    for sj in stalled_jobs:
        anomalies.append(
            {
                "kind": "stalled_job",
                "label": f"后台卡住：{sj.get('job_id')}（{sj.get('idle_seconds', 0)}s 无输出）",
                "job_id": str(sj.get("job_id") or ""),
            }
        )

    for ev in reversed(recent):
        action = str(ev.get("action") or "")
        status = str(ev.get("status") or "ok")
        target = str(ev.get("target") or "")
        if status in ("error", "blocked") and len(anomalies) < 6:
            clean_lbl = _ACTION_CLEAN_LABELS.get(action, action)
            prefix = "已拦截" if status == "blocked" else "报错"
            anomalies.append(
                {
                    "kind": status,
                    "label": f"{prefix}：{clean_lbl} · {target[:36]}",
                    "event_id": int(ev.get("id") or 0),
                }
            )

    for ev in recent:
        action = str(ev.get("action") or "")
        status = str(ev.get("status") or "ok")
        target = str(ev.get("target") or "")
        if action in _FILE_MUTATION_ACTIONS:
            edit_count += 1
            add_n, rem_n = _extract_diff_line_counts(ev)
            added_total += add_n
            removed_total += rem_n
            fname = Path(target).name if target else ""
            if fname and fname not in seen_files:
                seen_files.add(fname)
                touched_files.append(fname)
        elif action in _COMMAND_ACTIONS:
            cmd_total += 1
            if status not in ("ok", "pending"):
                cmd_failed += 1
            hay = f"{target} {ev.get('summary') or ''} {str(ev.get('detail') or '')[:200]}"
            if _BUILD_TEST_CMD_RE.search(hay):
                build_cmd_count += 1
        elif action in _READ_RESEARCH_ACTIONS:
            read_count += 1
            fname = Path(target).name if target and "." in Path(target).name else ""
            if fname and fname not in seen_files and len(touched_files) < 8:
                seen_files.add(fname)
                touched_files.append(fname)

    # 判定当前所处阶段
    recent_err_count = sum(1 for ev in recent if ev.get("status") in ("error", "blocked"))
    if approvals:
        phase = "等待审批"
        phase_tone = "warn"
    elif recent_err_count > 0 or stalled_jobs:
        # 若最近 3 条内有报错或后台卡住，归为报错排查
        tail3_has_err = any(ev.get("status") in ("error", "blocked") for ev in recent[-3:])
        if tail3_has_err or stalled_jobs:
            phase = "报错排查"
            phase_tone = "err"
        elif running or build_cmd_count > 0:
            phase = "构建测试"
            phase_tone = "cmd"
        elif edit_count > 0:
            phase = "批量改代码"
            phase_tone = "edit"
        else:
            phase = "代码调研"
            phase_tone = "read"
    elif running or (build_cmd_count > 0 and recent and str(recent[-1].get("action") or "") in _COMMAND_ACTIONS):
        phase = "构建测试"
        phase_tone = "cmd"
    elif edit_count > 0:
        phase = "批量改代码"
        phase_tone = "edit"
    elif read_count > 0 or cmd_total > 0:
        phase = "代码调研"
        phase_tone = "read"
    else:
        phase = "空闲"
        phase_tone = "idle"

    # 生成 1~2 句人话概览
    swarm_active = bool(swarm.get("active"))
    swarm_tasks = swarm.get("tasks") or []
    swarm_done = sum(1 for t in swarm_tasks if t.get("status") == "done")
    swarm_progress = f"{swarm_done}/{len(swarm_tasks)}" if swarm_active and swarm_tasks else ""

    if phase == "等待审批":
        first_apr = approvals[0]
        headline = f"有 {len(approvals)} 条高危命令等待人工确认：{first_apr.get('reason') or first_apr.get('command', '')}。"
    elif phase == "空闲":
        if latest_dt is not None:
            idle_mins = max(1, int((now - latest_dt).total_seconds() // 60))
            headline = f"{scope_label}近 {window_minutes} 分钟无新操作，最近一次活跃在 {idle_mins} 分钟前。"
        else:
            headline = f"{scope_label}当前空闲，暂无工具调用记录。"
    elif phase == "报错排查":
        if stalled_jobs:
            headline = f"检测到 {len(stalled_jobs)} 个后台任务长时间无输出，可能已卡住或等待输入。"
        else:
            headline = f"近 {window_minutes} 分钟出现 {recent_err_count} 次报错或拦截，当前正处于排查状态。"
    elif phase == "构建测试":
        if running:
            headline = f"当前有 {len(running)} 个后台任务运行中（{running[0].get('job_id')} · {running[0].get('command', '')[:42]}）。"
        else:
            headline = f"近 {window_minutes} 分钟执行了 {cmd_total} 次命令，正在进行构建或测试校验。"
    elif phase == "批量改代码":
        file_preview = "、".join(touched_files[:3]) + (f" 等 {len(touched_files)} 个文件" if len(touched_files) > 3 else "")
        headline = f"正在修改 {file_preview or '项目文件'}，近 {window_minutes} 分钟累计 +{added_total} / -{removed_total} 行。"
    else:
        file_preview = "、".join(touched_files[:3]) + (f" 等 {len(touched_files)} 个文件" if len(touched_files) > 3 else "")
        headline = f"正在调研代码与项目结构（已查 {read_count} 次" + (f"，涉及 {file_preview}" if file_preview else "") + "）。"

    parts: list[str] = []
    if edit_count > 0:
        parts.append(f"改动 {edit_count} 次（+{added_total}/-{removed_total} 行）")
    if cmd_total > 0:
        parts.append(f"命令 {cmd_total} 次" + (f"（{cmd_failed} 次失败）" if cmd_failed else "（全部成功）"))
    if running:
        parts.append(f"后台运行 {len(running)} 个" + (f"（{len(stalled_jobs)} 个疑似卡住）" if stalled_jobs else ""))
    if swarm_progress:
        parts.append(f"Swarm 进度 {swarm_progress}")
    detail_sentence = "；".join(parts) if parts else f"窗口内共记录 {len(recent)} 条活动。"

    return {
        "phase": phase,
        "phase_tone": phase_tone,
        "scope_label": scope_label,
        "headline": headline,
        "detail_sentence": detail_sentence,
        "anomalies": anomalies,
        "breakdown": {
            "window_minutes": window_minutes,
            "window_events": len(recent),
            "touched_files": touched_files[:8],
            "edit_count": edit_count,
            "added_lines": added_total,
            "removed_lines": removed_total,
            "cmd_total": cmd_total,
            "cmd_failed": cmd_failed,
            "running_jobs_count": len(running),
            "stalled_jobs_count": len(stalled_jobs),
            "pending_approvals_count": len(approvals),
            "swarm_progress": swarm_progress,
        },
    }


_SWARM_LOCK = threading.Lock()
_SWARM_MAX_TASKS = 20
_SWARM_MAX_POSTS = 100
_SWARM_VALID_TASK_STATUSES = {"pending", "in_progress", "review", "done", "blocked"}
_SWARM_MENTION_RE = re.compile(r"@([A-Za-z0-9_.-]{1,32})")
_SWARM_BOARD: dict[str, Any] = {
    "active": False,
    "goal": "",
    "created_at": "",
    "updated_at": "",
    "tasks": [],
    "posts": [],
    "next_post_id": 1,
}


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _normalize_swarm_files(files: list[str] | None) -> list[str]:
    if not isinstance(files, list):
        return []
    out: list[str] = []
    for f in files[:10]:
        s = str(f or "").strip()
        if s and s not in out:
            out.append(s[:160])
    return out


def _copy_swarm_board_locked() -> dict[str, Any]:
    tasks_copy = [
        {
            "id": t["id"],
            "title": t["title"],
            "owner": t["owner"],
            "status": t["status"],
            "files": list(t.get("files") or []),
            "note": t.get("note", ""),
            "updated_at": t.get("updated_at", ""),
        }
        for t in _SWARM_BOARD["tasks"]
    ]
    posts_copy = [
        {
            "id": p["id"],
            "time": p["time"],
            "author": p["author"],
            "mentions": list(p.get("mentions") or []),
            "message": p["message"],
        }
        for p in _SWARM_BOARD["posts"]
    ]
    return {
        "active": bool(_SWARM_BOARD["active"]),
        "goal": str(_SWARM_BOARD["goal"]),
        "created_at": str(_SWARM_BOARD["created_at"]),
        "updated_at": str(_SWARM_BOARD["updated_at"]),
        "tasks": tasks_copy,
        "posts": posts_copy,
    }


def get_swarm_snapshot() -> dict[str, Any]:
    """Return a thread-safe snapshot of the in-memory Swarm coordination board."""
    with _SWARM_LOCK:
        return _copy_swarm_board_locked()


def init_swarm_board(goal: str, tasks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Initialize or reset the Swarm coordination board with a goal and task list."""
    clean_goal = redact_secrets(str(goal or "").strip())[:300]
    now = _now_hms()
    norm_tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    if isinstance(tasks, list):
        for idx, item in enumerate(tasks[:_SWARM_MAX_TASKS], start=1):
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or f"T{idx}").strip()[:24]
            if not tid or tid in seen_ids:
                tid = f"T{idx}"
            seen_ids.add(tid)
            title = redact_secrets(str(item.get("title") or "").strip())[:160]
            if not title:
                continue
            owner = str(item.get("owner") or "worker").strip().lstrip("@")[:32] or "worker"
            raw_status = str(item.get("status") or "pending").strip().lower()
            status = raw_status if raw_status in _SWARM_VALID_TASK_STATUSES else "pending"
            note = redact_secrets(str(item.get("note") or "").strip())[:240]
            norm_tasks.append(
                {
                    "id": tid,
                    "title": title,
                    "owner": owner,
                    "status": status,
                    "files": _normalize_swarm_files(item.get("files")),
                    "note": note,
                    "updated_at": now,
                }
            )
    with _SWARM_LOCK:
        _SWARM_BOARD["active"] = True
        _SWARM_BOARD["goal"] = clean_goal
        _SWARM_BOARD["created_at"] = now
        _SWARM_BOARD["updated_at"] = now
        _SWARM_BOARD["tasks"] = norm_tasks
        _SWARM_BOARD["posts"] = [
            {
                "id": 1,
                "time": now,
                "author": "coordinator",
                "mentions": [],
                "message": f"初始化 Swarm 任务板：{clean_goal}（共 {len(norm_tasks)} 项任务）",
            }
        ]
        _SWARM_BOARD["next_post_id"] = 2
        return _copy_swarm_board_locked()


def update_swarm_task(
    task_id: str,
    status: str = "",
    owner: str = "",
    note: str = "",
    files: list[str] | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Update an existing Swarm task's status, owner, note, or owned file list."""
    tid = str(task_id or "").strip()
    if not tid:
        return False, "错误：task_id 不能为空。", None
    clean_status = str(status or "").strip().lower()
    if clean_status and clean_status not in _SWARM_VALID_TASK_STATUSES:
        allowed = ", ".join(sorted(_SWARM_VALID_TASK_STATUSES))
        return False, f"错误：无效状态 {clean_status!r}，可选值：{allowed}。", None
    now = _now_hms()
    with _SWARM_LOCK:
        if not _SWARM_BOARD["active"]:
            return False, "错误：Swarm 协作板尚未初始化，请先调用 action='init'。", None
        target = None
        for t in _SWARM_BOARD["tasks"]:
            if t["id"] == tid:
                target = t
                break
        if target is None:
            return False, f"错误：未找到任务 {tid}。", None
        if clean_status:
            target["status"] = clean_status
        if owner and str(owner).strip():
            target["owner"] = str(owner).strip().lstrip("@")[:32]
        if note is not None and str(note).strip():
            target["note"] = redact_secrets(str(note).strip())[:240]
        if files is not None:
            target["files"] = _normalize_swarm_files(files)
        target["updated_at"] = now
        _SWARM_BOARD["updated_at"] = now
        return True, f"已更新任务 {tid}（状态：{target['status']}，负责人：@{target['owner']}）。", _copy_swarm_board_locked()


def post_swarm_message(
    author: str,
    message: str,
    mentions: list[str] | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Append a message to the Swarm shared message board."""
    clean_msg = redact_secrets(str(message or "").strip())[:600]
    if not clean_msg:
        return False, "错误：message 不能为空。", None
    clean_author = str(author or "coordinator").strip().lstrip("@")[:32] or "coordinator"
    norm_mentions: list[str] = []
    if isinstance(mentions, list):
        for m in mentions[:8]:
            s = str(m or "").strip().lstrip("@")[:32]
            if s and s not in norm_mentions:
                norm_mentions.append(s)
    for m in _SWARM_MENTION_RE.findall(clean_msg):
        if m not in norm_mentions and len(norm_mentions) < 8:
            norm_mentions.append(m)
    now = _now_hms()
    with _SWARM_LOCK:
        if not _SWARM_BOARD["active"]:
            return False, "错误：Swarm 协作板尚未初始化，请先调用 action='init'。", None
        pid = int(_SWARM_BOARD["next_post_id"])
        _SWARM_BOARD["next_post_id"] = pid + 1
        _SWARM_BOARD["posts"].append(
            {
                "id": pid,
                "time": now,
                "author": clean_author,
                "mentions": norm_mentions,
                "message": clean_msg,
            }
        )
        if len(_SWARM_BOARD["posts"]) > _SWARM_MAX_POSTS:
            _SWARM_BOARD["posts"] = _SWARM_BOARD["posts"][-_SWARM_MAX_POSTS:]
        _SWARM_BOARD["updated_at"] = now
        return True, f"已发布协作板消息 #{pid}（@{clean_author}）。", _copy_swarm_board_locked()


def clear_swarm_board() -> dict[str, Any]:
    """Reset the Swarm coordination board back to inactive."""
    with _SWARM_LOCK:
        _SWARM_BOARD["active"] = False
        _SWARM_BOARD["goal"] = ""
        _SWARM_BOARD["created_at"] = ""
        _SWARM_BOARD["updated_at"] = ""
        _SWARM_BOARD["tasks"] = []
        _SWARM_BOARD["posts"] = []
        _SWARM_BOARD["next_post_id"] = 1
        return _copy_swarm_board_locked()


def _is_loopback_client(host: str) -> bool:
    raw = str(host or "").strip().lower()
    if not raw:
        return False
    if raw == "localhost":
        return True
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    try:
        ip = ipaddress.ip_address(raw)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.is_loopback
    except ValueError:
        return False


def check_same_origin_request(
    request: Request,
    *,
    require_same_origin_post: bool = False,
    require_same_origin_get: bool = False,
) -> bool:
    """Verify same-origin CSRF headers against the request Host header."""
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return False
    if require_same_origin_post:
        ctype = (request.headers.get("content-type") or "").lower()
        media_type = ctype.split(";", 1)[0].strip()
        if media_type != "application/json":
            return False
        sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
        origin = (request.headers.get("origin") or "").strip().lower()
        if not sec_fetch and not origin:
            return False
        if sec_fetch and sec_fetch != "same-origin":
            return False
        if origin and origin not in (
            f"http://{host}",
            f"https://{host}",
        ):
            return False
    elif require_same_origin_get:
        sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
        origin = (request.headers.get("origin") or "").strip().lower()
        if sec_fetch and sec_fetch not in ("same-origin", "none"):
            return False
        if origin and origin not in (
            f"http://{host}",
            f"https://{host}",
        ):
            return False
    return True


def is_local_only_request(
    request: Request,
    *,
    require_same_origin_post: bool = False,
    require_same_origin_get: bool = False,
) -> bool:
    """Strictly allow only direct localhost requests; block proxy/Cloudflare/Tailscale and DNS rebinding."""
    forbidden_headers = (
        "cf-connecting-ip",
        "cf-ray",
        "cf-visitor",
        "tailscale-user-login",
        "tailscale-user-name",
        "tailscale-user-profile-pic",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
        "true-client-ip",
        "forwarded",
        "via",
    )
    for h in forbidden_headers:
        if request.headers.get(h):
            return False

    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return False
        rest = host[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return False
        hostname = host[: end + 1]
    elif ":" in host:
        hostname, port = host.rsplit(":", 1)
        if not port.isdigit():
            return False
    else:
        hostname = host
    if hostname not in ("127.0.0.1", "localhost", "[::1]"):
        return False

    client_host = request.client.host if request.client else ""
    if not _is_loopback_client(client_host):
        return False

    return check_same_origin_request(
        request,
        require_same_origin_post=require_same_origin_post,
        require_same_origin_get=require_same_origin_get,
    )


_ACTIVITY_TEMPLATE_PATH = Path(__file__).resolve().parent / "static" / "activity.html"
_ACTIVITY_TEMPLATE_MAX_BYTES = 5 * 1024 * 1024
_ACTIVITY_TEMPLATE_LOCK = threading.Lock()
_ACTIVITY_TEMPLATE_CACHE: tuple[tuple[int, int, int, int], str] | None = None


def render_activity_html() -> str:
    """Load and cache `/activity` dashboard HTML from `static/activity.html` safely without symlink/TOCTOU races."""
    global _ACTIVITY_TEMPLATE_CACHE
    path = _ACTIVITY_TEMPLATE_PATH
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    with _ACTIVITY_TEMPLATE_LOCK:
        dir_fd = -1
        fd = -1
        try:
            dir_fd = os.open(path.parent, dir_flags)
            fd = os.open(path.name, file_flags, dir_fd=dir_fd)
            st1 = os.fstat(fd)
            if not stat.S_ISREG(st1.st_mode):
                raise FileNotFoundError(f"监控页模板不是常规文件：{path.name}")
            if st1.st_size > _ACTIVITY_TEMPLATE_MAX_BYTES:
                raise ValueError(f"监控页模板超出大小上限：{st1.st_size}")
            cache_key = (st1.st_dev, st1.st_ino, st1.st_mtime_ns, st1.st_size)
            cached = _ACTIVITY_TEMPLATE_CACHE
            if cached is not None and cached[0] == cache_key:
                return cached[1]
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                fd = -1
                content = f.read(_ACTIVITY_TEMPLATE_MAX_BYTES + 1)
                if len(content.encode("utf-8")) > _ACTIVITY_TEMPLATE_MAX_BYTES:
                    raise ValueError("监控页模板读取超出大小上限")
                st2 = os.fstat(f.fileno())
            final_key = (st2.st_dev, st2.st_ino, st2.st_mtime_ns, st2.st_size)
            if final_key == cache_key:
                _ACTIVITY_TEMPLATE_CACHE = (final_key, content)
            return content
        finally:
            if fd >= 0:
                os.close(fd)
            if dir_fd >= 0:
                os.close(dir_fd)


def __getattr__(name: str) -> str:
    if name == "ACTIVITY_PAGE_HTML":
        return render_activity_html()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
