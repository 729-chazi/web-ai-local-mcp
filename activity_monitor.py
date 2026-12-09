"""Activity logger and localhost-only project-grouped live diff monitor for web-ai-local-mcp."""

from __future__ import annotations

import gzip
import ipaddress
import json
import os
import re
import threading
import time
import zlib
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from starlette.requests import Request

from safety import DEFAULT_WORKSPACE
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
                                return ("ev", str(ev_id), str(iso_t), str(obj.get("action") or ""))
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
    """Shorten paths under DEFAULT_WORKSPACE or HOME for readable display."""
    if not raw_path:
        return ""
    try:
        p = Path(raw_path)
        if p.is_relative_to(DEFAULT_WORKSPACE):
            return str(p.relative_to(DEFAULT_WORKSPACE))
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


def _infer_project_key(*paths: str) -> str:
    """Infer a stable project/repo group key from file paths or working directory.

    Gemini Web uses stateless per-call MCP connections, so grouping by inferred
    project/repository keeps parallel chats cleanly separated without creating a
    new tab on every tool call.
    """
    for raw in paths:
        if not raw:
            continue
        try:
            p = Path(raw)
            if not p.is_absolute():
                continue
            if not p.is_relative_to(DEFAULT_WORKSPACE):
                continue

            rel = p.relative_to(DEFAULT_WORKSPACE)
            if not rel.parts:
                continue

            # Trim internal build/worktree subpaths (e.g. Project/.build/wt/branch -> Project)
            clean_parts: list[str] = []
            for part in rel.parts:
                if part in {".build", ".worktrees", "DerivedData", "node_modules", ".git"}:
                    break
                clean_parts.append(part)
            if not clean_parts:
                clean_parts = [rel.parts[0]]

            # Walk TOP-DOWN inside DEFAULT_WORKSPACE with strict priority:
            # 1) outermost .git (true repo boundary, avoids category-folder rule files shadowing sub-repos)
            # 2) outermost rule file (AGENTS.md / GEMINI.md / CLAUDE.md)
            # 3) outermost package/Xcode marker (package.json / pyproject.toml / *.xcodeproj)
            # Stop before descending into dependency/build dirs or symlinks.
            skip_dirs = {
                "node_modules",
                ".venv",
                "venv",
                "Pods",
                "DerivedData",
                "build",
                "dist",
                ".git",
            }
            rule_markers = ("AGENTS.md", "GEMINI.md", "CLAUDE.md")
            secondary_markers = ("package.json", "pyproject.toml")

            cur = DEFAULT_WORKSPACE
            rule_hit = ""
            secondary_hit = ""
            for part in clean_parts:
                if part in skip_dirs:
                    break
                nxt = cur / part
                try:
                    if nxt.is_symlink() or not nxt.is_dir():
                        break
                except OSError:
                    break
                cur = nxt
                try:
                    if (cur / ".git").exists():
                        return cur.name
                    if not rule_hit and any((cur / m).exists() for m in rule_markers):
                        rule_hit = cur.name
                    if not secondary_hit and (
                        any((cur / m).exists() for m in secondary_markers)
                        or any(cur.glob("*.xcodeproj"))
                    ):
                        secondary_hit = cur.name
                except OSError:
                    break

            if rule_hit:
                return rule_hit
            if secondary_hit:
                return secondary_hit

            top = clean_parts[0]
            if top and not top.startswith("."):
                return top
        except Exception:
            continue

    return "其他操作"


def _format_group_label(info: dict[str, Any]) -> str:
    custom = (info.get("custom_name") or "").strip()
    if custom:
        return custom
    return str(info.get("group_key") or "其他操作")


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
    info["group_label"] = _format_group_label(info)
    _GROUP_REGISTRY[key] = info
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
                    cwd_hint = _extract_cwd_from_detail(str(item.get("detail") or ""))
                    gkey = _infer_project_key(str(item.get("full_target") or ""), cwd_hint)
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
    duration_ms: int | None = None,
    rollback_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a tool event grouped cleanly by project/repo."""
    global _EVENT_SEQ
    now = datetime.now()
    ts_display = now.strftime("%H:%M:%S")
    ts_iso = now.isoformat(timespec="seconds")
    short_target = redact_secrets(_shorten_path(target))
    safe_summary = redact_secrets(summary)
    safe_detail = redact_secrets(detail[:131072])[:12000] if detail else ""
    gkey = _infer_project_key(target, project_hint)

    icons = {
        "edit_file": "✏️  修改文件",
        "batch_edit_files": "✏️  批量修改",
        "write_file": "📝 写入文件",
        "rollback_file": "↩️ 撤销改动",
        "run_command": "💻 执行命令",
        "start_background_command": "🚀 后台任务",
        "get_background_job": "⏳ 查询进度",
        "list_background_jobs": "📋 后台列表",
        "stop_background_job": "🛑 停止任务",
        "send_job_input": "⌨️ 后台输入",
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
        "search_files": "🔍 搜索代码",
        "batch_search_files": "🔎 批量搜索",
        "permission_change": "🛡️ 权限切换",
        "worktree_manage": "🌿 隔离分支",
        "swarm_board": "🐝 Swarm 协作板",
        "run_local_subagents": "🤖 本地子代理",
        "ask_user_question": "💬 本地提问",
        "session_handoff": "🔄 跨号接力",
        "hot_restart": "🔄 服务热重启",
        "list_skills": "📚 查看 Skills",
        "read_skill": "📘 读取 Skill",
        "get_recent_handoff": "🤝 读取交接",
        "list_project_memory": "🧠 查看记忆",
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

        try:
            with ACTIVITY_JSONL_FILE.open("a", encoding="utf-8") as jf:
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
                with ACTIVITY_LOG_FILE.open("a", encoding="utf-8") as lf:
                    lf.write(log_line + "\n")
            except OSError:
                pass

    return event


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
_COMMAND_ACTIONS = {"run_command", "start_background_command", "send_job_input", "run_admin_command", "worktree_manage"}
_ACTION_CLEAN_LABELS = {
    "edit_file": "修改文件",
    "batch_edit_files": "批量修改",
    "write_file": "写入文件",
    "rollback_file": "撤销改动",
    "run_command": "执行命令",
    "start_background_command": "后台任务",
    "get_background_job": "查询进度",
    "list_background_jobs": "后台列表",
    "stop_background_job": "停止任务",
    "send_job_input": "后台输入",
    "run_admin_command": "管理员命令",
    "high_risk_approval": "高危确认",
    "worktree_manage": "分支工作树",
    "swarm_board": "Swarm 协作板",
    "run_local_subagents": "本地子代理",
    "ask_user_question": "本地提问",
    "session_handoff": "跨号接力",
    "hot_restart": "服务热重启",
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
    "permission_change": "权限切换",
    "list_skills": "查看 Skills",
    "read_skill": "读取 Skill",
    "get_recent_handoff": "读取交接",
    "list_project_memory": "查看记忆",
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
    "inspect_project",
    "list_skills",
    "read_skill",
    "list_project_memory",
    "read_project_memory",
    "get_recent_handoff",
    "read_image",
    "capture_simulator",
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
        running = [j for j in running if not j.get("session_id") or str(j.get("session_id")) == session_id]
        approvals = [a for a in approvals if not a.get("session_id") or str(a.get("session_id")) == session_id]
        info = registry_copy.get(session_id)
        scope_label = str(info["group_label"]) if info else session_id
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


def is_local_only_request(
    request: Request,
    *,
    require_same_origin_post: bool = False,
    require_same_origin_get: bool = False,
) -> bool:
    """Strictly allow only direct localhost requests; block proxy/Cloudflare and DNS rebinding."""
    forbidden_headers = (
        "cf-connecting-ip",
        "cf-ray",
        "cf-visitor",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-real-ip",
        "forwarded",
    )
    for h in forbidden_headers:
        if request.headers.get(h):
            return False

    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):
        hostname = host.split("]", 1)[0] + "]" if "]" in host else host
    else:
        hostname = host.split(":", 1)[0]
    if hostname not in ("127.0.0.1", "localhost", "[::1]"):
        return False

    client_host = request.client.host if request.client else ""
    if not _is_loopback_client(client_host):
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


ACTIVITY_PAGE_HTML = """<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Web AI Local MCP · 实时监控</title>
  <link rel="icon" type="image/png" href="/favicon.png?v=1.8.1" />
  <style>
    :root, [data-theme="light"] {
      color-scheme: light;
      --bg: #f6f5f1;
      --header-bg: rgba(246, 245, 241, 0.88);
      --surface: #ffffff;
      --surface-subtle: #efeee9;
      --surface-hover: #f3f2ed;
      --code-bg: #faf9f6;
      --border: #e5e3db;
      --border-strong: #d4d1c7;
      --shadow-sm: 0 1px 2px rgba(24, 24, 27, 0.04);
      --shadow-card: 0 1px 3px rgba(24, 24, 27, 0.04), 0 1px 2px rgba(24, 24, 27, 0.02);
      --text: #1c1e24;
      --text-secondary: #525764;
      --muted: #848996;
      --accent: #5b46e8;
      --accent-soft: rgba(91, 70, 232, 0.10);
      --accent-border: rgba(91, 70, 232, 0.30);
      --green: #15803d;
      --green-bg: rgba(22, 163, 74, 0.10);
      --green-line: #22c55e;
      --red: #dc2626;
      --red-bg: rgba(220, 38, 38, 0.09);
      --red-line: #ef4444;
      --amber: #b45309;
      --amber-bg: rgba(217, 119, 6, 0.11);
      --blue: #2563eb;
      --blue-bg: rgba(37, 99, 235, 0.10);
      --code-norm: #3f4450;
    }
    [data-theme="dark"] {
      color-scheme: dark;
      --bg: #09090c;
      --bg-glow: radial-gradient(ellipse 75% 36% at 50% -10%, rgba(129, 140, 248, 0.14), transparent 70%);
      --header-bg: rgba(9, 9, 12, 0.90);
      --surface: #14151a;
      --surface-subtle: #1d1f27;
      --surface-hover: #262934;
      --code-bg: #0d0e12;
      --border: rgba(255, 255, 255, 0.15);
      --border-strong: rgba(255, 255, 255, 0.28);
      --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.55);
      --shadow-card: inset 0 1px 0 rgba(255, 255, 255, 0.08), 0 2px 10px rgba(0, 0, 0, 0.45);
      --text: #ffffff;
      --text-secondary: #d4d8e2;
      --muted: #a6aec0;
      --accent: #b8c4ff;
      --accent-soft: rgba(129, 140, 248, 0.20);
      --accent-border: rgba(165, 180, 252, 0.44);
      --green: #4ade80;
      --green-bg: rgba(74, 222, 128, 0.15);
      --green-line: #22c55e;
      --red: #fda4af;
      --red-bg: rgba(251, 113, 133, 0.16);
      --red-line: #fb7185;
      --amber: #fcd34d;
      --amber-bg: rgba(251, 191, 36, 0.16);
      --blue: #93c5fd;
      --blue-bg: rgba(96, 165, 250, 0.16);
      --code-norm: #e4e7ef;
    }
    [data-theme="dark"] body { -webkit-font-smoothing: auto; }
    [data-theme="dark"] .target { font-weight: 500; }
    [data-theme="dark"] .search-input { background: #171921; border-color: rgba(255, 255, 255, 0.18); }
    [data-theme="dark"] .badge { box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.14); }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", "PingFang SC", sans-serif;
      background-color: var(--bg);
      background-image: var(--bg-glow, none);
      background-repeat: no-repeat;
      color: var(--text);
      line-height: 1.5;
      font-variant-numeric: tabular-nums;
      -webkit-font-smoothing: antialiased;
    }
    svg.ic {
      width: 14px;
      height: 14px;
      stroke: currentColor;
      fill: none;
      stroke-width: 1.75;
      stroke-linecap: round;
      stroke-linejoin: round;
      flex-shrink: 0;
    }
    svg.ic-sm { width: 12px; height: 12px; }
    header {
      position: sticky;
      top: 0;
      z-index: 20;
      background: var(--header-bg);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
      border-bottom: 1px solid var(--border);
    }
    .header-inner {
      max-width: 1060px;
      margin: 0 auto;
      padding: 12px 20px 10px;
    }
    .header-top {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 9px;
      min-width: 0;
    }
    .brand-logo {
      width: 22px;
      height: 22px;
      border-radius: 6px;
      flex-shrink: 0;
      box-shadow: var(--shadow-sm);
    }
    .brand-title {
      font-size: 14.5px;
      font-weight: 600;
      letter-spacing: -0.01em;
      color: var(--text);
      white-space: nowrap;
    }
    .live-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11px;
      font-weight: 500;
      color: var(--text-secondary);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 2px 8px;
      white-space: nowrap;
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--green-line);
      display: inline-block;
      box-shadow: 0 0 0 2px var(--green-bg);
      flex-shrink: 0;
    }
    .dot.paused { background: var(--amber); box-shadow: none; }
    .header-actions {
      display: flex;
      gap: 6px;
      align-items: center;
      flex-wrap: wrap;
    }
    :where(button) {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      font-family: inherit;
      background: var(--surface);
      color: var(--text-secondary);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 5px 10px;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
    }
    :where(button:hover:not(:disabled)) {
      color: var(--text);
      border-color: var(--border-strong);
      background: var(--surface-hover);
    }
    :where(button:disabled) { opacity: 0.45; cursor: default; }
    .btn-icon {
      padding: 5px 8px;
      min-width: 30px;
      justify-content: center;
    }
    .btn-ghost {
      background: var(--surface-subtle);
      border-color: var(--border);
      color: var(--text);
    }
    .btn-ghost:hover:not(:disabled) {
      background: var(--surface-hover);
      border-color: var(--border-strong);
      color: var(--text);
    }
    .toolbar {
      margin-top: 10px;
      display: flex;
      gap: 10px;
      align-items: center;
      flex-wrap: wrap;
    }
    .seg-group {
      display: inline-flex;
      gap: 2px;
      padding: 0;
      border: none;
      border-bottom: 1px solid var(--border);
      border-radius: 0;
      background: transparent;
      flex-shrink: 0;
    }
    .seg-group button {
      border: none;
      border-bottom: 2px solid transparent;
      border-radius: 0;
      background: transparent;
      color: var(--text-secondary);
      padding: 5px 10px;
      margin-bottom: -1px;
      font-size: 12.5px;
      font-weight: 500;
      white-space: nowrap;
    }
    .seg-group button:hover { color: var(--text); background: transparent; }
    .seg-group button.active {
      background: transparent;
      color: var(--accent);
      border-bottom-color: var(--accent);
      font-weight: 600;
      box-shadow: none;
    }
    .search-wrap {
      position: relative;
      flex: 1;
      min-width: 170px;
      max-width: 320px;
    }
    .search-wrap svg.ic {
      position: absolute;
      left: 9px;
      top: 50%;
      transform: translateY(-50%);
      color: var(--muted);
      pointer-events: none;
    }
    .search-input {
      width: 100%;
      background: var(--surface);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 5px 10px 5px 29px;
      font-size: 12.5px;
      font-family: inherit;
      outline: none;
      transition: border-color 0.14s ease, box-shadow 0.14s ease;
    }
    .search-input::placeholder { color: var(--muted); }
    .search-input:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-soft);
    }
    .panel-toggles {
      display: inline-flex;
      gap: 6px;
      align-items: center;
      flex-wrap: wrap;
    }
    .btn-panel {
      background: var(--surface);
      color: var(--text-secondary);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 5px 10px;
      font-size: 12px;
      white-space: nowrap;
    }
    .btn-panel.active {
      background: var(--accent-soft);
      border-color: var(--accent-border);
      color: var(--accent);
    }
    .bg-bar {
      margin-top: 8px;
      display: none;
      flex-direction: column;
      gap: 6px;
      padding: 9px 11px;
      border-radius: 10px;
      background: var(--accent-soft);
      border: 1px solid var(--accent-border);
      font-size: 12px;
    }
    .bg-bar.visible { display: flex; }
    .bg-title { color: var(--accent); font-weight: 600; font-size: 12px; }
    .bg-item {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 6px 10px;
      border-radius: 8px;
      background: var(--surface);
      border: 1px solid var(--border);
      width: 100%;
      min-width: 0;
    }
    .bg-id, .bg-elapsed {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11.5px;
      white-space: nowrap;
      flex-shrink: 0;
      color: var(--muted);
    }
    .bg-id { color: var(--accent); font-weight: 600; }
    .bg-cmd {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      flex: 1;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      color: var(--text);
    }
    .bg-stop-btn {
      padding: 3px 9px;
      font-size: 11.5px;
      border-radius: 6px;
      border: 1px solid rgba(220, 38, 38, 0.35);
      background: transparent;
      color: var(--red);
      white-space: nowrap;
      flex-shrink: 0;
    }
    .bg-stop-btn:hover:not(:disabled) {
      background: var(--red-bg);
      border-color: var(--red);
      color: var(--red);
    }
    .session-bar {
      margin-top: 8px;
      display: flex;
      gap: 6px;
      align-items: center;
      flex-wrap: wrap;
    }
    .session-bar-label { font-size: 11.5px; color: var(--muted); white-space: nowrap; }
    .panel-card .session-bar-label {
      white-space: normal;
      word-break: break-word;
      overflow-wrap: anywhere;
      line-height: 1.55;
    }
    .session-all-btn {
      padding: 3px 9px;
      font-size: 11.5px;
      border-radius: 7px;
    }
    .session-all-btn.active {
      background: var(--accent-soft);
      border-color: var(--accent-border);
      color: var(--accent);
    }
    .session-group {
      display: inline-flex;
      align-items: center;
      max-width: 100%;
      border-radius: 7px;
      overflow: hidden;
      border: 1px solid var(--border);
      background: var(--surface);
    }
    .session-group.active {
      border-color: var(--accent-border);
      background: var(--accent-soft);
    }
    .session-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      border: none;
      border-radius: 0;
      background: transparent;
      padding: 3px 8px;
      font-size: 11.5px;
      color: var(--text-secondary);
      white-space: nowrap;
    }
    .session-group.active .session-pill { color: var(--accent); }
    .rename-btn {
      border: none;
      border-left: 1px solid var(--border);
      border-radius: 0;
      background: transparent;
      padding: 3px 6px;
      color: var(--muted);
    }
    .rename-btn:hover { color: var(--text); background: var(--surface-hover); }
    .session-dot {
      width: 6px; height: 6px; border-radius: 50%; display: inline-block; flex-shrink: 0;
    }
    main { max-width: 1060px; margin: 16px auto 56px; padding: 0 20px; }
    .empty {
      text-align: center;
      color: var(--muted);
      font-size: 13px;
      padding: 52px 16px;
      background: var(--surface);
      border: 1px dashed var(--border-strong);
      border-radius: 12px;
    }
    .panel-card {
      display: none;
      margin-bottom: 12px;
      padding: 14px 16px;
      border-radius: 12px;
      background: var(--surface);
      border: 1px solid var(--border);
      box-shadow: var(--shadow-card);
      overflow: hidden;
    }
    .panel-card.visible { display: block; }
    .panel-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 12px;
      flex-wrap: wrap;
    }
    .panel-title {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 13px;
      font-weight: 600;
      color: var(--text);
    }
    .stats-kpis {
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
      font-size: 12px;
      color: var(--text-secondary);
    }
    .stats-kpi { white-space: nowrap; }
    .stats-kpi strong {
      color: var(--text);
      font-size: 13px;
      margin-right: 3px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }
    .stats-kpi.add strong { color: var(--green); }
    .stats-kpi.del strong { color: var(--red); }
    .stats-kpi.err strong { color: var(--red); }
    .stats-kpi.accent strong { color: var(--accent); }
    .chip-grid {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }
    .chip-wrap {
      display: inline-flex;
      align-items: center;
      max-width: 100%;
      border-radius: 7px;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      overflow: hidden;
    }
    .hot-file-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 8px;
      border: none;
      border-radius: 0;
      font-size: 11.5px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      background: transparent;
      color: var(--text);
      min-width: 0;
    }
    .hot-file-chip:hover { background: var(--surface-hover); }
    .hot-file-chip.active { background: var(--accent-soft); color: var(--accent); }
    .chip-name {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 240px;
    }
    .diff-stat-add { font-size: 11px; color: var(--green); white-space: nowrap; flex-shrink: 0; }
    .diff-stat-del { font-size: 11px; color: var(--red); white-space: nowrap; flex-shrink: 0; }
    .reveal-btn {
      border: none;
      border-left: 1px solid var(--border);
      border-radius: 0;
      padding: 4px 7px;
      background: transparent;
      color: var(--muted);
    }
    .reveal-btn:hover { color: var(--accent); background: var(--accent-soft); }
    .metrics-grid {
      display: grid;
      grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr);
      gap: 16px;
    }
    .metrics-grid > div {
      min-width: 0;
      overflow: hidden;
    }
    @media (max-width: 760px) {
      .metrics-grid { grid-template-columns: minmax(0, 1fr); }
    }
    .metrics-col-title {
      font-size: 11.5px;
      font-weight: 600;
      color: var(--muted);
      margin-bottom: 8px;
      text-transform: uppercase;
      letter-spacing: 0.03em;
    }
    .metric-row {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 5px 8px;
      border-radius: 7px;
      cursor: pointer;
      transition: background 0.12s ease;
      min-width: 0;
      overflow: hidden;
    }
    .metric-row:hover { background: var(--surface-subtle); }
    .metric-name {
      font-size: 12px;
      font-weight: 500;
      color: var(--text);
      min-width: 74px;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .metric-bar-track {
      flex: 1;
      height: 6px;
      border-radius: 999px;
      background: var(--surface-subtle);
      overflow: hidden;
      min-width: 24px;
    }
    .metric-bar-fill {
      height: 100%;
      border-radius: 999px;
      background: var(--accent);
    }
    .metric-nums {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      color: var(--text-secondary);
      white-space: nowrap;
      flex-shrink: 1;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .metric-err-pill {
      font-size: 10.5px;
      color: var(--red);
      background: var(--red-bg);
      padding: 1px 5px;
      border-radius: 4px;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .slow-row {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 5px 8px;
      border-radius: 7px;
      cursor: pointer;
      transition: background 0.12s ease;
      min-width: 0;
      overflow: hidden;
    }
    .slow-row:hover { background: var(--surface-subtle); }
    .slow-dur {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      font-weight: 600;
      color: var(--accent);
      background: var(--accent-soft);
      padding: 1px 6px;
      border-radius: 5px;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .slow-target {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11.5px;
      color: var(--text-secondary);
      flex: 1;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 11px;
      margin-bottom: 8px;
      overflow: hidden;
      box-shadow: var(--shadow-card);
      transition: border-color 0.14s ease;
    }
    .card:hover { border-color: var(--border-strong); }
    .card-head {
      padding: 10px 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 6px 10px;
      cursor: pointer;
    }
    .card-left {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
      max-width: 100%;
      flex: 1 1 280px;
      flex-wrap: wrap;
    }
    .card-right {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px 8px;
      max-width: 100%;
      margin-left: auto;
      flex-shrink: 0;
    }
    .time {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11.5px;
      color: var(--muted);
      white-space: nowrap;
    }
    .session-tag {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11px;
      font-weight: 500;
      padding: 2px 7px;
      border-radius: 5px;
      background: var(--surface-subtle);
      color: var(--text-secondary);
      border: 1px solid var(--border);
      white-space: nowrap;
    }
    .badge {
      font-size: 11px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 5px;
      background: var(--blue-bg);
      color: var(--blue);
      box-shadow: inset 0 0 0 1px rgba(128, 128, 128, 0.12);
      white-space: nowrap;
    }
    [data-theme="dark"] .session-dot { filter: brightness(1.35) saturate(1.15); }
    [data-theme="dark"] .card-head { padding: 11px 16px; }
    [data-theme="dark"] .seg-group { background: transparent; }
    [data-theme="dark"] .seg-group button.active {
      background: transparent;
      color: var(--accent);
      border-bottom-color: var(--accent);
      box-shadow: none;
    }
    .badge.edit { background: var(--amber-bg); color: var(--amber); }
    .badge.write { background: var(--green-bg); color: var(--green); }
    .badge.cmd { background: var(--accent-soft); color: var(--accent); }
    .badge.rollback { background: var(--surface-subtle); color: var(--text-secondary); }
    .badge.err { background: var(--red-bg); color: var(--red); }
    .badge.blocked { background: var(--red-bg); color: var(--red); box-shadow: inset 0 0 0 1px rgba(220, 38, 38, 0.25); }
    .card.blocked { border-left: 3px solid var(--red-line); }
    .perm-group {
      display: inline-flex;
      align-items: center;
      padding: 2px;
      border: 1px solid var(--border-strong);
      border-radius: 9px;
      background: var(--surface-subtle);
      flex-shrink: 0;
      gap: 2px;
    }
    .perm-prefix {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 0 6px 0 7px;
      font-size: 11px;
      font-weight: 600;
      color: var(--muted);
      white-space: nowrap;
      user-select: none;
    }
    .perm-group button {
      border: none;
      border-radius: 6px;
      background: transparent;
      color: var(--text-secondary);
      padding: 4px 9px;
      font-size: 11.5px;
      font-weight: 500;
      white-space: nowrap;
    }
    .perm-group button:hover:not(:disabled) { color: var(--text); background: transparent; }
    .perm-group button.active-full { background: var(--green-bg); color: var(--green); font-weight: 600; }
    .perm-group button.active-confirm { background: var(--blue-bg); color: var(--blue); font-weight: 600; }
    .perm-group button.active-edit { background: var(--amber-bg); color: var(--amber); font-weight: 600; }
    .perm-group button.active-readonly { background: var(--red-bg); color: var(--red); font-weight: 600; }
    [data-theme="dark"] .perm-group { background: #161820; border-color: rgba(255, 255, 255, 0.20); }
    [data-theme="dark"] .perm-group button.active-full {
      background: rgba(74, 222, 128, 0.20);
      color: #4ade80;
    }
    [data-theme="dark"] .perm-group button.active-confirm {
      background: rgba(96, 165, 250, 0.22);
      color: #93c5fd;
    }
    .target {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12.5px;
      color: var(--text);
      word-break: break-all;
    }
    .summary {
      font-size: 12px;
      color: var(--text-secondary);
      white-space: nowrap;
      min-width: 0;
      max-width: min(260px, 100%);
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .dur-pill {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      color: var(--muted);
      background: var(--surface-subtle);
      padding: 1px 6px;
      border-radius: 5px;
      white-space: nowrap;
    }
    .rollback-btn {
      padding: 3px 8px;
      font-size: 11.5px;
      border-radius: 6px;
      background: var(--surface);
      color: var(--text-secondary);
      border: 1px solid var(--border);
      white-space: nowrap;
    }
    .rollback-btn:hover:not(:disabled) {
      color: var(--red);
      border-color: rgba(220, 38, 38, 0.40);
      background: var(--red-bg);
    }
    .rolled-pill {
      font-size: 11px;
      color: var(--muted);
      background: var(--surface-subtle);
      padding: 2px 7px;
      border-radius: 5px;
      white-space: nowrap;
    }
    .chevron {
      color: var(--muted);
      transition: transform 0.16s ease;
    }
    .chevron.open { transform: rotate(180deg); }
    .detail {
      border-top: 1px solid var(--border);
      background: var(--code-bg);
      padding: 10px 0;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      line-height: 1.55;
      overflow-x: auto;
      white-space: pre;
      max-height: 460px;
      overflow-y: auto;
    }
    .diff-add, .diff-del, .diff-hunk, .diff-norm {
      display: block;
      padding: 0 14px;
      border-left: 3px solid transparent;
    }
    .diff-add { background: var(--green-bg); color: var(--green); border-left-color: var(--green-line); }
    .diff-del { background: var(--red-bg); color: var(--red); border-left-color: var(--red-line); }
    .diff-hunk { color: var(--accent); padding-top: 4px; padding-bottom: 2px; }
    .diff-norm { color: var(--code-norm); }
    .swarm-active-dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--green);
      display: none;
      flex-shrink: 0;
    }
    .btn-panel.has-swarm .swarm-active-dot { display: inline-block; }
    .swarm-grid {
      display: grid;
      grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr);
      gap: 14px;
    }
    .swarm-grid > div { min-width: 0; overflow: hidden; }
    @media (max-width: 760px) {
      .swarm-grid { grid-template-columns: minmax(0, 1fr); }
    }
    .swarm-task-list, .swarm-feed {
      display: flex;
      flex-direction: column;
      gap: 8px;
      max-height: 300px;
      overflow-y: auto;
    }
    .swarm-task {
      padding: 8px 10px;
      border-radius: 8px;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      min-width: 0;
    }
    .swarm-task-top {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 4px;
    }
    .swarm-tid {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      font-weight: 600;
      color: var(--muted);
    }
    .swarm-status {
      font-size: 10.5px;
      font-weight: 600;
      padding: 1px 6px;
      border-radius: 4px;
      white-space: nowrap;
    }
    .swarm-status.pending { background: var(--surface); color: var(--text-secondary); border: 1px solid var(--border); }
    .swarm-status.in_progress { background: var(--blue-bg); color: var(--blue); }
    .swarm-status.review { background: var(--amber-bg); color: var(--amber); }
    .swarm-status.done { background: var(--green-bg); color: var(--green); }
    .swarm-status.blocked { background: var(--red-bg); color: var(--red); }
    .swarm-owner {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      color: var(--accent);
      background: var(--accent-soft);
      padding: 1px 6px;
      border-radius: 4px;
      white-space: nowrap;
    }
    .swarm-task-title {
      font-size: 12.5px;
      font-weight: 500;
      color: var(--text);
      word-break: break-word;
    }
    .swarm-task-meta {
      margin-top: 4px;
      font-size: 11.5px;
      color: var(--text-secondary);
      word-break: break-word;
    }
    .swarm-files {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
      margin-top: 5px;
    }
    .swarm-file-pill {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 10.5px;
      padding: 1px 5px;
      border-radius: 4px;
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--text-secondary);
      max-width: 100%;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .swarm-post {
      padding: 7px 10px;
      border-radius: 8px;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      font-size: 12px;
      line-height: 1.45;
      min-width: 0;
    }
    .swarm-post-head {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 3px;
    }
    .swarm-post-body {
      color: var(--text);
      word-break: break-word;
      white-space: pre-wrap;
    }
    .ver-pill {
      display: none;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      font-weight: 600;
      color: var(--muted);
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      padding: 1px 6px;
      border-radius: 5px;
      white-space: nowrap;
    }
    .ver-pill.visible { display: inline-flex; align-items: center; }
    .toast {
      position: fixed;
      top: 16px;
      left: 50%;
      z-index: 999;
      max-width: min(440px, calc(100vw - 28px));
      padding: 11px 16px;
      border-radius: 11px;
      background: var(--surface);
      color: var(--text);
      border: 1.5px solid var(--border-strong);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.24);
      font-size: 13px;
      font-weight: 600;
      line-height: 1.45;
      display: flex;
      align-items: center;
      gap: 9px;
      opacity: 0;
      transform: translate(-50%, -12px);
      pointer-events: none;
      transition: opacity 0.2s ease, transform 0.2s ease;
    }
    .toast.visible { opacity: 1; transform: translate(-50%, 0); pointer-events: none; }
    .toast.ok { border-color: var(--green-line); background: var(--surface); color: var(--green); }
    .toast.err { border-color: var(--red-line); background: var(--surface); color: var(--red); }
    .toast.info { border-color: var(--accent); background: var(--surface); color: var(--text); }
    .toast-dot { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; background: var(--accent); }
    .toast.ok .toast-dot { background: var(--green); box-shadow: 0 0 0 3px var(--green-bg); }
    .toast.err .toast-dot { background: var(--red); box-shadow: 0 0 0 3px var(--red-bg); }
    .toast-close {
      margin-left: auto;
      border: none;
      background: transparent;
      color: var(--muted);
      padding: 2px 4px;
      font-size: 14px;
      line-height: 1;
      cursor: pointer;
      pointer-events: auto;
    }
    .toast-close:hover { color: var(--text); background: transparent; }
    .btn-menu-toggle {
      display: none;
      position: relative;
      padding: 5px 8px;
      border-radius: 8px;
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--text);
      flex-shrink: 0;
    }
    .btn-menu-toggle.open {
      background: var(--accent-soft);
      border-color: var(--accent-border);
      color: var(--accent);
    }
    .menu-active-dot {
      position: absolute;
      top: 3px;
      right: 3px;
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--accent);
      display: none;
    }
    .btn-menu-toggle.has-active:not(.open) .menu-active-dot { display: block; }
    .action-btn-row {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .menu-section-label {
      display: none;
      font-size: 11px;
      font-weight: 600;
      color: var(--muted);
      letter-spacing: 0.02em;
      margin-bottom: 4px;
    }
    @media (max-width: 720px) {
      .header-inner { padding: 8px 12px; }
      .header-top { gap: 8px; }
      .brand { flex: 1; min-width: 0; gap: 7px; }
      .brand-title { font-size: 13.5px; overflow: hidden; text-overflow: ellipsis; }
      .btn-menu-toggle { display: inline-flex; }
      header:not(.menu-open) .header-actions,
      header:not(.menu-open) .header-controls { display: none; }
      header.menu-open .menu-section-label { display: block; }
      header.menu-open .header-actions {
        display: flex;
        flex-direction: column;
        align-items: stretch;
        gap: 10px;
        width: 100%;
        padding: 10px 0 6px;
        margin-top: 6px;
        border-top: 1px solid var(--border);
      }
      header.menu-open .perm-group {
        width: 100%;
        display: grid;
        grid-template-columns: repeat(4, 1fr);
      }
      header.menu-open .perm-prefix { display: none; }
      header.menu-open .perm-group button {
        text-align: center;
        padding: 6px 4px;
      }
      header.menu-open .action-btn-row {
        display: grid;
        grid-template-columns: auto 1fr 1fr 1fr;
        gap: 6px;
        width: 100%;
      }
      header.menu-open .action-btn-row .btn-ghost {
        justify-content: center;
        padding: 6px 8px;
      }
      header.menu-open .header-controls {
        display: block;
        max-height: 62vh;
        overflow-y: auto;
        padding-top: 8px;
        margin-top: 4px;
        border-top: 1px solid var(--border);
        padding-bottom: 4px;
      }
      header.menu-open .toolbar {
        margin-top: 0;
        flex-direction: column;
        align-items: stretch;
        gap: 10px;
      }
      header.menu-open .seg-group {
        width: 100%;
        display: grid;
        grid-template-columns: repeat(3, 1fr);
      }
      header.menu-open .seg-group button { text-align: center; }
      header.menu-open .panel-toggles {
        display: grid;
        grid-template-columns: repeat(2, 1fr);
        gap: 6px;
        width: 100%;
      }
      header.menu-open .panel-toggles .btn-panel {
        justify-content: center;
        width: 100%;
      }
      header.menu-open .session-bar {
        padding-top: 8px;
        border-top: 1px solid var(--border);
      }
      .search-wrap { min-width: 140px; max-width: none; width: 100%; }
    }
    @media (max-width: 460px) {
      .live-pill { padding: 4px 6px; gap: 0; }
      .live-pill #statusText { display: none; }
    }
    @media (max-width: 340px) {
      .ver-pill { display: none !important; }
    }
    /* Top high-risk approval queue */
    .approval-bar {
      display: none;
      margin-bottom: 12px;
      border: 1px solid var(--red-line);
      border-left: 4px solid var(--red-line);
      border-radius: 12px;
      background: var(--surface);
      box-shadow: var(--shadow-card);
      overflow: hidden;
    }
    .approval-bar.visible { display: block; }
    .approval-item {
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .approval-item + .approval-item {
      border-top: 1px solid var(--border);
    }
    .approval-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .approval-title {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      font-weight: 600;
      color: var(--red);
    }
    .approval-meta {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 12px;
      color: var(--text-secondary);
    }
    .approval-countdown {
      font-variant-numeric: tabular-nums;
      font-weight: 600;
      color: var(--amber);
      background: var(--amber-bg);
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
    }
    .approval-cmd {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
      line-height: 1.45;
      color: var(--text);
      background: var(--code-bg);
      padding: 8px 10px;
      border-radius: 8px;
      white-space: pre-wrap;
      word-break: break-all;
    }
    .approval-actions {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
    }
    .btn-reject, .btn-approve {
      border-radius: 8px;
      padding: 5px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: background 0.12s ease, opacity 0.12s ease;
    }
    .btn-reject {
      border: 1px solid var(--border-strong);
      background: var(--surface-subtle);
      color: var(--text);
    }
    .btn-reject:hover:not(:disabled) { background: var(--surface-hover); }
    .btn-approve {
      border: 1px solid var(--red-line);
      background: var(--red-bg);
      color: var(--red);
    }
    .btn-approve:hover:not(:disabled) { opacity: 0.88; }
    .btn-reject:disabled, .btn-approve:disabled { opacity: 0.5; cursor: not-allowed; }
    /* Top live summary card */
    .live-summary-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
      margin-bottom: 12px;
      box-shadow: var(--shadow-card);
    }
    .live-sum-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .live-sum-left {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .live-sum-title {
      font-size: 12px;
      font-weight: 600;
      color: var(--text-secondary);
    }
    .phase-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
    }
    .phase-pill.warn { background: var(--amber-bg); color: var(--amber); }
    .phase-pill.err { background: var(--red-bg); color: var(--red); }
    .phase-pill.cmd { background: var(--blue-bg); color: var(--blue); }
    .phase-pill.edit { background: var(--green-bg); color: var(--green); }
    .phase-pill.read { background: var(--accent-soft); color: var(--accent); }
    .phase-pill.idle { background: var(--surface-subtle); color: var(--text-secondary); }
    .live-sum-headline {
      margin-top: 6px;
      font-size: 13.5px;
      font-weight: 500;
      color: var(--text);
      line-height: 1.5;
    }
    .live-sum-anomalies {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 8px;
    }
    .anomaly-chip {
      border: 1px solid var(--red-line);
      background: var(--red-bg);
      color: var(--red);
      border-radius: 999px;
      padding: 3px 10px;
      font-size: 11.5px;
      font-weight: 500;
      cursor: pointer;
      max-width: 100%;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .anomaly-chip.warn {
      border-color: var(--amber);
      background: var(--amber-bg);
      color: var(--amber);
    }
    .anomaly-chip:hover { opacity: 0.85; }
    .live-sum-body {
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      gap: 8px;
      font-size: 12.5px;
      color: var(--text-secondary);
    }
    .live-sum-files {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }
    .live-sum-file-pill {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 11.5px;
      padding: 2px 8px;
      border-radius: 6px;
      background: var(--surface-subtle);
      color: var(--text);
      border: none;
      cursor: pointer;
    }
    .live-sum-file-pill:hover { background: var(--surface-hover); }
    /* Unified section fold controls */
    .panel-head-right {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin-left: auto;
    }
    @media (max-width: 760px) {
      .panel-header {
        row-gap: 8px;
      }
      .panel-header > .panel-title {
        order: 0;
      }
      .panel-header > .panel-head-right {
        display: contents;
      }
      .panel-header .section-fold-btn {
        order: 1;
        margin-left: auto;
      }
      .panel-header .stats-kpis,
      .panel-header .session-bar-label {
        order: 2;
        flex-basis: 100%;
        width: 100%;
      }
    }
    .section-fold-btn {
      border: 1px solid var(--border);
      background: var(--surface-subtle);
      color: var(--text-secondary);
      border-radius: 7px;
      padding: 3px 9px;
      font-size: 11.5px;
      font-weight: 500;
      cursor: pointer;
      white-space: nowrap;
    }
    .section-fold-btn:hover {
      background: var(--surface-hover);
      color: var(--text);
    }
    .feed-fold-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 8px;
      padding: 0 2px;
      font-size: 12px;
      color: var(--text-secondary);
    }
    @keyframes jumpFlash {
      0% { box-shadow: 0 0 0 2px var(--accent); }
      100% { box-shadow: var(--shadow-card); }
    }
    .jump-highlight {
      animation: jumpFlash 1.6s ease-out;
    }
    .watcher-bar {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px 14px;
      margin-bottom: 12px;
      box-shadow: var(--shadow-card);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .watcher-left {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .watcher-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--muted);
      flex-shrink: 0;
    }
    .watcher-dot.on { background: var(--green); box-shadow: 0 0 0 3px var(--green-bg); }
    .watcher-dot.wait { background: var(--amber); box-shadow: 0 0 0 3px var(--amber-bg); }
    .watcher-title {
      font-size: 12.5px;
      font-weight: 600;
      color: var(--text);
      white-space: nowrap;
    }
    .watcher-meta {
      font-size: 12px;
      color: var(--text-secondary);
    }
    .watcher-err {
      font-size: 11.5px;
      color: var(--red);
      background: var(--red-bg);
      padding: 2px 8px;
      border-radius: 999px;
      max-width: 340px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .watcher-right {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .watcher-select {
      font-size: 12px;
      padding: 4px 8px;
      border-radius: 8px;
      border: 1px solid var(--border-strong);
      background: var(--surface-subtle);
      color: var(--text);
      cursor: pointer;
    }
    .watcher-toggle-btn {
      font-size: 12px;
      font-weight: 600;
      padding: 4px 12px;
      border-radius: 8px;
      border: 1px solid var(--border-strong);
      background: var(--surface-subtle);
      color: var(--text);
      cursor: pointer;
      white-space: nowrap;
    }
    .watcher-toggle-btn.active {
      border-color: var(--green-line);
      background: var(--green-bg);
      color: var(--green);
    }
    .watcher-toggle-btn:disabled { opacity: 0.55; cursor: not-allowed; }
    body.readonly-view .perm-group,
    body.readonly-view #btnRestart,
    body.readonly-view #btnSettings,
    body.readonly-view #settingsModal,
    body.readonly-view .approval-actions,
    body.readonly-view .bg-stop-btn,
    body.readonly-view .rollback-btn,
    body.readonly-view .rename-btn,
    body.readonly-view .reveal-btn {
      display: none !important;
    }
    .settings-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--text-tertiary);
      display: none;
      flex-shrink: 0;
    }
    .settings-dot.on {
      display: inline-block;
      background: var(--green);
      box-shadow: 0 0 0 2px var(--green-bg);
    }
    .settings-dot.wait {
      display: inline-block;
      background: #d97706;
    }
    .settings-backdrop {
      position: fixed;
      inset: 0;
      z-index: 900;
      background: rgba(15, 23, 42, 0.56);
      backdrop-filter: blur(4px);
      -webkit-backdrop-filter: blur(4px);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 20px 14px;
    }
    .settings-backdrop.open {
      display: flex;
    }
    .settings-dialog {
      width: min(720px, 100%);
      max-height: min(86vh, 820px);
      display: flex;
      flex-direction: column;
      background: var(--surface);
      border: 1px solid var(--border-strong);
      border-radius: 16px;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.35);
      overflow: hidden;
    }
    .settings-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 14px 18px;
      border-bottom: 1px solid var(--border);
      background: var(--surface-subtle);
    }
    .settings-title {
      font-size: 15px;
      font-weight: 700;
      color: var(--text);
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }
    .settings-body {
      padding: 16px 18px 20px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }
    .settings-section {
      border: 1px solid var(--border);
      border-radius: 12px;
      background: var(--surface-subtle);
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .settings-section-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .settings-section-title {
      font-size: 13.5px;
      font-weight: 700;
      color: var(--text);
    }
    .settings-section-desc {
      font-size: 12px;
      color: var(--text-secondary);
      line-height: 1.45;
    }
    .settings-section .watcher-bar {
      margin: 0;
      padding: 0;
      border: none;
      background: transparent;
      box-shadow: none;
      flex-direction: column;
      align-items: stretch;
      gap: 10px;
    }
    .watcher-controls-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .watcher-session-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
      margin-top: 2px;
      padding-top: 8px;
      border-top: 1px dashed var(--border);
    }
    .watcher-session-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 11.5px;
      color: var(--text-secondary);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 9px;
    }
    .watcher-session-name {
      color: var(--text);
      font-weight: 500;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 62%;
    }
    .watcher-session-status {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      color: var(--text-tertiary);
      white-space: nowrap;
    }
    .settings-section .panel-card {
      margin: 0;
      padding: 0;
      border: none;
      background: transparent;
      box-shadow: none;
      display: block !important;
    }
    .mobile-qr-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 14px;
      margin-top: 10px;
    }
    .mobile-qr-box {
      padding: 12px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--surface);
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 8px;
      text-align: center;
    }
    .mobile-qr-box svg {
      border-radius: 8px;
      border: 1px solid var(--border);
      background: #ffffff;
    }
    .mobile-qr-label {
      font-size: 12.5px;
      font-weight: 600;
      color: var(--text);
    }
    .mobile-qr-sub {
      font-size: 11.5px;
      color: var(--text-secondary);
      line-height: 1.4;
    }
    .mobile-qr-url {
      width: 100%;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
      color: var(--text-secondary);
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 5px 8px;
      word-break: break-all;
      user-select: all;
    }
  </style>
</head>
<body>
  <header id="pageHeader">
    <div class="header-inner">
      <div class="header-top">
        <div class="brand">
          <svg class="brand-logo" viewBox="0 0 128 128" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
            <defs>
              <linearGradient id="mlBg" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stop-color="#f6f5f1"/>
                <stop offset="100%" stop-color="#e8e7e1"/>
              </linearGradient>
              <linearGradient id="mlStar" x1="0%" y1="100%" x2="100%" y2="0%">
                <stop offset="0%" stop-color="#3b3fc2"/>
                <stop offset="52%" stop-color="#623fe3"/>
                <stop offset="100%" stop-color="#9333ea"/>
              </linearGradient>
            </defs>
            <rect x="2" y="2" width="124" height="124" rx="28" fill="url(#mlBg)" stroke="#dcdad3" stroke-width="2"/>
            <path d="M29 45 L48 64 L29 83" fill="none" stroke="#1f2229" stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/>
            <path d="M83 40 Q85 62 107 64 Q85 66 83 88 Q81 66 59 64 Q81 62 83 40 Z" fill="url(#mlStar)"/>
          </svg>
          <span class="brand-title">Web AI Local MCP</span>
          <span id="versionBadge" class="ver-pill"></span>
          <span class="live-pill" title="本机实时监控"><span id="statusDot" class="dot"></span><span id="statusText">本机实时监控</span></span>
        </div>
        <button id="btnHeaderMenu" type="button" class="btn-menu-toggle" aria-expanded="false" aria-controls="headerActions headerControls" aria-label="展开或收起菜单栏" title="展开 / 收起菜单栏" onclick="toggleHeaderMenu()">
          <svg id="headerMenuIcon" class="ic" aria-hidden="true" viewBox="0 0 24 24"><line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="20" y2="18"/></svg>
          <span id="headerMenuDot" class="menu-active-dot" aria-hidden="true"></span>
        </button>
        <div id="headerActions" class="header-actions">
          <div class="menu-section-block">
            <div class="menu-section-label">权限控制</div>
            <div class="perm-group" title="实时切换 AI 操作权限，无需重启服务">
              <span class="perm-prefix"><svg class="ic ic-sm" viewBox="0 0 24 24"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>权限</span>
              <button id="permFull" class="active-full" title="全自动放行读写与全部命令（含高危命令）" onclick="setPermissionMode('full')">全权限</button>
              <button id="permConfirm" title="读写与常规命令自动放行，仅高危命令弹出确认" onclick="setPermissionMode('confirm')">高危确认</button>
              <button id="permEdit" title="允许读写代码，禁止执行终端命令" onclick="setPermissionMode('edit')">仅改代码</button>
              <button id="permReadonly" title="仅允许读取，拦截一切修改与命令" onclick="setPermissionMode('readonly')">只读锁</button>
            </div>
          </div>
          <div class="menu-section-block">
            <div class="menu-section-label">快捷操作</div>
            <div class="action-btn-row">
              <button id="btnTheme" class="btn-ghost btn-icon" title="切换浅色 / 深色主题" aria-label="切换浅色或深色主题" onclick="toggleTheme()"></button>
              <button id="btnSettings" class="btn-ghost" title="无头后台续接与手机只读监控设置" onclick="toggleSettingsModal()">
                <svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z"/></svg>
                <span>设置</span>
                <span id="settingsWatcherDot" class="settings-dot" title="无头后台续接状态"></span>
              </button>
              <button id="btnRestart" class="btn-ghost" onclick="restartServer()">
                <svg class="ic" viewBox="0 0 24 24"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>
                <span id="restartLabel">重启服务</span>
              </button>
              <button id="btnCollapse" class="btn-ghost" onclick="collapseAll()">
                <svg class="ic" viewBox="0 0 24 24"><path d="m17 11-5-5-5 5"/><path d="m17 18-5-5-5 5"/></svg>
                <span>全部收起</span>
              </button>
              <button id="btnPause" class="btn-ghost" onclick="togglePause()">
                <svg class="ic" id="pauseIcon" viewBox="0 0 24 24"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>
                <span id="pauseLabel">暂停刷新</span>
              </button>
            </div>
          </div>
        </div>
      </div>
      <div id="headerControls" class="header-controls">
        <div class="toolbar">
          <div class="menu-section-label">筛选与搜索</div>
          <div class="seg-group" role="tablist">
            <button id="btnAll" class="active" onclick="setMode('all')">全部</button>
            <button id="btnMutations" onclick="setMode('mutations')">改动 &amp; 命令</button>
            <button id="btnErrors" onclick="setMode('errors')">仅报错</button>
          </div>
          <div class="search-wrap">
            <svg class="ic" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>
            <input id="searchInput" class="search-input" type="search" placeholder="搜索文件名、工具或关键词..." oninput="onSearchInput(this.value)" />
          </div>
          <div class="menu-section-label">数据面板</div>
          <div class="panel-toggles">
            <button id="btnStats" class="btn-panel" onclick="toggleStats()">
              <svg class="ic" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M18 17V9"/><path d="M13 17V5"/><path d="M8 17v-3"/></svg>
              <span>变更统计</span>
            </button>
            <button id="btnMetrics" class="btn-panel" onclick="toggleMetrics()">
              <svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
              <span>耗时与工具</span>
            </button>
            <button id="btnArtifacts" class="btn-panel" onclick="toggleArtifacts()">
              <svg class="ic" viewBox="0 0 24 24"><path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/></svg>
              <span>输出产物</span>
            </button>
            <button id="btnSwarm" class="btn-panel" onclick="toggleSwarm()">
              <span class="swarm-active-dot"></span>
              <svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="18" r="2.5"/><circle cx="19" cy="18" r="2.5"/><path d="M10.5 7.2 6.5 15.8"/><path d="M13.5 7.2 17.5 15.8"/><path d="M7.5 18h9"/></svg>
              <span id="swarmBtnLabel">Swarm 协作板</span>
            </button>
          </div>
        </div>
        <div id="sessionBar" class="session-bar"></div>
      </div>
      <div id="bgBar" class="bg-bar"></div>
    </div>
  </header>
  <main>
    <div id="questionBar" class="approval-bar" role="region" aria-label="本地代理提问队列"></div>
    <div id="approvalBar" class="approval-bar" role="region" aria-label="高危命令确认队列"></div>
    <section id="liveSummaryCard" class="live-summary-card" aria-label="现在在做什么"></section>
    <div id="statsPanel" class="panel-card"></div>
    <div id="metricsPanel" class="panel-card"></div>
    <div id="artifactsPanel" class="panel-card"></div>
    <div id="swarmPanel" class="panel-card"></div>
    <div id="feedFoldBar" class="feed-fold-bar"></div>
    <div id="list"></div>
  </main>
  <div id="settingsModal" class="settings-backdrop" role="dialog" aria-modal="true" aria-labelledby="settingsModalTitle" onclick="if (event.target === this) closeSettingsModal()">
    <div class="settings-dialog">
      <div class="settings-header">
        <span id="settingsModalTitle" class="settings-title">
          <svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z"/></svg>
          <span>面板设置</span>
        </span>
        <button type="button" class="btn-ghost" onclick="closeSettingsModal()">关闭</button>
      </div>
      <div class="settings-body">
        <div class="settings-section">
          <div class="settings-section-head">
            <span class="settings-section-title">无头后台续接</span>
          </div>
          <div class="settings-section-desc">
            服务后端每 20 秒主动用无头 Chrome 巡检已登记的 Gemini 对话；即使电脑端 Chrome 窗口隐藏或你在手机端回复，也会在后台自动检测停滞并续发，不抢占电脑焦点。
          </div>
          <section id="watcherBar" class="watcher-bar" aria-label="无头后台续接控制"></section>
        </div>
        <div class="settings-section">
          <div class="settings-section-head">
            <span class="settings-section-title">手机只读监控入口</span>
          </div>
          <section id="mobileAccessPanel" class="panel-card" aria-label="手机只读监控入口"></section>
        </div>
      </div>
    </div>
  </div>
  <div id="toast" class="toast" role="status" aria-live="polite">
    <span class="toast-dot"></span>
    <span id="toastMsg"></span>
    <button type="button" class="toast-close" aria-label="关闭提示" onclick="hideToast()">&times;</button>
  </div>
  <script>
    const ICON_SUN = '<svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>';
    const ICON_MOON = '<svg class="ic" viewBox="0 0 24 24"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>';
    const ICON_FOLDER = '<svg class="ic ic-sm" viewBox="0 0 24 24"><path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2"/></svg>';
    const ICON_PENCIL = '<svg class="ic ic-sm" viewBox="0 0 24 24"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/></svg>';
    const ICON_UNDO = '<svg class="ic ic-sm" viewBox="0 0 24 24"><path d="M3 7v6h6"/><path d="M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13"/></svg>';
    const ICON_CHEVRON = '<svg class="ic chevron" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
    const ICON_MENU_BARS = '<line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="20" y2="18"/>';
    const ICON_MENU_CLOSE = '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>';

    let headerMenuOpen = false;
    function toggleHeaderMenu(force) {
      const next = typeof force === 'boolean' ? force : !headerMenuOpen;
      headerMenuOpen = next;
      const hdr = document.getElementById('pageHeader');
      const btn = document.getElementById('btnHeaderMenu');
      const icon = document.getElementById('headerMenuIcon');
      if (hdr) hdr.classList.toggle('menu-open', next);
      if (btn) {
        btn.classList.toggle('open', next);
        btn.setAttribute('aria-expanded', next ? 'true' : 'false');
      }
      if (icon) icon.innerHTML = next ? ICON_MENU_CLOSE : ICON_MENU_BARS;
    }

    function updateHeaderMenuIndicator() {
      const btn = document.getElementById('btnHeaderMenu');
      if (!btn) return;
      const hasActive = (
        filterMode !== 'all' ||
        !!searchQuery ||
        selectedSession !== 'all' ||
        paused ||
        permissionMode !== 'full' ||
        showStats ||
        showMetrics ||
        showArtifacts ||
        showSwarm
      );
      btn.classList.toggle('has-active', hasActive);
    }

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && headerMenuOpen) toggleHeaderMenu(false);
    });

    let filterMode = 'all';
    let searchQuery = '';
    let selectedSession = 'all';
    let paused = false;
    let permEpoch = 0;
    let reqSeq = 0;
    let lastRenderSig = '';
    let lastStatsSig = '';
    let lastMetricsSig = '';
    let lastArtSig = '';
    let lastSwarmSig = '';
    let showStats = false;
    let showMetrics = false;
    let showArtifacts = false;
    let showSwarm = false;
    let searchFromHotFile = false;
    let lastRawEvents = [];
    let lastSessions = [];
    let lastStats = null;
    let lastSwarm = null;
    let lastLiveSummary = null;
    let lastLiveSummarySig = '';
    let lastPendingApprovals = [];
    let lastApprovalSig = '';
    let lastApprovalFetchedAt = 0;
    const resolvingApprovalIds = new Set();
    let currentBootId = '';
    let currentVersion = '';
    let toastTimer = null;

    const SECTION_LIMITS = {
      list: 5,
      stats: 4,
      metricsTools: 4,
      metricsSlow: 3,
      artifacts: 4,
      swarmTasks: 4,
      swarmPosts: 4
    };
    const SECTION_STORAGE_KEY = 'mcp_section_expanded_v1';
    function loadSectionExpanded() {
      const defaults = { summary: false, list: false, stats: false, metrics: false, artifacts: false, swarm: false };
      try {
        const raw = localStorage.getItem(SECTION_STORAGE_KEY);
        if (!raw) return defaults;
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') {
          for (const k of Object.keys(defaults)) {
            if (typeof parsed[k] === 'boolean') defaults[k] = parsed[k];
          }
        }
      } catch (e) {}
      return defaults;
    }
    let sectionExpanded = loadSectionExpanded();
    function saveSectionExpanded() {
      try { localStorage.setItem(SECTION_STORAGE_KEY, JSON.stringify(sectionExpanded)); } catch (e) {}
    }
    function toggleSectionExpanded(key) {
      sectionExpanded[key] = !sectionExpanded[key];
      saveSectionExpanded();
      if (key === 'summary') { lastLiveSummarySig = ''; renderLiveSummary(lastLiveSummary); }
      else if (key === 'list') { lastRenderSig = ''; renderView(); }
      else if (key === 'stats') { lastStatsSig = ''; renderStats(lastStats); }
      else if (key === 'metrics') { lastMetricsSig = ''; renderMetrics(lastStats); }
      else if (key === 'artifacts') { lastArtSig = ''; renderArtifacts(lastStats); }
      else if (key === 'swarm') { lastSwarmSig = ''; renderSwarm(lastSwarm); }
    }

    function renderApprovals(approvals) {
      const bar = document.getElementById('approvalBar');
      if (!bar) return;
      const list = Array.isArray(approvals) ? approvals : [];
      lastPendingApprovals = list;
      lastApprovalFetchedAt = Date.now();
      if (list.length === 0) {
        bar.classList.remove('visible');
        if (lastApprovalSig !== '') {
          lastApprovalSig = '';
          bar.innerHTML = '';
        }
        return;
      }
      bar.classList.add('visible');
      const sig = JSON.stringify(list.map(a => [a.id, a.command, a.reason, resolvingApprovalIds.has(a.id)]));
      if (sig === lastApprovalSig) {
        tickApprovalCountdowns();
        return;
      }
      lastApprovalSig = sig;
      bar.innerHTML = '';
      for (const a of list) {
        const item = document.createElement('div');
        item.className = 'approval-item';
        item.dataset.approvalId = String(a.id || '');

        const head = document.createElement('div');
        head.className = 'approval-head';

        const title = document.createElement('span');
        title.className = 'approval-title';
        title.textContent = `待确认高危命令 · ${a.reason || '高危操作'}`;
        head.appendChild(title);

        const meta = document.createElement('span');
        meta.className = 'approval-meta';
        if (a.session_label) {
          const sl = document.createElement('span');
          sl.textContent = a.session_label;
          meta.appendChild(sl);
        }
        if (a.cwd) {
          const cw = document.createElement('span');
          cw.textContent = a.cwd;
          meta.appendChild(cw);
        }
        const cd = document.createElement('span');
        cd.className = 'approval-countdown';
        cd.dataset.approvalCd = String(a.id || '');
        const rem = Math.max(0, Math.round(Number(a.remaining_seconds || 0)));
        cd.textContent = `剩余 ${rem}s`;
        meta.appendChild(cd);
        head.appendChild(meta);
        item.appendChild(head);

        const cmd = document.createElement('div');
        cmd.className = 'approval-cmd';
        cmd.textContent = String(a.command || '');
        item.appendChild(cmd);

        const actions = document.createElement('div');
        actions.className = 'approval-actions';
        const busy = resolvingApprovalIds.has(a.id);

        const btnReject = document.createElement('button');
        btnReject.type = 'button';
        btnReject.className = 'btn-reject';
        btnReject.disabled = busy;
        btnReject.textContent = busy ? '处理中…' : '拒绝';
        btnReject.addEventListener('click', () => resolveApproval(a.id, 'reject'));

        const btnApprove = document.createElement('button');
        btnApprove.type = 'button';
        btnApprove.className = 'btn-approve';
        btnApprove.disabled = busy;
        btnApprove.textContent = '批准执行';
        btnApprove.addEventListener('click', () => resolveApproval(a.id, 'approve'));

        actions.appendChild(btnReject);
        actions.appendChild(btnApprove);
        item.appendChild(actions);
        bar.appendChild(item);
      }
    }

    function tickApprovalCountdowns() {
      if (!lastPendingApprovals || lastPendingApprovals.length === 0) return;
      const elapsedSec = Math.floor((Date.now() - lastApprovalFetchedAt) / 1000);
      for (const a of lastPendingApprovals) {
        const aid = String(a.id || a.approval_id || '');
        if (!aid) continue;
        const el = document.querySelector(`[data-approval-cd="${CSS.escape(aid)}"]`);
        if (el) {
          const rem = Math.max(0, Math.round(Number(a.remaining_seconds || 0)) - elapsedSec);
          el.textContent = `剩余 ${rem}s`;
        }
      }
    }

    async function resolveApproval(approvalId, decision) {
      if (!approvalId || resolvingApprovalIds.has(approvalId)) return;
      resolvingApprovalIds.add(approvalId);
      lastApprovalSig = '';
      renderApprovals(lastPendingApprovals);
      try {
        const res = await fetch('/activity/approval', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: approvalId, approval_id: approvalId, decision })
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          showToast(data.error || '审批操作失败', 'err', 4000);
        } else {
          showToast(decision === 'approve' ? '已批准该高危命令执行' : '已拒绝该高危命令', 'ok', 3500);
        }
      } catch (e) {
        showToast('审批请求失败：' + e.message, 'err', 4000);
      } finally {
        resolvingApprovalIds.delete(approvalId);
        lastApprovalSig = '';
        fetchEvents();
      }
    }

    let lastPendingQuestions = [];
    const submittingQuestionIds = new Set();
    const questionDrafts = new Map();
    const questionDeadlines = new Map();

    function _setQuestionCardBusy(card, busy) {
      if (!card) return;
      for (const el of card.querySelectorAll('button, input')) {
        el.disabled = Boolean(busy);
      }
    }

    function _buildQuestionCard(q) {
      const qid = String(q.id || '');
      const busy = submittingQuestionIds.has(qid);
      if (!questionDrafts.has(qid)) {
        questionDrafts.set(qid, { selected: new Set(), freeText: '' });
      }
      const draft = questionDrafts.get(qid);
      const opts = Array.isArray(q.options) ? q.options : [];
      const optSet = new Set(opts);
      for (const s of Array.from(draft.selected)) {
        if (!optSet.has(s)) draft.selected.delete(s);
      }
      if (!q.multi_select && draft.selected.size > 1) {
        const first = Array.from(draft.selected)[0];
        draft.selected.clear();
        if (first) draft.selected.add(first);
      }

      const item = document.createElement('div');
      item.className = 'approval-item';
      item.setAttribute('data-question-id', qid);
      item.style.borderColor = 'rgba(59,130,246,0.45)';

      const main = document.createElement('div');
      main.className = 'approval-main';
      main.style.flex = '1';

      const titleRow = document.createElement('div');
      titleRow.className = 'approval-title';
      const badge = document.createElement('span');
      badge.className = 'approval-badge';
      badge.style.background = 'rgba(59,130,246,0.16)';
      badge.style.color = 'var(--accent, #2563eb)';
      badge.textContent = q.multi_select ? '本地代理提问 · 可多选' : '本地代理提问';
      const cd = document.createElement('span');
      cd.className = 'approval-cd';
      cd.setAttribute('data-question-cd', qid);
      const dl = questionDeadlines.get(qid) || (Date.now() + Number(q.remaining_seconds || 0) * 1000);
      cd.textContent = `剩余 ${Math.max(0, Math.round((dl - Date.now()) / 1000))}s`;
      titleRow.appendChild(badge);
      titleRow.appendChild(cd);
      main.appendChild(titleRow);

      const qText = document.createElement('div');
      qText.style.cssText = 'font-size:14px;font-weight:600;margin:6px 0 4px;line-height:1.45;';
      qText.textContent = String(q.question || '');
      main.appendChild(qText);

      if (q.context) {
        const ctxEl = document.createElement('div');
        ctxEl.style.cssText = 'font-size:12px;opacity:0.82;margin-bottom:8px;white-space:pre-wrap;line-height:1.45;';
        ctxEl.textContent = String(q.context);
        main.appendChild(ctxEl);
      }

      if (opts.length > 0) {
        const optWrap = document.createElement('div');
        optWrap.style.cssText = 'display:flex;flex-wrap:wrap;gap:6px;margin:8px 0;';
        const buttons = [];
        const syncBtnStyles = () => {
          for (const pair of buttons) {
            const active = draft.selected.has(pair.opt);
            pair.btn.style.background = active ? 'rgba(59,130,246,0.22)' : 'transparent';
            pair.btn.style.borderColor = active ? 'rgba(59,130,246,0.85)' : 'rgba(148,163,184,0.45)';
            pair.btn.style.fontWeight = active ? '600' : '400';
          }
        };
        for (const opt of opts) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.disabled = busy;
          btn.style.cssText = 'padding:5px 11px;border-radius:8px;border:1px solid rgba(148,163,184,0.45);background:transparent;color:inherit;font-size:12.5px;cursor:pointer;';
          btn.textContent = opt;
          btn.addEventListener('click', () => {
            if (q.multi_select) {
              if (draft.selected.has(opt)) draft.selected.delete(opt);
              else draft.selected.add(opt);
            } else {
              draft.selected.clear();
              draft.selected.add(opt);
            }
            syncBtnStyles();
          });
          buttons.push({ opt, btn });
          optWrap.appendChild(btn);
        }
        syncBtnStyles();
        main.appendChild(optWrap);
      }

      if (q.allow_free_text !== false) {
        const input = document.createElement('input');
        input.type = 'text';
        input.disabled = busy;
        input.value = draft.freeText || '';
        input.placeholder = opts.length > 0 ? '可选：输入补充说明或自定义回答...' : '请输入你的回答...';
        input.style.cssText = 'width:100%;max-width:540px;padding:6px 10px;border-radius:8px;border:1px solid rgba(148,163,184,0.45);background:transparent;color:inherit;font-size:12.5px;margin-top:4px;';
        input.addEventListener('input', () => {
          draft.freeText = input.value;
        });
        input.addEventListener('keydown', (ev) => {
          if (ev.key === 'Enter' && !ev.isComposing) {
            ev.preventDefault();
            submitQuestionAnswer(qid, false);
          }
        });
        main.appendChild(input);
      }

      item.appendChild(main);

      const actions = document.createElement('div');
      actions.className = 'approval-actions';

      const btnCancel = document.createElement('button');
      btnCancel.type = 'button';
      btnCancel.className = 'btn-reject';
      btnCancel.disabled = busy;
      btnCancel.textContent = '取消';
      btnCancel.addEventListener('click', () => submitQuestionAnswer(qid, true));

      const btnSubmit = document.createElement('button');
      btnSubmit.type = 'button';
      btnSubmit.className = 'btn-approve';
      btnSubmit.disabled = busy;
      btnSubmit.textContent = '提交回复';
      btnSubmit.addEventListener('click', () => submitQuestionAnswer(qid, false));

      actions.appendChild(btnCancel);
      actions.appendChild(btnSubmit);
      item.appendChild(actions);
      return item;
    }

    function renderQuestions(questions) {
      const bar = document.getElementById('questionBar');
      if (!bar) return;
      const list = Array.isArray(questions) ? questions : [];
      lastPendingQuestions = list;
      const activeIds = new Set(list.map(q => String(q.id || '')));

      for (const q of list) {
        const qid = String(q.id || '');
        if (!qid) continue;
        const expMs = Number(q.expires_at) > 0
          ? Number(q.expires_at) * 1000
          : Date.now() + Number(q.remaining_seconds || 0) * 1000;
        questionDeadlines.set(qid, expMs);
      }
      for (const k of Array.from(questionDrafts.keys())) {
        if (!activeIds.has(k)) {
          questionDrafts.delete(k);
          questionDeadlines.delete(k);
        }
      }

      if (list.length === 0) {
        bar.classList.remove('visible');
        bar.textContent = '';
        return;
      }

      bar.classList.add('visible');
      // 增量移除已结束卡片，保留正在输入中的其他提问卡片（避免打断中文 IME）
      for (const node of Array.from(bar.querySelectorAll('[data-question-id]'))) {
        const nid = node.getAttribute('data-question-id') || '';
        if (!activeIds.has(nid)) node.remove();
      }

      for (const q of list) {
        const qid = String(q.id || '');
        if (!qid) continue;
        const existing = bar.querySelector(`[data-question-id="${CSS.escape(qid)}"]`);
        if (existing) {
          _setQuestionCardBusy(existing, submittingQuestionIds.has(qid));
        } else {
          bar.appendChild(_buildQuestionCard(q));
        }
      }
      tickQuestionCountdowns();
    }

    function tickQuestionCountdowns() {
      if (!lastPendingQuestions || lastPendingQuestions.length === 0) return;
      const now = Date.now();
      for (const q of lastPendingQuestions) {
        const qid = String(q.id || '');
        if (!qid) continue;
        const el = document.querySelector(`[data-question-cd="${CSS.escape(qid)}"]`);
        if (el) {
          const dl = questionDeadlines.get(qid) || now;
          const rem = Math.max(0, Math.round((dl - now) / 1000));
          el.textContent = `剩余 ${rem}s`;
        }
      }
    }

    async function submitQuestionAnswer(questionId, cancelled) {
      if (!questionId || submittingQuestionIds.has(questionId)) return;
      const draft = questionDrafts.get(questionId) || { selected: new Set(), freeText: '' };
      const selected = Array.from(draft.selected);
      const freeText = String(draft.freeText || '').trim();
      if (!cancelled && selected.length === 0 && !freeText) {
        showToast('请先选择一个选项或输入回复内容', 'err', 3000);
        return;
      }
      submittingQuestionIds.add(questionId);
      const card = document.querySelector(`[data-question-id="${CSS.escape(questionId)}"]`);
      _setQuestionCardBusy(card, true);
      try {
        const res = await fetch('/activity/question-answer', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            id: questionId,
            question_id: questionId,
            selected,
            free_text: freeText,
            cancelled: Boolean(cancelled)
          })
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          showToast(data.message || data.error || '提交回复失败', 'err', 4000);
        } else {
          questionDrafts.delete(questionId);
          questionDeadlines.delete(questionId);
          showToast(cancelled ? '已取消本次提问' : '回复已发送给本地代理', 'ok', 3500);
        }
      } catch (e) {
        showToast('提交回复失败：' + e.message, 'err', 4000);
      } finally {
        submittingQuestionIds.delete(questionId);
        const curCard = document.querySelector(`[data-question-id="${CSS.escape(questionId)}"]`);
        _setQuestionCardBusy(curCard, false);
        fetchEvents();
      }
    }

    function jumpToAnomaly(anomaly) {
      if (!anomaly) return;
      if (anomaly.kind === 'approval') {
        const bar = document.getElementById('approvalBar');
        if (bar) {
          bar.scrollIntoView({ behavior: 'smooth', block: 'center' });
          bar.classList.remove('jump-highlight');
          void bar.offsetWidth;
          bar.classList.add('jump-highlight');
        }
        return;
      }
      if (anomaly.kind === 'stalled_job') {
        const bg = document.getElementById('bgBar');
        if (bg) {
          bg.scrollIntoView({ behavior: 'smooth', block: 'center' });
          bg.classList.remove('jump-highlight');
          void bg.offsetWidth;
          bg.classList.add('jump-highlight');
        }
        return;
      }
      const evId = Number(anomaly.event_id || 0);
      if (evId > 0) {
        const focusCard = () => {
          const safeId = CSS.escape(String(evId));
          const head = document.querySelector(`.card-head[data-ev-id="${safeId}"]`);
          const card = head ? head.closest('.card') : null;
          if (card) {
            card.scrollIntoView({ behavior: 'smooth', block: 'center' });
            card.classList.remove('jump-highlight');
            void card.offsetWidth;
            card.classList.add('jump-highlight');
          }
        };
        if (!sectionExpanded.list) {
          sectionExpanded.list = true;
          saveSectionExpanded();
        }
        expandedIds.add(evId);
        let needRefetch = false;
        if (searchQuery) {
          searchQuery = '';
          const si = document.getElementById('searchInput');
          if (si) si.value = '';
        }
        const existsInCurrent = Array.isArray(lastRawEvents) && lastRawEvents.some(e => Number(e.id) === evId);
        if (!existsInCurrent) {
          if (filterMode !== 'all') {
            filterMode = 'all';
            const fAll = document.getElementById('filterAll');
            const fMut = document.getElementById('filterMut');
            const fErr = document.getElementById('filterErr');
            if (fAll) fAll.className = 'active';
            if (fMut) fMut.className = '';
            if (fErr) fErr.className = '';
          }
          needRefetch = true;
        }
        lastRenderSig = '';
        if (needRefetch) {
          fetchEvents().then(() => setTimeout(focusCard, 40));
        } else {
          renderView();
          setTimeout(focusCard, 40);
        }
      }
    }

    function renderLiveSummary(summary) {
      const card = document.getElementById('liveSummaryCard');
      if (!card) return;
      if (!summary) {
        card.style.display = 'none';
        return;
      }
      card.style.display = '';
      const isExp = Boolean(sectionExpanded.summary);
      const sig = JSON.stringify({
        exp: isExp,
        p: summary.phase,
        pt: summary.phase_tone,
        sc: summary.scope_label,
        h: summary.headline,
        d: summary.detail_sentence,
        an: summary.anomalies || [],
        bd: summary.breakdown || {}
      });
      if (sig === lastLiveSummarySig) return;
      lastLiveSummarySig = sig;

      card.innerHTML = '';
      const top = document.createElement('div');
      top.className = 'live-sum-top';

      const left = document.createElement('div');
      left.className = 'live-sum-left';
      const ttl = document.createElement('span');
      ttl.className = 'live-sum-title';
      ttl.textContent = '现在在做什么';
      left.appendChild(ttl);

      const pill = document.createElement('span');
      pill.className = 'phase-pill ' + (summary.phase_tone || 'idle');
      pill.textContent = summary.phase || '空闲';
      left.appendChild(pill);

      if (summary.scope_label) {
        const sc = document.createElement('span');
        sc.className = 'session-bar-label';
        sc.textContent = summary.scope_label;
        left.appendChild(sc);
      }
      top.appendChild(left);

      const foldBtn = document.createElement('button');
      foldBtn.type = 'button';
      foldBtn.className = 'section-fold-btn';
      foldBtn.textContent = isExp ? '收起详情' : '展开详情';
      foldBtn.addEventListener('click', () => toggleSectionExpanded('summary'));
      top.appendChild(foldBtn);
      card.appendChild(top);

      const hl = document.createElement('div');
      hl.className = 'live-sum-headline';
      hl.textContent = summary.headline || '当前暂无活跃操作。';
      card.appendChild(hl);

      const anomalies = Array.isArray(summary.anomalies) ? summary.anomalies : [];
      if (anomalies.length > 0) {
        const anRow = document.createElement('div');
        anRow.className = 'live-sum-anomalies';
        for (const a of anomalies) {
          const chip = document.createElement('button');
          chip.type = 'button';
          chip.className = 'anomaly-chip' + (a.kind === 'approval' || a.kind === 'stalled_job' ? ' warn' : '');
          chip.textContent = a.label || '异常记录';
          chip.title = '点击跳转到对应记录';
          chip.addEventListener('click', () => jumpToAnomaly(a));
          anRow.appendChild(chip);
        }
        card.appendChild(anRow);
      }

      if (isExp) {
        const body = document.createElement('div');
        body.className = 'live-sum-body';
        const bd = summary.breakdown || {};
        const det = document.createElement('div');
        det.textContent = summary.detail_sentence || '';
        body.appendChild(det);

        const files = Array.isArray(bd.touched_files) ? bd.touched_files : [];
        if (files.length > 0) {
          const fRow = document.createElement('div');
          fRow.className = 'live-sum-files';
          const flbl = document.createElement('span');
          flbl.textContent = '近期涉及文件：';
          fRow.appendChild(flbl);
          for (const fname of files) {
            const fp = document.createElement('button');
            fp.type = 'button';
            fp.className = 'live-sum-file-pill';
            fp.textContent = fname;
            fp.title = '点击筛选 ' + fname;
            fp.addEventListener('click', () => filterByHotFile(fname));
            fRow.appendChild(fp);
          }
          body.appendChild(fRow);
        }
        card.appendChild(body);
      }
    }

    function showToast(msg, kind = 'info', durationMs = 5000) {
      const el = document.getElementById('toast');
      const txt = document.getElementById('toastMsg');
      if (!el || !txt) return;
      txt.textContent = String(msg || '');
      el.className = 'toast visible ' + (kind === 'ok' || kind === 'err' ? kind : 'info');
      if (toastTimer) {
        clearTimeout(toastTimer);
        toastTimer = null;
      }
      if (durationMs > 0) {
        toastTimer = setTimeout(() => { el.classList.remove('visible'); }, durationMs);
      }
    }

    function hideToast() {
      const el = document.getElementById('toast');
      if (el) el.classList.remove('visible');
      if (toastTimer) {
        clearTimeout(toastTimer);
        toastTimer = null;
      }
    }

    function checkPendingRestartToast() {
      try {
        const raw = sessionStorage.getItem('mcp_restart_toast');
        if (!raw) return;
        sessionStorage.removeItem('mcp_restart_toast');
        const info = JSON.parse(raw);
        if (info && info.ok && Date.now() - Number(info.ts || 0) < 25000) {
          const ver = info.version ? ` · v${info.version}` : '';
          showToast(`服务已热重启成功${ver}`, 'ok', 8000);
        }
      } catch (_) {}
    }
    const expandedIds = new Set();
    const stoppingIds = new Set();
    const revealingPaths = new Set();
    const rollingBackIds = new Set();

    function applyTheme(theme) {
      const t = theme === 'dark' ? 'dark' : 'light';
      document.documentElement.setAttribute('data-theme', t);
      const btn = document.getElementById('btnTheme');
      if (btn) btn.innerHTML = t === 'dark' ? ICON_SUN : ICON_MOON;
      try { localStorage.setItem('mcp_activity_theme', t); } catch (_) {}
    }

    function toggleTheme() {
      const cur = document.documentElement.getAttribute('data-theme') || 'light';
      applyTheme(cur === 'dark' ? 'light' : 'dark');
    }

    (function initTheme() {
      let saved = 'light';
      try { saved = localStorage.getItem('mcp_activity_theme') || 'light'; } catch (_) {}
      applyTheme(saved);
    })();

    function stripEmoji(label) {
      return String(label || '').replace(/^[\\u2600-\\u27BF\\uFE0F\\u200D\\uD83C-\\uDBFF\\uDC00-\\uDFFF\\s]+/g, '').trim() || String(label || '');
    }

    function formatDuration(ms) {
      const n = Number(ms);
      if (!Number.isFinite(n) || n < 0) return '';
      if (n < 1000) return `${Math.round(n)}ms`;
      if (n < 60000) return `${(n / 1000).toFixed(n < 10000 ? 1 : 0)}s`;
      const mins = Math.floor(n / 60000);
      const secs = Math.round((n % 60000) / 1000);
      return `${mins}m${secs}s`;
    }

    async function revealInFolder(fullPath, btnEl) {
      if (!fullPath || revealingPaths.has(fullPath)) return;
      revealingPaths.add(fullPath);
      if (btnEl) btnEl.disabled = true;
      try {
        const res = await fetch('/activity/reveal', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: fullPath })
        });
        let data = {};
        try { data = await res.json(); } catch (_) {}
        if (!res.ok || !data.ok) {
          window.alert('定位文件失败：' + (data.message || data.error || ('HTTP ' + res.status)));
        }
      } catch (e) {
        window.alert('定位文件请求失败：' + e);
      } finally {
        revealingPaths.delete(fullPath);
        if (btnEl) btnEl.disabled = false;
      }
    }

    async function rollbackEvent(eventId, targetName, force = false) {
      if (rollingBackIds.has(eventId)) return;
      if (!force && !window.confirm(`确认撤销对 ${targetName || '该文件'} 的这次改动吗？`)) return;
      rollingBackIds.add(eventId);
      lastRenderSig = '';
      renderView();
      try {
        const res = await fetch('/activity/rollback', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ event_id: eventId, force: !!force })
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 409 && data.conflict) {
          rollingBackIds.delete(eventId);
          lastRenderSig = '';
          renderView();
          if (window.confirm((data.message || '文件之后又被修改过。') + '\\n确认仍要强制撤销吗？')) {
            return rollbackEvent(eventId, targetName, true);
          }
          return;
        }
        if (!res.ok || !data.ok) {
          window.alert('撤销失败：' + (data.message || data.error || ('HTTP ' + res.status)));
        }
        lastRenderSig = '';
        await fetchEvents();
      } catch (e) {
        window.alert('撤销请求失败：' + e);
      } finally {
        rollingBackIds.delete(eventId);
        lastRenderSig = '';
        renderView();
      }
    }

    function buildFileChip(f, showDiffStats) {
      const key = String(f.target || f.name || '').trim();
      if (!key) return null;
      const added = Number(f.added || 0);
      const removed = Number(f.removed || 0);
      const wrap = document.createElement('span');
      wrap.className = 'chip-wrap';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'hot-file-chip' + (searchQuery === key.toLowerCase() ? ' active' : '');
      btn.title = showDiffStats
        ? `${f.full_target || key} (+${added} / -${removed})`
        : `${f.full_target || key}`;
      const nameSpan = document.createElement('span');
      nameSpan.className = 'chip-name';
      nameSpan.textContent = f.name || key;
      btn.appendChild(nameSpan);
      if (showDiffStats) {
        if (added > 0 || removed === 0) {
          const addSpan = document.createElement('span');
          addSpan.className = 'diff-stat-add';
          addSpan.textContent = `+${added}`;
          btn.appendChild(addSpan);
        }
        if (removed > 0) {
          const delSpan = document.createElement('span');
          delSpan.className = 'diff-stat-del';
          delSpan.textContent = `-${removed}`;
          btn.appendChild(delSpan);
        }
      }
      btn.addEventListener('click', () => filterByHotFile(key));
      wrap.appendChild(btn);

      if (f.full_target) {
        const rev = document.createElement('button');
        rev.type = 'button';
        rev.className = 'reveal-btn';
        rev.title = '在本地文件夹中定位查看';
        rev.innerHTML = ICON_FOLDER;
        rev.addEventListener('click', () => revealInFolder(f.full_target, rev));
        wrap.appendChild(rev);
      }
      return wrap;
    }

    function toggleStats() {
      showStats = !showStats;
      document.getElementById('btnStats').classList.toggle('active', showStats);
      lastStatsSig = '';
      renderStats(lastStats);
      updateHeaderMenuIndicator();
    }

    function toggleMetrics() {
      showMetrics = !showMetrics;
      document.getElementById('btnMetrics').classList.toggle('active', showMetrics);
      lastMetricsSig = '';
      renderMetrics(lastStats);
      updateHeaderMenuIndicator();
    }

    function toggleArtifacts() {
      showArtifacts = !showArtifacts;
      document.getElementById('btnArtifacts').classList.toggle('active', showArtifacts);
      lastArtSig = '';
      renderArtifacts(lastStats);
      updateHeaderMenuIndicator();
    }

    function toggleSwarm() {
      showSwarm = !showSwarm;
      document.getElementById('btnSwarm').classList.toggle('active', showSwarm);
      lastSwarmSig = '';
      renderSwarm(lastSwarm);
      updateHeaderMenuIndicator();
    }

    const SWARM_STATUS_LABELS = {
      pending: '待开始',
      in_progress: '进行中',
      review: '待审查',
      done: '已完成',
      blocked: '阻塞'
    };

    function renderSwarm(swarm) {
      const btn = document.getElementById('btnSwarm');
      const btnLabel = document.getElementById('swarmBtnLabel');
      const isActive = Boolean(swarm && swarm.active);
      const tasks = (swarm && swarm.tasks) || [];
      const posts = (swarm && swarm.posts) || [];
      const doneCnt = tasks.filter(t => t.status === 'done').length;
      if (btn) btn.classList.toggle('has-swarm', isActive);
      if (btnLabel) {
        btnLabel.textContent = isActive && tasks.length > 0
          ? `Swarm ${doneCnt}/${tasks.length}`
          : 'Swarm 协作板';
      }

      const panel = document.getElementById('swarmPanel');
      if (!panel) return;
      if (!showSwarm) {
        panel.classList.remove('visible');
        return;
      }
      panel.classList.add('visible');

      const isSwarmExp = Boolean(sectionExpanded.swarm);
      const sig = JSON.stringify({
        exp: isSwarmExp,
        a: isActive,
        g: swarm ? swarm.goal : '',
        u: swarm ? swarm.updated_at : '',
        t: tasks.map(x => [x.id, x.status, x.owner, x.note, (x.files || []).length]),
        p: posts.map(x => [x.id, x.author, x.message])
      });
      if (sig === lastSwarmSig) return;
      lastSwarmSig = sig;

      panel.innerHTML = '';
      const header = document.createElement('div');
      header.className = 'panel-header';
      const title = document.createElement('span');
      title.className = 'panel-title';
      title.textContent = isActive ? `Swarm 协作板 · ${swarm.goal || '进行中'}` : 'Swarm 协作板';
      header.appendChild(title);

      if (isActive) {
        const rightWrap = document.createElement('div');
        rightWrap.className = 'panel-head-right';
        const kpis = document.createElement('div');
        kpis.className = 'stats-kpis';
        const activeCnt = tasks.filter(t => t.status === 'in_progress' || t.status === 'review').length;
        const items = [
          { cls: 'accent', val: `${doneCnt}/${tasks.length}`, label: '已完成' },
          { cls: '', val: String(activeCnt), label: '进行中' },
          { cls: '', val: String(posts.length), label: '协作消息' }
        ];
        for (const it of items) {
          const sp = document.createElement('span');
          sp.className = 'stats-kpi' + (it.cls ? ' ' + it.cls : '');
          const st = document.createElement('strong');
          st.textContent = it.val;
          sp.appendChild(st);
          sp.appendChild(document.createTextNode(it.label));
          kpis.appendChild(sp);
        }
        rightWrap.appendChild(kpis);
        if (tasks.length > SECTION_LIMITS.swarmTasks || posts.length > SECTION_LIMITS.swarmPosts) {
          const foldBtn = document.createElement('button');
          foldBtn.type = 'button';
          foldBtn.className = 'section-fold-btn';
          foldBtn.textContent = isSwarmExp ? '收起' : `展开全部 (${tasks.length} 任务 / ${posts.length} 消息)`;
          foldBtn.addEventListener('click', () => toggleSectionExpanded('swarm'));
          rightWrap.appendChild(foldBtn);
        }
        header.appendChild(rightWrap);
      }
      panel.appendChild(header);

      if (!isActive) {
        const empty = document.createElement('span');
        empty.className = 'session-bar-label';
        empty.textContent = '当前暂无进行中的 Swarm 任务。在复杂多模块改动时，AI 可通过 swarm_board 工具创建协作任务板与共享消息流。';
        panel.appendChild(empty);
        return;
      }

      const grid = document.createElement('div');
      grid.className = 'swarm-grid';

      const colTasks = document.createElement('div');
      const tTitle = document.createElement('div');
      tTitle.className = 'metrics-col-title';
      tTitle.textContent = '分工任务';
      colTasks.appendChild(tTitle);

      const tList = document.createElement('div');
      tList.className = 'swarm-task-list';
      if (tasks.length === 0) {
        const em = document.createElement('span');
        em.className = 'session-bar-label';
        em.textContent = '暂无子任务。';
        tList.appendChild(em);
      } else {
        const visibleTasks = isSwarmExp ? tasks : tasks.slice(-SECTION_LIMITS.swarmTasks);
        for (const t of visibleTasks) {
          const card = document.createElement('div');
          card.className = 'swarm-task';

          const top = document.createElement('div');
          top.className = 'swarm-task-top';
          const tid = document.createElement('span');
          tid.className = 'swarm-tid';
          tid.textContent = t.id || '';
          top.appendChild(tid);

          const st = document.createElement('span');
          const stKey = SWARM_STATUS_LABELS[t.status] ? t.status : 'pending';
          st.className = 'swarm-status ' + stKey;
          st.textContent = SWARM_STATUS_LABELS[stKey] || stKey;
          top.appendChild(st);

          const ow = document.createElement('span');
          ow.className = 'swarm-owner';
          ow.textContent = '@' + (t.owner || 'worker');
          top.appendChild(ow);
          card.appendChild(top);

          const tt = document.createElement('div');
          tt.className = 'swarm-task-title';
          tt.textContent = t.title || '';
          card.appendChild(tt);

          if (t.note) {
            const nt = document.createElement('div');
            nt.className = 'swarm-task-meta';
            nt.textContent = t.note;
            card.appendChild(nt);
          }

          if (Array.isArray(t.files) && t.files.length > 0) {
            const fl = document.createElement('div');
            fl.className = 'swarm-files';
            for (const f of t.files) {
              const fp = document.createElement('span');
              fp.className = 'swarm-file-pill';
              fp.title = f;
              fp.textContent = f;
              fl.appendChild(fp);
            }
            card.appendChild(fl);
          }
          tList.appendChild(card);
        }
      }
      colTasks.appendChild(tList);

      const colPosts = document.createElement('div');
      const pTitle = document.createElement('div');
      pTitle.className = 'metrics-col-title';
      pTitle.textContent = '共享消息板';
      colPosts.appendChild(pTitle);

      const feed = document.createElement('div');
      feed.className = 'swarm-feed';
      if (posts.length === 0) {
        const em = document.createElement('span');
        em.className = 'session-bar-label';
        em.textContent = '暂无协作消息。';
        feed.appendChild(em);
      } else {
        const reversedPosts = posts.slice().reverse();
        const visiblePosts = isSwarmExp ? reversedPosts : reversedPosts.slice(0, SECTION_LIMITS.swarmPosts);
        for (const p of visiblePosts) {
          const item = document.createElement('div');
          item.className = 'swarm-post';

          const hd = document.createElement('div');
          hd.className = 'swarm-post-head';
          const tm = document.createElement('span');
          tm.className = 'time';
          tm.textContent = p.time || '';
          hd.appendChild(tm);

          const au = document.createElement('span');
          au.className = 'swarm-owner';
          au.textContent = '@' + (p.author || 'coordinator');
          hd.appendChild(au);

          if (Array.isArray(p.mentions) && p.mentions.length > 0) {
            for (const m of p.mentions) {
              const mp = document.createElement('span');
              mp.className = 'swarm-file-pill';
              mp.textContent = '→ @' + m;
              hd.appendChild(mp);
            }
          }
          item.appendChild(hd);

          const bd = document.createElement('div');
          bd.className = 'swarm-post-body';
          bd.textContent = p.message || '';
          item.appendChild(bd);

          feed.appendChild(item);
        }
      }
      colPosts.appendChild(feed);

      grid.appendChild(colTasks);
      grid.appendChild(colPosts);
      panel.appendChild(grid);
    }

    function filterByHotFile(targetPath) {
      const cleaned = String(targetPath || '').trim();
      if (!cleaned) return;
      const input = document.getElementById('searchInput');
      const isSame = searchQuery === cleaned.toLowerCase();
      const next = isSame ? '' : cleaned;
      if (input) input.value = next;
      searchQuery = next.toLowerCase();
      searchFromHotFile = !isSame;
      lastStatsSig = '';
      lastMetricsSig = '';
      lastArtSig = '';
      lastRenderSig = '';
      if (!isSame && filterMode === 'errors') {
        setMode('all');
        return;
      }
      renderStats(lastStats);
      renderMetrics(lastStats);
      renderArtifacts(lastStats);
      renderView();
    }

    function renderStats(stats) {
      const panel = document.getElementById('statsPanel');
      if (!panel) return;
      if (!showStats || !stats) {
        panel.classList.remove('visible');
        return;
      }
      panel.classList.add('visible');

      const hot = stats.hot_files || [];
      const totalAdded = Number(stats.total_added || 0);
      const totalRemoved = Number(stats.total_removed || 0);
      const uniqueFiles = Number(stats.unique_files || 0);
      const totalErrors = Number(stats.total_errors || 0);
      const isStatsExp = Boolean(sectionExpanded.stats);
      const statsSig = JSON.stringify({
        exp: isStatsExp,
        q: searchQuery,
        ta: totalAdded,
        trm: totalRemoved,
        uf: uniqueFiles,
        err: totalErrors,
        hf: hot.map(f => [f.full_target, f.added, f.removed, f.edits, f.writes, f.last_id])
      });
      if (statsSig === lastStatsSig) return;
      lastStatsSig = statsSig;

      panel.innerHTML = '';
      const header = document.createElement('div');
      header.className = 'panel-header';
      const title = document.createElement('span');
      title.className = 'panel-title';
      title.textContent = '变更统计 · 近 300 条';
      header.appendChild(title);

      const rightWrap = document.createElement('div');
      rightWrap.className = 'panel-head-right';
      const kpis = document.createElement('div');
      kpis.className = 'stats-kpis';
      const kpiItems = [
        { cls: 'add', val: `+${totalAdded}`, label: '新增行' },
        { cls: 'del', val: `-${totalRemoved}`, label: '删除行' },
        { cls: '', val: String(uniqueFiles), label: '涉及文件' },
        { cls: totalErrors > 0 ? 'err' : '', val: String(totalErrors), label: '报错' }
      ];
      for (const item of kpiItems) {
        const span = document.createElement('span');
        span.className = 'stats-kpi' + (item.cls ? ' ' + item.cls : '');
        const strong = document.createElement('strong');
        strong.textContent = item.val;
        span.appendChild(strong);
        span.appendChild(document.createTextNode(item.label));
        kpis.appendChild(span);
      }
      rightWrap.appendChild(kpis);
      if (hot.length > SECTION_LIMITS.stats) {
        const foldBtn = document.createElement('button');
        foldBtn.type = 'button';
        foldBtn.className = 'section-fold-btn';
        foldBtn.textContent = isStatsExp ? '收起' : `展开全部 (${hot.length})`;
        foldBtn.addEventListener('click', () => toggleSectionExpanded('stats'));
        rightWrap.appendChild(foldBtn);
      }
      header.appendChild(rightWrap);
      panel.appendChild(header);

      const grid = document.createElement('div');
      grid.className = 'chip-grid';
      if (hot.length === 0) {
        const empty = document.createElement('span');
        empty.className = 'session-bar-label';
        empty.textContent = '当前筛选范围内暂无文件代码行变更。';
        grid.appendChild(empty);
      } else {
        const visibleHot = isStatsExp ? hot : hot.slice(0, SECTION_LIMITS.stats);
        for (const f of visibleHot) {
          const chip = buildFileChip(f, true);
          if (chip) grid.appendChild(chip);
        }
      }
      panel.appendChild(grid);
    }

    function renderMetrics(stats) {
      const panel = document.getElementById('metricsPanel');
      if (!panel) return;
      if (!showMetrics || !stats) {
        panel.classList.remove('visible');
        return;
      }
      panel.classList.add('visible');

      const tm = stats.tool_metrics || { total_duration_ms: 0, timed_events: 0, by_tool: [], slowest: [] };
      const byTool = tm.by_tool || [];
      const slowest = tm.slowest || [];
      const isMetricsExp = Boolean(sectionExpanded.metrics);
      const sig = JSON.stringify({
        exp: isMetricsExp,
        q: searchQuery,
        td: tm.total_duration_ms,
        te: tm.timed_events,
        bt: byTool.map(t => [t.action, t.count, t.total_ms, t.errors]),
        sl: slowest.map(s => [s.id, s.duration_ms])
      });
      if (sig === lastMetricsSig) return;
      lastMetricsSig = sig;

      panel.innerHTML = '';
      const header = document.createElement('div');
      header.className = 'panel-header';
      const title = document.createElement('span');
      title.className = 'panel-title';
      title.textContent = '耗时与高频工具';
      header.appendChild(title);

      const rightWrap = document.createElement('div');
      rightWrap.className = 'panel-head-right';
      const kpis = document.createElement('div');
      kpis.className = 'stats-kpis';
      const maxDur = slowest.length > 0 ? formatDuration(slowest[0].duration_ms) : '—';
      const kpiItems = [
        { cls: 'accent', val: formatDuration(tm.total_duration_ms || 0) || '0ms', label: '累计耗时' },
        { cls: '', val: String(stats.total_events || 0), label: '总调用' },
        { cls: '', val: maxDur, label: '最慢单次' }
      ];
      for (const item of kpiItems) {
        const span = document.createElement('span');
        span.className = 'stats-kpi' + (item.cls ? ' ' + item.cls : '');
        const strong = document.createElement('strong');
        strong.textContent = item.val;
        span.appendChild(strong);
        span.appendChild(document.createTextNode(item.label));
        kpis.appendChild(span);
      }
      rightWrap.appendChild(kpis);
      if (byTool.length > SECTION_LIMITS.metricsTools || slowest.length > SECTION_LIMITS.metricsSlow) {
        const foldBtn = document.createElement('button');
        foldBtn.type = 'button';
        foldBtn.className = 'section-fold-btn';
        foldBtn.textContent = isMetricsExp ? '收起' : '展开完整榜单';
        foldBtn.addEventListener('click', () => toggleSectionExpanded('metrics'));
        rightWrap.appendChild(foldBtn);
      }
      header.appendChild(rightWrap);
      panel.appendChild(header);

      const grid = document.createElement('div');
      grid.className = 'metrics-grid';

      const colLeft = document.createElement('div');
      const leftTitle = document.createElement('div');
      leftTitle.className = 'metrics-col-title';
      leftTitle.textContent = '高频工具排行';
      colLeft.appendChild(leftTitle);

      if (byTool.length === 0) {
        const empty = document.createElement('span');
        empty.className = 'session-bar-label';
        empty.textContent = '暂无调用记录。';
        colLeft.appendChild(empty);
      } else {
        const maxCnt = Math.max(1, ...byTool.map(t => Number(t.count || 0)));
        const toolSlice = isMetricsExp ? byTool.slice(0, 12) : byTool.slice(0, SECTION_LIMITS.metricsTools);
        for (const t of toolSlice) {
          const row = document.createElement('div');
          row.className = 'metric-row';
          row.title = `点击筛选 ${t.label}`;
          row.addEventListener('click', () => filterByHotFile(t.label));

          const name = document.createElement('span');
          name.className = 'metric-name';
          name.textContent = t.label;
          row.appendChild(name);

          const track = document.createElement('div');
          track.className = 'metric-bar-track';
          const fill = document.createElement('div');
          fill.className = 'metric-bar-fill';
          fill.style.width = `${Math.max(6, Math.round((t.count / maxCnt) * 100))}%`;
          track.appendChild(fill);
          row.appendChild(track);

          const nums = document.createElement('span');
          nums.className = 'metric-nums';
          const durPart = t.timed_count > 0 ? ` · ${formatDuration(t.total_ms)} / 均 ${formatDuration(t.avg_ms)}` : '';
          nums.textContent = `${t.count} 次${durPart}`;
          row.appendChild(nums);

          if (t.errors > 0) {
            const ep = document.createElement('span');
            ep.className = 'metric-err-pill';
            ep.textContent = `${t.errors} 错`;
            row.appendChild(ep);
          }
          colLeft.appendChild(row);
        }
      }

      const colRight = document.createElement('div');
      const rightTitle = document.createElement('div');
      rightTitle.className = 'metrics-col-title';
      rightTitle.textContent = '最慢操作 Top 6';
      colRight.appendChild(rightTitle);

      if (slowest.length === 0) {
        const empty = document.createElement('span');
        empty.className = 'session-bar-label';
        empty.textContent = '新执行的工具调用会自动记录耗时。';
        colRight.appendChild(empty);
      } else {
        const slowSlice = isMetricsExp ? slowest : slowest.slice(0, SECTION_LIMITS.metricsSlow);
        for (const s of slowSlice) {
          const row = document.createElement('div');
          row.className = 'slow-row';
          row.title = `${s.label} · ${s.target}`;
          row.addEventListener('click', () => filterByHotFile(s.target || s.label));

          const dur = document.createElement('span');
          dur.className = 'slow-dur';
          dur.textContent = formatDuration(s.duration_ms);
          row.appendChild(dur);

          const name = document.createElement('span');
          name.className = 'metric-name';
          name.style.minWidth = '60px';
          name.textContent = s.label;
          row.appendChild(name);

          const tgt = document.createElement('span');
          tgt.className = 'slow-target';
          tgt.textContent = s.target || '';
          row.appendChild(tgt);

          colRight.appendChild(row);
        }
      }

      grid.appendChild(colLeft);
      grid.appendChild(colRight);
      panel.appendChild(grid);
    }

    function renderArtifacts(stats) {
      const panel = document.getElementById('artifactsPanel');
      if (!panel) return;
      if (!showArtifacts || !stats) {
        panel.classList.remove('visible');
        return;
      }
      panel.classList.add('visible');

      const artifacts = stats.artifacts || [];
      const isArtExp = Boolean(sectionExpanded.artifacts);
      const artSig = JSON.stringify({
        exp: isArtExp,
        q: searchQuery,
        ar: artifacts.map(f => [f.full_target, f.last_id])
      });
      if (artSig === lastArtSig) return;
      lastArtSig = artSig;

      panel.innerHTML = '';
      const header = document.createElement('div');
      header.className = 'panel-header';
      const title = document.createElement('span');
      title.className = 'panel-title';
      title.textContent = '输出产物';
      header.appendChild(title);

      const rightWrap = document.createElement('div');
      rightWrap.className = 'panel-head-right';
      const meta = document.createElement('span');
      meta.className = 'session-bar-label';
      meta.textContent = `共 ${artifacts.length} 个`;
      rightWrap.appendChild(meta);
      if (artifacts.length > SECTION_LIMITS.artifacts) {
        const foldBtn = document.createElement('button');
        foldBtn.type = 'button';
        foldBtn.className = 'section-fold-btn';
        foldBtn.textContent = isArtExp ? '收起' : `展开全部 (${artifacts.length})`;
        foldBtn.addEventListener('click', () => toggleSectionExpanded('artifacts'));
        rightWrap.appendChild(foldBtn);
      }
      header.appendChild(rightWrap);
      panel.appendChild(header);

      const grid = document.createElement('div');
      grid.className = 'chip-grid';
      if (artifacts.length === 0) {
        const empty = document.createElement('span');
        empty.className = 'session-bar-label';
        empty.textContent = '当前筛选范围内暂无输出产物。';
        grid.appendChild(empty);
      } else {
        const visibleArt = isArtExp ? artifacts : artifacts.slice(0, SECTION_LIMITS.artifacts);
        for (const f of visibleArt) {
          const chip = buildFileChip(f, false);
          if (chip) grid.appendChild(chip);
        }
      }
      panel.appendChild(grid);
    }

    function updateCollapseBtn() {
      const btn = document.getElementById('btnCollapse');
      if (btn) btn.disabled = expandedIds.size === 0;
    }

    function setMode(mode) {
      filterMode = mode;
      lastRenderSig = '';
      document.getElementById('btnAll').classList.toggle('active', mode === 'all');
      document.getElementById('btnMutations').classList.toggle('active', mode === 'mutations');
      document.getElementById('btnErrors').classList.toggle('active', mode === 'errors');
      fetchEvents();
    }

    function onSearchInput(val) {
      searchQuery = (val || '').trim().toLowerCase();
      searchFromHotFile = false;
      lastStatsSig = '';
      lastMetricsSig = '';
      lastArtSig = '';
      lastRenderSig = '';
      renderStats(lastStats);
      renderMetrics(lastStats);
      renderArtifacts(lastStats);
      renderView();
    }

    function collapseAll() {
      if (expandedIds.size === 0) return;
      expandedIds.clear();
      lastRenderSig = '';
      renderView();
    }

    async function stopBgJob(jobId) {
      if (stoppingIds.has(jobId)) return;
      if (!window.confirm('确认立即停止后台任务 ' + jobId + ' 吗？')) return;
      stoppingIds.add(jobId);
      const btn = document.querySelector(`.bg-item[data-job-id="${CSS.escape(jobId)}"] .bg-stop-btn`);
      if (btn) { btn.disabled = true; btn.textContent = '停止中...'; }
      try {
        const res = await fetch('/activity/bg-jobs/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ job_id: jobId })
        });
        let data = {};
        try { data = await res.json(); } catch (_) {}
        if (!res.ok || !data.ok) {
          window.alert('停止任务失败：' + (data.message || data.error || ('HTTP ' + res.status)));
        }
        lastRenderSig = '';
        await fetchEvents();
      } catch (e) {
        window.alert('停止任务请求失败：' + e);
      } finally {
        stoppingIds.delete(jobId);
      }
    }

    const bgJobClocks = new Map();

    function tickBgJobClocks() {
      if (paused || bgJobClocks.size === 0) return;
      const bar = document.getElementById('bgBar');
      if (!bar) return;
      const now = Date.now();
      for (const [jobId, clock] of bgJobClocks.entries()) {
        const node = bar.querySelector(`.bg-item[data-job-id="${CSS.escape(jobId)}"] .bg-elapsed`);
        if (node) {
          const cur = Math.max(0, clock.baseElapsed + Math.floor((now - clock.syncedAtMs) / 1000));
          node.textContent = cur + 's';
        }
      }
    }

    function renderBgJobs(jobs) {
      const bar = document.getElementById('bgBar');
      if (!jobs || jobs.length === 0) {
        bgJobClocks.clear();
        bar.classList.remove('visible');
        bar.innerHTML = '';
        return;
      }
      bar.classList.add('visible');
      let title = bar.querySelector('.bg-title');
      if (!title) {
        title = document.createElement('span');
        title.className = 'bg-title';
        bar.appendChild(title);
      }
      title.textContent = `运行中后台任务 (${jobs.length})`;

      const activeIds = new Set(jobs.map(j => j.job_id));
      for (const id of Array.from(bgJobClocks.keys())) {
        if (!activeIds.has(id)) bgJobClocks.delete(id);
      }
      bar.querySelectorAll('.bg-item').forEach(node => {
        if (!activeIds.has(node.dataset.jobId)) node.remove();
      });

      const nowMs = Date.now();
      for (const j of jobs) {
        let item = bar.querySelector(`.bg-item[data-job-id="${CSS.escape(j.job_id)}"]`);
        if (!item) {
          item = document.createElement('span');
          item.className = 'bg-item';
          item.dataset.jobId = j.job_id;
          const idSpan = document.createElement('span');
          idSpan.className = 'bg-id';
          const elapsedSpan = document.createElement('span');
          elapsedSpan.className = 'bg-elapsed';
          const cmdSpan = document.createElement('span');
          cmdSpan.className = 'bg-cmd';
          const stopBtn = document.createElement('button');
          stopBtn.className = 'bg-stop-btn';
          stopBtn.addEventListener('click', () => stopBgJob(j.job_id));
          item.appendChild(idSpan);
          item.appendChild(elapsedSpan);
          item.appendChild(cmdSpan);
          item.appendChild(stopBtn);
          bar.appendChild(item);
        }
        const rawElapsed = Number(j.elapsed);
        const serverElapsed = Number.isFinite(rawElapsed) ? Math.max(0, Math.floor(rawElapsed)) : 0;
        const prevClock = bgJobClocks.get(j.job_id);
        let displayElapsed = serverElapsed;
        if (prevClock) {
          const prevDisplayed = Math.max(0, prevClock.baseElapsed + Math.floor((nowMs - prevClock.syncedAtMs) / 1000));
          if (prevDisplayed === serverElapsed + 1) {
            displayElapsed = prevDisplayed;
          }
        }
        bgJobClocks.set(j.job_id, { baseElapsed: displayElapsed, syncedAtMs: nowMs });
        item.querySelector('.bg-id').textContent = j.job_id;
        item.querySelector('.bg-elapsed').textContent = displayElapsed + 's';
        const cmdEl = item.querySelector('.bg-cmd');
        cmdEl.textContent = j.command || '';
        cmdEl.title = j.command || '';
        const stopBtn = item.querySelector('.bg-stop-btn');
        const isStopping = stoppingIds.has(j.job_id);
        stopBtn.disabled = isStopping;
        stopBtn.textContent = isStopping ? '停止中...' : '停止';
      }
    }

    function setSession(sid) {
      selectedSession = sid;
      if (searchFromHotFile) {
        searchFromHotFile = false;
        searchQuery = '';
        const input = document.getElementById('searchInput');
        if (input) input.value = '';
      }
      lastStatsSig = '';
      lastMetricsSig = '';
      lastArtSig = '';
      lastRenderSig = '';
      fetchEvents();
    }

    async function renameSessionPrompt(sid, currentCustom) {
      const next = window.prompt('给这个项目标签起个自定义名字（留空恢复默认项目名）：', currentCustom || '');
      if (next === null) return;
      try {
        await fetch('/activity/rename', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: sid, name: next })
        });
        lastRenderSig = '';
        fetchEvents();
      } catch (e) {
        console.error(e);
      }
    }

    function togglePause() {
      paused = !paused;
      document.getElementById('pauseLabel').textContent = paused ? '恢复刷新' : '暂停刷新';
      const statusLabel = paused ? '已暂停刷新' : '本机实时监控';
      document.getElementById('statusText').textContent = statusLabel;
      const pill = document.querySelector('.live-pill');
      if (pill) pill.title = statusLabel;
      document.getElementById('statusDot').classList.toggle('paused', paused);
      updateHeaderMenuIndicator();
    }

    async function restartServer(force = false) {
      const btn = document.getElementById('btnRestart');
      const lbl = document.getElementById('restartLabel');
      if (!btn || btn.disabled) return;
      btn.disabled = true;
      if (lbl) lbl.textContent = '重启中…';
      showToast('正在原地热重启 MCP 服务，隧道保持在线…', 'info', 0);
      let prevBootId = currentBootId || '';
      let requestSent = false;
      try {
        const res = await fetch('/activity/restart', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ force: !!force })
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 409 && data.has_running_jobs) {
          hideToast();
          btn.disabled = false;
          if (lbl) lbl.textContent = '重启服务';
          const ok = window.confirm((data.message || '当前有后台任务正在运行。') + '\\n确认仍要热重启 MCP 服务吗？');
          if (ok) return restartServer(true);
          return;
        }
        if (!res.ok || !data.ok) {
          const errMsg = data.message || data.error || ('HTTP ' + res.status);
          showToast('热重启失败：' + errMsg, 'err', 9000);
          btn.disabled = false;
          if (lbl) lbl.textContent = '重启服务';
          return;
        }
        prevBootId = data.previous_boot_id || prevBootId;
        requestSent = true;
      } catch (e) {
        if (!prevBootId) {
          showToast('热重启请求失败：' + (e && e.message ? e.message : String(e)), 'err', 9000);
          btn.disabled = false;
          if (lbl) lbl.textContent = '重启服务';
          return;
        }
        requestSent = true;
      }

      if (!requestSent) {
        btn.disabled = false;
        if (lbl) lbl.textContent = '重启服务';
        return;
      }

      const deadline = Date.now() + 18000;
      await new Promise(r => setTimeout(r, 650));
      while (Date.now() < deadline) {
        try {
          const h = await fetch('/health', { cache: 'no-store' });
          if (h.ok) {
            const hd = await h.json().catch(() => ({}));
            if (hd.boot_id && (!prevBootId || hd.boot_id !== prevBootId)) {
              const newVer = hd.version || '';
              if (lbl) lbl.textContent = '重启成功';
              showToast(`服务已热重启成功${newVer ? ' · v' + newVer : ''}，正在刷新页面…`, 'ok', 4000);
              try {
                sessionStorage.setItem('mcp_restart_toast', JSON.stringify({ ok: true, version: newVer, ts: Date.now() }));
              } catch (_) {}
              setTimeout(() => { window.location.reload(); }, 650);
              return;
            }
          }
        } catch (_) {}
        await new Promise(r => setTimeout(r, 450));
      }
      showToast('热重启超时：18 秒内未检测到新进程启动，请检查本地终端日志。', 'err', 0);
      btn.disabled = false;
      if (lbl) lbl.textContent = '重启服务';
    }

    function escapeHtml(s) {
      return String(s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function renderDiff(text) {
      return text.split('\\n').map(line => {
        const safe = escapeHtml(line);
        if (line.startsWith('+') && !line.startsWith('+++')) return '<span class="diff-add">' + safe + '</span>';
        if (line.startsWith('-') && !line.startsWith('---')) return '<span class="diff-del">' + safe + '</span>';
        if (line.startsWith('@@') || line.startsWith('---') || line.startsWith('+++')) return '<span class="diff-hunk">' + safe + '</span>';
        return '<span class="diff-norm">' + safe + '</span>';
      }).join('');
    }

    let permissionMode = 'full';
    let switchingPermCount = 0;

    function renderPermissionMode(mode) {
      const m = (mode === 'confirm' || mode === 'edit' || mode === 'readonly') ? mode : 'full';
      permissionMode = m;
      const bFull = document.getElementById('permFull');
      const bConf = document.getElementById('permConfirm');
      const bEdit = document.getElementById('permEdit');
      const bRo = document.getElementById('permReadonly');
      if (bFull) bFull.className = m === 'full' ? 'active-full' : '';
      if (bConf) bConf.className = m === 'confirm' ? 'active-confirm' : '';
      if (bEdit) bEdit.className = m === 'edit' ? 'active-edit' : '';
      if (bRo) bRo.className = m === 'readonly' ? 'active-readonly' : '';
      updateHeaderMenuIndicator();
    }

    async function setPermissionMode(mode) {
      if (switchingPermCount > 0 || mode === permissionMode) return;
      switchingPermCount += 1;
      const myEpoch = ++permEpoch;
      let switched = false;
      try {
        const res = await fetch('/activity/permission', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          window.alert('切换权限失败：' + (data.message || data.error || ('HTTP ' + res.status)));
          return;
        }
        if (myEpoch === permEpoch) {
          renderPermissionMode(data.mode || mode);
        }
        lastRenderSig = '';
        switched = true;
      } catch (e) {
        window.alert('切换权限请求失败：' + e);
      } finally {
        permEpoch += 1;
        switchingPermCount = Math.max(0, switchingPermCount - 1);
      }
      if (switched) {
        await fetchEvents();
      }
    }

    function badgeClass(ev) {
      if (ev.status === 'blocked') return 'badge blocked';
      if (ev.status !== 'ok') return 'badge err';
      if (ev.action === 'edit_file' || ev.action === 'batch_edit_files') return 'badge edit';
      if (ev.action === 'write_file') return 'badge write';
      if (ev.action === 'rollback_file' || ev.action === 'permission_change' || ev.action === 'swarm_board' || ev.action === 'high_risk_approval') return 'badge rollback';
      if (ev.action === 'run_command' || ev.action === 'start_background_command' || ev.action === 'stop_background_job' || ev.action === 'send_job_input' || ev.action === 'run_admin_command' || ev.action === 'worktree_manage') return 'badge cmd';
      return 'badge';
    }

    function toggleExpand(id) {
      if (expandedIds.has(id)) expandedIds.delete(id);
      else expandedIds.add(id);
      lastRenderSig = '';
      renderView();
    }

    function renderSessions(sessions) {
      const bar = document.getElementById('sessionBar');
      bar.innerHTML = '';
      if (!sessions || sessions.length === 0) return;

      const labelEl = document.createElement('span');
      labelEl.className = 'session-bar-label';
      labelEl.textContent = '项目';
      bar.appendChild(labelEl);

      const total = sessions.reduce((acc, s) => acc + s.count, 0);
      const allBtn = document.createElement('button');
      allBtn.className = 'session-all-btn' + (selectedSession === 'all' ? ' active' : '');
      allBtn.textContent = `全部 ${total}`;
      allBtn.addEventListener('click', () => setSession('all'));
      bar.appendChild(allBtn);

      for (const s of sessions) {
        const grp = document.createElement('span');
        grp.className = 'session-group' + (selectedSession === s.session_id ? ' active' : '');

        const pill = document.createElement('button');
        pill.className = 'session-pill';
        const dot = document.createElement('span');
        dot.className = 'session-dot';
        dot.style.background = s.session_color || '#5b46e8';
        pill.appendChild(dot);
        pill.appendChild(document.createTextNode(`${s.session_label} ${s.count}`));
        pill.addEventListener('click', () => setSession(s.session_id));

        const ren = document.createElement('button');
        ren.className = 'rename-btn';
        ren.title = '自定义项目名';
        ren.innerHTML = ICON_PENCIL;
        ren.addEventListener('click', () => renameSessionPrompt(s.session_id, s.custom_name || ''));

        grp.appendChild(pill);
        grp.appendChild(ren);
        bar.appendChild(grp);
      }
    }

    function renderView() {
      const sessions = lastSessions || [];
      let events = lastRawEvents || [];
      const liveIds = new Set(events.map(ev => ev.id));
      for (const id of Array.from(expandedIds)) {
        if (!liveIds.has(id)) expandedIds.delete(id);
      }
      updateCollapseBtn();
      updateHeaderMenuIndicator();

      if (searchQuery) {
        events = events.filter(ev => {
          const hay = `${ev.target || ''} ${ev.summary || ''} ${ev.label || ''} ${ev.action || ''} ${ev.session_label || ''} ${ev.detail || ''}`.toLowerCase();
          return hay.includes(searchQuery);
        });
      }
      const collapsedEvents = [];
      const seenBgPollIdx = new Map();
      for (const ev of events) {
        if (ev.action === 'get_background_job' && ev.status === 'ok' && ev.target) {
          const prevIdx = seenBgPollIdx.get(ev.target);
          if (prevIdx !== undefined) {
            collapsedEvents[prevIdx]._pollCount += 1;
            continue;
          }
          const clone = Object.assign({}, ev, { _pollCount: 1 });
          seenBgPollIdx.set(ev.target, collapsedEvents.length);
          collapsedEvents.push(clone);
        } else {
          collapsedEvents.push(ev);
        }
      }
      const isListExp = Boolean(sectionExpanded.list);
      const sig = JSON.stringify({
        exp: isListExp,
        m: filterMode,
        q: searchQuery,
        s: selectedSession,
        e: Array.from(expandedIds).sort(),
        rb: Array.from(rollingBackIds).sort(),
        sc: sessions.map(x => [x.session_id, x.session_label, x.count]),
        ev: collapsedEvents.map(x => [x.id, x.session_label, x.status, x._pollCount || 1, !!x.can_rollback, !!x.rolled_back, x.duration_ms ?? null])
      });
      if (sig === lastRenderSig) return;
      lastRenderSig = sig;

      renderSessions(sessions);
      const foldBar = document.getElementById('feedFoldBar');
      const list = document.getElementById('list');
      if (collapsedEvents.length === 0) {
        if (foldBar) foldBar.innerHTML = '';
        list.innerHTML = '<div class="empty">当前筛选范围内暂无记录。</div>';
        return;
      }
      const totalEvCount = collapsedEvents.length;
      const visibleEvents = (isListExp || totalEvCount <= SECTION_LIMITS.list)
        ? collapsedEvents
        : collapsedEvents.slice(0, SECTION_LIMITS.list);
      if (foldBar) {
        foldBar.innerHTML = '';
        const info = document.createElement('span');
        info.textContent = (isListExp || totalEvCount <= SECTION_LIMITS.list)
          ? `活动记录 · 共 ${totalEvCount} 条`
          : `活动记录 · 默认展示最新 ${visibleEvents.length} / ${totalEvCount} 条`;
        foldBar.appendChild(info);
        if (totalEvCount > SECTION_LIMITS.list) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'section-fold-btn';
          btn.textContent = isListExp ? `收起，仅看最新 ${SECTION_LIMITS.list} 条` : `展开全部 ${totalEvCount} 条`;
          btn.addEventListener('click', () => toggleSectionExpanded('list'));
          foldBar.appendChild(btn);
        }
      }
      list.innerHTML = visibleEvents.map(ev => {
        const isOpen = expandedIds.has(ev.id);
        const hasDetail = Boolean(ev.detail && ev.detail.trim());
        const sColor = escapeHtml(ev.session_color || '#5b46e8');
        const sLabel = escapeHtml(ev.session_label || '其他操作');
        const cleanLabel = escapeHtml(stripEmoji(ev.label));
        const pollSuffix = ev._pollCount > 1 ? ` · 查询 ${ev._pollCount} 次` : '';
        const durText = ev.duration_ms !== undefined && ev.duration_ms !== null ? formatDuration(ev.duration_ms) : '';
        const durHtml = durText ? `<span class="dur-pill">${escapeHtml(durText)}</span>` : '';
        let rbHtml = '';
        if (ev.rolled_back) {
          rbHtml = '<span class="rolled-pill">已撤销</span>';
        } else if (ev.can_rollback) {
          const busy = rollingBackIds.has(ev.id);
          rbHtml = `<button type="button" class="rollback-btn" data-rb-id="${Number(ev.id)}" data-rb-target="${escapeHtml(ev.target || '')}" ${busy ? 'disabled' : ''}>${ICON_UNDO}<span>${busy ? '撤销中…' : '撤销改动'}</span></button>`;
        }
        const chevHtml = hasDetail ? ICON_CHEVRON.replace('class="ic chevron"', `class="ic chevron${isOpen ? ' open' : ''}"`) : '';
        const cardCls = ev.status === 'blocked' ? 'card blocked' : 'card';
        return `
          <div class="${cardCls}">
            <div class="card-head" data-ev-id="${Number(ev.id)}">
              <div class="card-left">
                <span class="time">${escapeHtml(ev.time)}</span>
                <span class="session-tag"><span class="session-dot" style="background:${sColor}"></span>${sLabel}</span>
                <span class="${badgeClass(ev)}">${cleanLabel}</span>
                <span class="target">${escapeHtml(ev.target)}</span>
              </div>
              <div class="card-right">
                ${durHtml}
                <span class="summary">${escapeHtml((ev.summary || '') + pollSuffix)}</span>
                ${rbHtml}
                ${chevHtml}
              </div>
            </div>
            ${isOpen && hasDetail ? `<div class="detail">${renderDiff(ev.detail)}</div>` : ''}
          </div>
        `;
      }).join('');
      list.querySelectorAll('.card-head').forEach(el => {
        el.addEventListener('click', () => toggleExpand(Number(el.dataset.evId)));
      });
      list.querySelectorAll('.rollback-btn').forEach(btn => {
        btn.addEventListener('click', (evt) => {
          evt.stopPropagation();
          rollbackEvent(Number(btn.dataset.rbId), btn.dataset.rbTarget || '');
        });
      });
    }

    let lastWatcherState = null;
    let lastWatcherSig = '';
    let togglingWatcher = false;

    function renderWatcher(w) {
      const bar = document.getElementById('watcherBar');
      if (!bar) return;
      const state = w && typeof w === 'object' ? w : {
        enabled: false,
        running: false,
        default_account_id: 'acct-1',
        total_resumed: 0,
        last_error: '',
        sessions: [],
        recent_events: []
      };
      lastWatcherState = state;
      const sessions = Array.isArray(state.sessions) ? state.sessions : [];
      const rawAccounts = Array.isArray(state.accounts) && state.accounts.length > 0
        ? state.accounts
        : [
            { id: 'acct-1', email: '', display_name: 'acct-1' },
            { id: 'acct-2', email: '', display_name: 'acct-2' },
            { id: 'acct-3', email: '', display_name: 'acct-3' }
          ];
      const sig = JSON.stringify({
        en: Boolean(state.enabled),
        run: Boolean(state.running),
        poll: Number(state.poll_interval_seconds || 20),
        acct: String(state.default_account_id || 'acct-1'),
        accts: rawAccounts.map(a => [a.id, a.display_name || a.email || a.id]),
        tot: Number(state.total_resumed || 0),
        sess: sessions.slice(0, 6).map(s => [
          String(s.url || ''),
          String(s.title || ''),
          String(s.last_status || ''),
          Number(s.resume_count || 0),
          Number(s.last_checked_at || 0)
        ]),
        err: String(state.last_error || ''),
        busy: togglingWatcher
      });
      const navDot = document.getElementById('settingsWatcherDot');
      if (navDot) {
        navDot.className = 'settings-dot' + (state.enabled ? (state.running ? ' on' : ' wait') : '');
      }
      if (sig === lastWatcherSig) return;
      lastWatcherSig = sig;

      bar.textContent = '';

      const controlsRow = document.createElement('div');
      controlsRow.className = 'watcher-controls-row';

      const left = document.createElement('div');
      left.className = 'watcher-left';

      const dot = document.createElement('span');
      dot.className = 'watcher-dot' + (state.enabled ? (state.running ? ' on' : ' wait') : '');
      left.appendChild(dot);

      const meta = document.createElement('span');
      meta.className = 'watcher-meta';
      const pollSec = Number(state.poll_interval_seconds || 20);
      const statusText = !state.enabled
        ? '已关闭'
        : (state.running ? `后台主动巡检中（每 ${pollSec} 秒）· 不抢焦点` : '已开启 · 待命中');
      meta.textContent = `${statusText} · 监听 ${sessions.length} 个标签 · 已续接 ${Number(state.total_resumed || 0)} 次`;
      left.appendChild(meta);

      if (state.last_error) {
        const err = document.createElement('span');
        err.className = 'watcher-err';
        err.title = String(state.last_error);
        err.textContent = String(state.last_error);
        left.appendChild(err);
      }

      controlsRow.appendChild(left);

      const right = document.createElement('div');
      right.className = 'watcher-right';

      const sel = document.createElement('select');
      sel.className = 'watcher-select';
      sel.disabled = togglingWatcher;
      sel.title = '选择复用哪个 external-ai-cli 账号登录态（独立隔离目录，不锁生图）';
      const curAcct = String(state.default_account_id || 'acct-1');
      const acctOptions = rawAccounts.map(a => ({
        id: String(a.id || ''),
        label: String(a.email || a.display_name || a.id || '')
      })).filter(a => a.id);
      if (!acctOptions.some(a => a.id === curAcct)) {
        acctOptions.unshift({ id: curAcct, label: curAcct });
      }
      for (const a of acctOptions) {
        const opt = document.createElement('option');
        opt.value = a.id;
        opt.textContent = a.label;
        if (a.id === curAcct) opt.selected = true;
        sel.appendChild(opt);
      }
      sel.addEventListener('change', () => {
        toggleWatcherState(Boolean(lastWatcherState && lastWatcherState.enabled), sel.value);
      });
      right.appendChild(sel);

      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'watcher-toggle-btn' + (state.enabled ? ' active' : '');
      btn.disabled = togglingWatcher;
      btn.textContent = togglingWatcher
        ? '切换中…'
        : (state.enabled ? '已开启 · 点击关闭' : '开启无头续接');
      btn.addEventListener('click', () => {
        toggleWatcherState(!(lastWatcherState && lastWatcherState.enabled), sel.value);
      });
      right.appendChild(btn);

      controlsRow.appendChild(right);
      bar.appendChild(controlsRow);

      if (sessions.length > 0) {
        const listEl = document.createElement('div');
        listEl.className = 'watcher-session-list';
        const statusMap = {
          watching: '巡检中',
          generating: '生成中',
          resumed: '已自动续接',
          already_resumed: '已续接待回应',
          draft_present: '有未发送草稿',
          registered: '已登记',
          failed: '巡检异常'
        };
        for (const s of sessions.slice(0, 6)) {
          const item = document.createElement('div');
          item.className = 'watcher-session-item';
          const name = document.createElement('span');
          name.className = 'watcher-session-name';
          const rawUrl = String(s.url || '');
          let shortTail = rawUrl;
          try {
            shortTail = new URL(rawUrl).pathname || rawUrl;
          } catch {}
          name.textContent = String(s.title || shortTail || rawUrl);
          name.title = rawUrl;
          item.appendChild(name);

          const st = document.createElement('span');
          st.className = 'watcher-session-status';
          const stLabel = statusMap[String(s.last_status || '')] || String(s.last_status || '已登记');
          const cnt = Number(s.resume_count || 0);
          st.textContent = cnt > 0 ? `${stLabel} · 续接 ${cnt} 次` : stLabel;
          item.appendChild(st);
          listEl.appendChild(item);
        }
        bar.appendChild(listEl);
      }
    }

    function _watcherAccountLabel(accountId, watcherState) {
      const id = String(accountId || 'acct-1');
      const list = watcherState && Array.isArray(watcherState.accounts) ? watcherState.accounts : [];
      const hit = list.find(a => a && String(a.id) === id);
      return hit ? String(hit.email || hit.display_name || id) : id;
    }

    async function toggleWatcherState(nextEnabled, accountId) {
      if (togglingWatcher) return;
      togglingWatcher = true;
      lastWatcherSig = '';
      renderWatcher(lastWatcherState);
      try {
        const res = await fetch('/activity/watcher/toggle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            enabled: Boolean(nextEnabled),
            default_account_id: String(accountId || 'acct-1')
          })
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          showToast(data.error || '切换无头后台续接失败', 'err', 4000);
        } else {
          const w = data.watcher || null;
          if (w) {
            lastWatcherSig = '';
            renderWatcher(w);
          }
          const acctLabel = _watcherAccountLabel(accountId, w || lastWatcherState);
          showToast(
            nextEnabled
              ? `已开启无头后台续接 · ${acctLabel}`
              : `已关闭无头后台续接 · 默认账号 ${acctLabel}`,
            'ok',
            3200
          );
        }
      } catch (e) {
        showToast('无头后台续接请求失败：' + e.message, 'err', 4000);
      } finally {
        togglingWatcher = false;
        lastWatcherSig = '';
        fetchEvents();
      }
    }

    let readOnlyView = false;
    let settingsModalOpen = false;
    let mobileAccessBusy = false;

    function applyReadOnlyView(isRo) {
      const next = Boolean(isRo);
      if (next === readOnlyView) return;
      readOnlyView = next;
      document.body.classList.toggle('readonly-view', next);
      if (next && settingsModalOpen) closeSettingsModal();
      const st = document.getElementById('statusText');
      if (st) st.textContent = next ? '手机只读监控' : '本机实时监控';
    }

    function _renderMobileQrBox(title, sub, url, svgMarkup) {
      const box = document.createElement('div');
      box.className = 'mobile-qr-box';
      const lbl = document.createElement('div');
      lbl.className = 'mobile-qr-label';
      lbl.textContent = title;
      box.appendChild(lbl);
      const desc = document.createElement('div');
      desc.className = 'mobile-qr-sub';
      desc.textContent = sub;
      box.appendChild(desc);

      if (url && svgMarkup) {
        const qrWrap = document.createElement('div');
        qrWrap.innerHTML = svgMarkup;
        box.appendChild(qrWrap);
        const urlEl = document.createElement('div');
        urlEl.className = 'mobile-qr-url';
        urlEl.textContent = url;
        box.appendChild(urlEl);
        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'btn-ghost';
        copyBtn.textContent = '复制链接';
        copyBtn.addEventListener('click', async () => {
          try {
            await navigator.clipboard.writeText(url);
            showToast('已复制手机只读监控链接', 'ok', 2500);
          } catch {
            showToast('请手动全选上方链接复制', 'info', 2500);
          }
        });
        box.appendChild(copyBtn);
      } else {
        const empty = document.createElement('div');
        empty.className = 'mobile-qr-sub';
        empty.textContent = '当前未检测到可用地址';
        box.appendChild(empty);
      }
      return box;
    }

    function _renderMobileAccessPanel(info) {
      const panel = document.getElementById('mobileAccessPanel');
      if (!panel || readOnlyView) return;
      panel.textContent = '';

      const head = document.createElement('div');
      head.className = 'panel-header';
      const title = document.createElement('span');
      title.className = 'settings-section-desc';
      title.textContent = '扫码后 30 天免重复登录，纯只读不可改权限或执行命令。';
      head.appendChild(title);

      const right = document.createElement('div');
      right.className = 'panel-head-right';
      const rotBtn = document.createElement('button');
      rotBtn.type = 'button';
      rotBtn.className = 'btn-ghost';
      rotBtn.disabled = mobileAccessBusy;
      rotBtn.textContent = mobileAccessBusy ? '重置中…' : '重置密钥（踢出已登录手机）';
      rotBtn.addEventListener('click', rotateMobileAccessToken);
      right.appendChild(rotBtn);
      head.appendChild(right);
      panel.appendChild(head);

      const grid = document.createElement('div');
      grid.className = 'mobile-qr-grid';
      grid.appendChild(
        _renderMobileQrBox(
          '外网隧道访问（4G / 5G 随时看）',
          '走 Cloudflare HTTPS 隧道，出门在外也能随时看',
          info.tunnel_url || '',
          info.tunnel_qr_svg || ''
        )
      );
      const lanSub = info.lan_bound
        ? '家里同一 Wi-Fi 直连电脑，延迟更低'
        : '当前服务仅监听 127.0.0.1，请用 0.0.0.0 启动以启用局域网直连';
      grid.appendChild(
        _renderMobileQrBox(
          '家里 Wi-Fi 局域网直连',
          lanSub,
          info.lan_url || '',
          info.lan_qr_svg || ''
        )
      );
      panel.appendChild(grid);
    }

    async function loadMobileAccessInfo() {
      if (readOnlyView) return;
      const panel = document.getElementById('mobileAccessPanel');
      if (panel && !panel.children.length) {
        panel.textContent = '';
        const loading = document.createElement('div');
        loading.className = 'settings-section-desc';
        loading.textContent = '正在加载手机只读监控二维码…';
        panel.appendChild(loading);
      }
      try {
        const res = await fetch('/activity/mobile-access');
        const data = await res.json();
        if (!res.ok || !data.ok) {
          showToast(data.error || '获取手机监控入口失败', 'err', 3500);
          return;
        }
        _renderMobileAccessPanel(data);
      } catch (e) {
        showToast('获取手机监控入口失败：' + e.message, 'err', 3500);
      }
    }

    function openSettingsModal() {
      if (readOnlyView) return;
      settingsModalOpen = true;
      const modal = document.getElementById('settingsModal');
      if (modal) modal.classList.add('open');
      if (headerMenuOpen) toggleHeaderMenu(false);
      loadMobileAccessInfo();
    }

    function closeSettingsModal() {
      settingsModalOpen = false;
      const modal = document.getElementById('settingsModal');
      if (modal) modal.classList.remove('open');
    }

    function toggleSettingsModal() {
      if (settingsModalOpen) {
        closeSettingsModal();
      } else {
        openSettingsModal();
      }
    }

    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && settingsModalOpen) {
        closeSettingsModal();
      }
    });

    async function rotateMobileAccessToken() {
      if (mobileAccessBusy || readOnlyView) return;
      mobileAccessBusy = true;
      const prevBtn = document.querySelector('#mobileAccessPanel .panel-head-right button');
      if (prevBtn) {
        prevBtn.disabled = true;
        prevBtn.textContent = '重置中…';
      }
      try {
        const res = await fetch('/activity/mobile-access/rotate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({})
        });
        const data = await res.json();
        mobileAccessBusy = false;
        if (!res.ok || !data.ok) {
          showToast(data.error || '重置手机监控密钥失败', 'err', 3500);
          if (prevBtn) {
            prevBtn.disabled = false;
            prevBtn.textContent = '重置密钥（踢出已登录手机）';
          }
        } else {
          _renderMobileAccessPanel(data);
          showToast('已重置手机只读密钥，旧手机会话已全部失效', 'ok', 3500);
        }
      } catch (e) {
        mobileAccessBusy = false;
        if (prevBtn) {
          prevBtn.disabled = false;
          prevBtn.textContent = '重置密钥（踢出已登录手机）';
        }
        showToast('重置密钥失败：' + e.message, 'err', 3500);
      } finally {
        mobileAccessBusy = false;
      }
    }

    async function fetchEvents() {
      const mySeq = ++reqSeq;
      const myPermEpoch = permEpoch;
      try {
        const qs = new URLSearchParams({
          only_mutations: filterMode === 'mutations' ? '1' : '0',
          only_errors: filterMode === 'errors' ? '1' : '0',
          session_id: selectedSession
        });
        const res = await fetch('/activity/events?' + qs.toString());
        if (mySeq !== reqSeq) return;
        const data = await res.json();
        applyReadOnlyView(Boolean(data.read_only_view));
        const sessions = data.sessions || [];
        const runningJobs = data.running_jobs || [];
        if (data.permission_mode && switchingPermCount === 0 && myPermEpoch === permEpoch) {
          renderPermissionMode(data.permission_mode);
        }
        renderApprovals(data.pending_approvals || []);
        renderQuestions(data.pending_questions || []);
        renderWatcher(data.watcher || null);
        lastLiveSummary = data.live_summary || null;
        renderLiveSummary(lastLiveSummary);
        if (data.boot_id) currentBootId = String(data.boot_id);
        if (data.version && data.version !== currentVersion) {
          currentVersion = String(data.version);
          const vb = document.getElementById('versionBadge');
          if (vb) {
            vb.textContent = 'v' + currentVersion;
            vb.classList.add('visible');
          }
        }
        if (selectedSession !== 'all' && !sessions.some(s => s.session_id === selectedSession)) {
          selectedSession = 'all';
          lastStatsSig = '';
          lastMetricsSig = '';
          lastArtSig = '';
          lastRenderSig = '';
          fetchEvents();
          return;
        }
        lastSessions = sessions;
        lastRawEvents = data.events || [];
        lastStats = data.stats || null;
        lastSwarm = data.swarm || null;
        renderBgJobs(runningJobs);
        renderStats(lastStats);
        renderMetrics(lastStats);
        renderArtifacts(lastStats);
        renderSwarm(lastSwarm);
        renderView();
      } catch (e) {
        console.error(e);
      }
    }

    updateCollapseBtn();
    checkPendingRestartToast();
    fetchEvents();
    setInterval(() => { if (!paused) fetchEvents(); }, 2000);
    setInterval(() => { tickBgJobClocks(); tickApprovalCountdowns(); tickQuestionCountdowns(); }, 1000);
  </script>
</body>
</html>
"""


def render_activity_html() -> str:
    return ACTIVITY_PAGE_HTML
