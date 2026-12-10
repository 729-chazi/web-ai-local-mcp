"""Turn-level multi-file checkpoints, on-demand colored diff, and async mid-turn steering notes.

Designed for zero agent burden and zero context bloat:
- Checkpoints group file mutations within a turn (15s window per session or explicit batch group_id)
  using bytes already in memory (zero extra disk reads, zero extra MCP tools).
- Diffs are computed on-demand for /activity UI only and always pass through redact_secrets().
- Steering notes emit 0 bytes when empty, piggyback once on the next tool call return, and are
  immediately marked delivered so they never repeat.
"""

from __future__ import annotations

from collections import deque
from contextlib import ExitStack
from datetime import datetime
import difflib
import hashlib
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from secrets_guard import redact_secrets

# ── Limits & constants ────────────────────────────────────────────────────────
MAX_CHECKPOINTS = 50
MAX_CHECKPOINT_BYTES = 2 * 1024 * 1024        # 2 MB per checkpoint
MAX_TOTAL_SNAPSHOT_BYTES = 24 * 1024 * 1024   # 24 MB across all checkpoints
MAX_SINGLE_FILE_BYTES = 1 * 1024 * 1024       # 1 MB per file snapshot
MERGE_WINDOW_SECONDS = 15.0
MAX_DIFF_LINES_DEFAULT = 400
MAX_DIFF_LINES_HARD = 1000

MAX_STEERING_NOTES = 10
MAX_STEERING_NOTE_CHARS = 500
MAX_DELIVERED_HISTORY = 8

_CHECKPOINT_LOCK = threading.Lock()
_CHECKPOINT_SEQ = 0
_CHECKPOINTS: deque[dict[str, Any]] = deque()
_IN_PROGRESS_ROLLBACKS: set[str] = set()

_STEERING_LOCK = threading.Lock()
_STEERING_SEQ = 0
_STEERING_QUEUE: list[dict[str, Any]] = []
_STEERING_DELIVERED: deque[dict[str, Any]] = deque(maxlen=MAX_DELIVERED_HISTORY)


def _canon_path(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(path_str))


def _file_entry_bytes(entry: dict[str, Any]) -> int:
    total = 0
    b = entry.get("before_bytes")
    if isinstance(b, (bytes, bytearray)):
        total += len(b)
    a = entry.get("after_bytes")
    if isinstance(a, (bytes, bytearray)):
        total += len(a)
    return total


def _checkpoint_bytes(cp: dict[str, Any]) -> int:
    return sum(_file_entry_bytes(f) for f in cp["files"].values())


def _evict_checkpoints_locked() -> None:
    while len(_CHECKPOINTS) > MAX_CHECKPOINTS:
        oldest = _CHECKPOINTS[0]
        if oldest["id"] in _IN_PROGRESS_ROLLBACKS:
            break
        _CHECKPOINTS.popleft()

    total_bytes = sum(_checkpoint_bytes(cp) for cp in _CHECKPOINTS)
    while total_bytes > MAX_TOTAL_SNAPSHOT_BYTES and len(_CHECKPOINTS) > 1:
        oldest = _CHECKPOINTS[0]
        if oldest["id"] in _IN_PROGRESS_ROLLBACKS:
            break
        total_bytes -= _checkpoint_bytes(oldest)
        _CHECKPOINTS.popleft()


def record_checkpoint_file(
    *,
    session_id: str,
    client_name: str,
    tool: str,
    target_path: str,
    before_existed: bool,
    before_bytes: bytes | None,
    after_bytes: bytes | None,
    after_sha256: str,
    added: int = 0,
    removed: int = 0,
    group_id: str | None = None,
) -> str:
    """Record a file mutation into the current turn checkpoint (or create a new one)."""
    global _CHECKPOINT_SEQ
    now = time.time()
    sid = (session_id or "default").strip() or "default"
    cname = (client_name or "").strip()
    norm_key = _canon_path(target_path)

    # Cap stored raw bytes to protect memory
    snap_before: bytes | None = None
    has_valid_before = not before_existed
    if before_existed and isinstance(before_bytes, (bytes, bytearray)):
        if len(before_bytes) <= MAX_SINGLE_FILE_BYTES:
            snap_before = bytes(before_bytes)
            has_valid_before = True

    snap_after: bytes | None = None
    if isinstance(after_bytes, (bytes, bytearray)) and len(after_bytes) <= MAX_SINGLE_FILE_BYTES:
        snap_after = bytes(after_bytes)

    added_bytes = (len(snap_before) if snap_before else 0) + (len(snap_after) if snap_after else 0)

    with _CHECKPOINT_LOCK:
        target_cp: dict[str, Any] | None = None
        if _CHECKPOINTS:
            latest = _CHECKPOINTS[-1]
            same_group = bool(group_id) and latest.get("group_id") == group_id
            same_window = (
                not group_id
                and not latest.get("group_id")
                and latest["session_id"] == sid
                and (now - float(latest["updated_at"])) <= MERGE_WINDOW_SECONDS
            )
            if (
                (same_group or same_window)
                and not latest["rolled_back"]
                and latest["id"] not in _IN_PROGRESS_ROLLBACKS
            ):
                cur_bytes = _checkpoint_bytes(latest)
                existing_entry = latest["files"].get(norm_key)
                if existing_entry is not None:
                    old_after = existing_entry.get("after_bytes")
                    old_after_len = len(old_after) if isinstance(old_after, (bytes, bytearray)) else 0
                    new_after_len = len(snap_after) if snap_after is not None else 0
                    delta = new_after_len - old_after_len
                else:
                    delta = added_bytes
                if cur_bytes + max(0, delta) <= MAX_CHECKPOINT_BYTES:
                    target_cp = latest

        if target_cp is None:
            _CHECKPOINT_SEQ += 1
            target_cp = {
                "id": f"cp-{_CHECKPOINT_SEQ}",
                "session_id": sid,
                "client_name": cname,
                "created_at": now,
                "updated_at": now,
                "tools": [tool],
                "files": {},
                "rolled_back": False,
                "rolled_back_at": None,
                "group_id": group_id or None,
            }
            _CHECKPOINTS.append(target_cp)

        target_cp["updated_at"] = now
        if tool not in target_cp["tools"]:
            target_cp["tools"].append(tool)

        existing = target_cp["files"].get(norm_key)
        if existing is not None:
            # Preserve original pre-turn state so rollback reverts the entire turn cleanly
            existing["after_bytes"] = snap_after
            existing["after_sha256"] = after_sha256
            existing["added"] = int(existing.get("added", 0)) + max(0, int(added))
            existing["removed"] = int(existing.get("removed", 0)) + max(0, int(removed))
            existing["tool"] = tool
            existing["updated_at"] = now
        else:
            target_cp["files"][norm_key] = {
                "path": target_path,
                "name": os.path.basename(target_path) or target_path,
                "before_existed": bool(before_existed),
                "before_bytes": snap_before,
                "has_valid_before": bool(has_valid_before),
                "after_bytes": snap_after,
                "after_sha256": after_sha256,
                "added": max(0, int(added)),
                "removed": max(0, int(removed)),
                "tool": tool,
                "updated_at": now,
            }

        _evict_checkpoints_locked()
        return str(target_cp["id"])


def _can_rollback_cp(cp: dict[str, Any]) -> bool:
    if cp.get("rolled_back"):
        return False
    if cp["id"] in _IN_PROGRESS_ROLLBACKS:
        return False
    files = cp.get("files") or {}
    if not files:
        return False
    return all(bool(entry.get("has_valid_before")) for entry in files.values())


def list_checkpoints(
    session_id: str = "all",
    limit: int = 20,
    allow_rollback: bool = True,
) -> list[dict[str, Any]]:
    """Return lightweight metadata list of recent checkpoints (newest first) for /activity polling."""
    out: list[dict[str, Any]] = []
    want_sid = (session_id or "all").strip()
    cap = max(1, min(int(limit), MAX_CHECKPOINTS))
    with _CHECKPOINT_LOCK:
        for cp in reversed(_CHECKPOINTS):
            if want_sid != "all" and cp["session_id"] != want_sid:
                continue
            files_meta = []
            total_add = 0
            total_rem = 0
            for entry in cp["files"].values():
                add_n = int(entry.get("added", 0))
                rem_n = int(entry.get("removed", 0))
                total_add += add_n
                total_rem += rem_n
                files_meta.append(
                    {
                        "path": entry["path"],
                        "name": entry["name"],
                        "before_existed": bool(entry["before_existed"]),
                        "added": add_n,
                        "removed": rem_n,
                        "tool": entry["tool"],
                    }
                )
            ts = float(cp["updated_at"])
            out.append(
                {
                    "id": cp["id"],
                    "session_id": cp["session_id"],
                    "client_name": cp["client_name"],
                    "created_at": cp["created_at"],
                    "updated_at": ts,
                    "time_str": datetime.fromtimestamp(ts).strftime("%H:%M:%S"),
                    "tools": list(cp["tools"]),
                    "file_count": len(files_meta),
                    "total_added": total_add,
                    "total_removed": total_rem,
                    "rolled_back": bool(cp["rolled_back"]),
                    "can_rollback": bool(allow_rollback and _can_rollback_cp(cp)),
                    "files": files_meta,
                }
            )
            if len(out) >= cap:
                break
    return out


def _compute_entry_diff(entry: dict[str, Any], max_lines: int) -> dict[str, Any]:
    path_str = entry["path"]
    name = entry["name"]
    before_existed = bool(entry["before_existed"])
    before_b = entry.get("before_bytes")
    after_b = entry.get("after_bytes")

    if before_existed and before_b is None:
        return {
            "path": path_str,
            "name": name,
            "before_existed": True,
            "added": int(entry.get("added", 0)),
            "removed": int(entry.get("removed", 0)),
            "diff_lines": ["(修改前文件超出快照体积上限，无法展示完整 Diff)"],
            "truncated": False,
        }
    if after_b is None:
        return {
            "path": path_str,
            "name": name,
            "before_existed": before_existed,
            "added": int(entry.get("added", 0)),
            "removed": int(entry.get("removed", 0)),
            "diff_lines": ["(修改后文件超出快照体积上限，无法展示完整 Diff)"],
            "truncated": False,
        }

    before_text = (
        redact_secrets(before_b.decode("utf-8", errors="replace"))
        if (before_existed and before_b is not None)
        else ""
    )
    after_text = redact_secrets(after_b.decode("utf-8", errors="replace"))

    if before_existed:
        raw_lines = list(
            difflib.unified_diff(
                before_text.splitlines(),
                after_text.splitlines(),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
                lineterm="",
                n=3,
            )
        )
    else:
        after_lines = after_text.splitlines()
        raw_lines = [f"--- /dev/null", f"+++ b/{name}", f"@@ -0,0 +1,{len(after_lines)} @@"]
        raw_lines.extend(f"+{ln}" for ln in after_lines[: max_lines + 1])

    truncated = len(raw_lines) > max_lines
    sliced = raw_lines[:max_lines]
    # Defensive per-line redaction pass on top of full-text redaction
    redacted_lines = [redact_secrets(ln) for ln in sliced]
    if truncated:
        redacted_lines.append(f"... (Diff 已截断，仅展示前 {max_lines} 行)")

    add_cnt = sum(1 for ln in raw_lines if ln.startswith("+") and not ln.startswith("+++"))
    rem_cnt = sum(1 for ln in raw_lines if ln.startswith("-") and not ln.startswith("---"))

    return {
        "path": path_str,
        "name": name,
        "before_existed": before_existed,
        "added": add_cnt,
        "removed": rem_cnt,
        "diff_lines": redacted_lines,
        "truncated": truncated,
    }


def get_checkpoint_diff(
    checkpoint_id: str,
    file_path: str | None = None,
    max_lines: int = MAX_DIFF_LINES_DEFAULT,
) -> tuple[int, dict[str, Any]]:
    """Compute redacted unified diff for a checkpoint (or a single file inside it)."""
    cid = (checkpoint_id or "").strip()
    if not cid:
        return 400, {"ok": False, "error": "invalid_checkpoint_id", "message": "缺少 checkpoint_id"}
    cap = max(20, min(int(max_lines or MAX_DIFF_LINES_DEFAULT), MAX_DIFF_LINES_HARD))
    want_key = _canon_path(file_path) if file_path else None

    entries_copy: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    with _CHECKPOINT_LOCK:
        cp = next((c for c in _CHECKPOINTS if c["id"] == cid), None)
        if cp is None:
            return 404, {"ok": False, "error": "not_found", "message": "未找到该变更快照（可能已超出缓存或服务已重启）"}
        meta = {
            "id": cp["id"],
            "session_id": cp["session_id"],
            "time_str": datetime.fromtimestamp(float(cp["updated_at"])).strftime("%H:%M:%S"),
            "rolled_back": bool(cp["rolled_back"]),
            "tools": list(cp["tools"]),
        }
        for k, entry in cp["files"].items():
            if want_key and k != want_key:
                continue
            entries_copy.append(dict(entry))

    if want_key and not entries_copy:
        return 404, {"ok": False, "error": "file_not_found", "message": "该快照中不包含指定文件"}

    # Distribute line budget across files so total response stays bounded
    per_file_cap = max(40, cap // max(1, len(entries_copy)))
    diffs = [_compute_entry_diff(e, per_file_cap) for e in entries_copy]
    return 200, {"ok": True, **meta, "files": diffs}


def rollback_checkpoint(
    checkpoint_id: str,
    *,
    force: bool = False,
    get_file_lock: Callable[[Path], Any],
    atomic_write_bytes: Callable[[Path, bytes], None],
    find_symlink_in_path: Callable[[Path], Path | None],
    resolve_path: Callable[[str], Path],
    is_protected_write_path: Callable[[Path], bool],
    is_protected_secret_file: Callable[[Path], bool],
) -> tuple[int, dict[str, Any]]:
    """Atomically roll back all files in a turn checkpoint with conflict & symlink guards."""
    cid = (checkpoint_id or "").strip()
    if not cid:
        return 400, {"ok": False, "error": "invalid_checkpoint_id", "message": "缺少 checkpoint_id"}

    with _CHECKPOINT_LOCK:
        cp = next((c for c in _CHECKPOINTS if c["id"] == cid), None)
        if cp is None:
            return 404, {"ok": False, "error": "not_found", "message": "未找到该变更快照（可能已超出缓存或服务已重启）。"}
        if cp["rolled_back"]:
            return 409, {"ok": False, "error": "already_rolled_back", "message": "这组改动已经回滚过了。"}
        if cid in _IN_PROGRESS_ROLLBACKS:
            return 409, {"ok": False, "error": "in_progress", "message": "这组改动正在回滚中，请稍候。"}
        if not _can_rollback_cp(cp):
            return 409, {"ok": False, "error": "incomplete_snapshot", "message": "部分文件超出快照体积上限，无法整组回滚。"}
        _IN_PROGRESS_ROLLBACKS.add(cid)
        file_items = sorted(
            [(k, dict(v)) for k, v in cp["files"].items()],
            key=lambda kv: kv[0],
        )

    committed = False
    try:
        with ExitStack() as stack:
            resolved_targets: list[tuple[dict[str, Any], Path, bytes | None, bool]] = []
            for _k, entry in file_items:
                raw_target = Path(str(entry["path"]))
                stack.enter_context(get_file_lock(raw_target))

            # Phase 1: Validate every file under lock before mutating anything
            conflicts: list[str] = []
            for _k, entry in file_items:
                raw_target = Path(str(entry["path"]))
                bad_link = find_symlink_in_path(raw_target)
                if bad_link is not None:
                    return 409, {
                        "ok": False,
                        "error": "symlink_blocked",
                        "message": f"目标路径或祖先目录包含符号链接（{bad_link}），已拒绝整组回滚。",
                    }
                if raw_target.exists() and raw_target.is_dir():
                    return 409, {
                        "ok": False,
                        "error": "is_directory",
                        "message": f"目标路径当前是目录而非文件（{raw_target}），无法回滚。",
                    }
                try:
                    target = resolve_path(str(raw_target))
                except (ValueError, PermissionError, OSError) as exc:
                    return 403, {
                        "ok": False,
                        "error": "forbidden",
                        "message": f"安全拦截：目标路径解析被拒绝 {raw_target}：{exc}",
                    }
                if is_protected_write_path(target) or is_protected_secret_file(target):
                    return 403, {
                        "ok": False,
                        "error": "forbidden",
                        "message": f"安全拦截：禁止回滚受保护路径 {target}",
                    }
                expected_sha = str(entry.get("after_sha256") or "")
                cur_existed = target.is_file()
                cur_bytes: bytes | None = None
                if cur_existed:
                    try:
                        cur_bytes = target.read_bytes()
                    except OSError as exc:
                        return 500, {"ok": False, "error": "read_failed", "message": f"读取当前文件失败 {target}：{exc}"}
                    cur_sha = hashlib.sha256(cur_bytes).hexdigest()
                    if not force and (not expected_sha or cur_sha != expected_sha):
                        conflicts.append(entry["name"])
                else:
                    if not force:
                        conflicts.append(f"{entry['name']}（已不存在）")

                if entry["before_existed"] and not isinstance(entry.get("before_bytes"), (bytes, bytearray)):
                    return 500, {"ok": False, "error": "missing_snapshot", "message": f"文件 {entry['name']} 快照缺失，无法恢复。"}
                resolved_targets.append((entry, target, cur_bytes, cur_existed))

            if conflicts:
                return 409, {
                    "ok": False,
                    "conflict": True,
                    "conflicts": conflicts,
                    "message": f"以下文件在此次改动后又被修改过：{', '.join(conflicts)}。强制回滚会覆盖后续改动。",
                }

            # Phase 2: Apply rollback with best-effort recovery if an I/O error occurs mid-way
            applied: list[tuple[Path, bytes | None, bool]] = []
            restored_cnt = 0
            deleted_cnt = 0
            for entry, target, cur_bytes, cur_existed in resolved_targets:
                try:
                    if entry["before_existed"]:
                        atomic_write_bytes(target, bytes(entry["before_bytes"]))
                        restored_cnt += 1
                    else:
                        target.unlink(missing_ok=True)
                        deleted_cnt += 1
                    applied.append((target, cur_bytes, cur_existed))
                except OSError as exc:
                    # Best-effort undo of already-applied files
                    recovery_failed: list[str] = []
                    for prev_target, prev_cur_bytes, prev_cur_existed in reversed(applied):
                        try:
                            if prev_cur_existed and prev_cur_bytes is not None:
                                atomic_write_bytes(prev_target, prev_cur_bytes)
                            elif not prev_cur_existed:
                                prev_target.unlink(missing_ok=True)
                        except OSError as rec_exc:
                            recovery_failed.append(f"{prev_target}: {rec_exc}")
                    resp_body: dict[str, Any] = {
                        "ok": False,
                        "error": "write_failed",
                        "message": f"回滚写入 {target} 失败：{exc}",
                    }
                    if recovery_failed:
                        resp_body["recovery_failed"] = recovery_failed
                        resp_body["message"] += f"；部分已回滚文件恢复失败：{'; '.join(recovery_failed)}"
                    return 500, resp_body

            with _CHECKPOINT_LOCK:
                cp = next((c for c in _CHECKPOINTS if c["id"] == cid), None)
                if cp is not None:
                    cp["rolled_back"] = True
                    cp["rolled_back_at"] = time.time()
                _IN_PROGRESS_ROLLBACKS.discard(cid)
            committed = True

        parts = []
        if restored_cnt:
            parts.append(f"恢复 {restored_cnt} 个文件")
        if deleted_cnt:
            parts.append(f"删除 {deleted_cnt} 个新建文件")
        msg = f"已整组回滚 {cid}（{'，'.join(parts) or '无变更'}）"
        return 200, {
            "ok": True,
            "checkpoint_id": cid,
            "restored": restored_cnt,
            "deleted": deleted_cnt,
            "message": msg,
        }
    finally:
        if not committed:
            with _CHECKPOINT_LOCK:
                _IN_PROGRESS_ROLLBACKS.discard(cid)


# ── Async Mid-Turn Steering Notes（「盘中便签」） ─────────────────────────────

def add_steering_note(text: str, session_id: str = "all") -> tuple[int, dict[str, Any]]:
    """Queue a short mid-turn steering note to be piggybacked once on the next tool call."""
    global _STEERING_SEQ
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return 400, {"ok": False, "error": "empty_note", "message": "便签内容不能为空。"}
    if len(cleaned) > MAX_STEERING_NOTE_CHARS:
        cleaned = cleaned[:MAX_STEERING_NOTE_CHARS]
    safe_text = redact_secrets(cleaned)
    sid = (session_id or "all").strip() or "all"
    now = time.time()

    with _STEERING_LOCK:
        if len(_STEERING_QUEUE) >= MAX_STEERING_NOTES:
            return 429, {
                "ok": False,
                "error": "queue_full",
                "message": f"待投递便签已达上限（{MAX_STEERING_NOTES} 条），请先等 Agent 读取或删掉旧便签。",
            }
        _STEERING_SEQ += 1
        note = {
            "id": f"note-{_STEERING_SEQ}",
            "text": safe_text,
            "session_id": sid,
            "created_at": now,
            "time_str": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
            "status": "pending",
        }
        _STEERING_QUEUE.append(note)
        return 200, {"ok": True, "note": dict(note)}


def delete_steering_note(note_id: str) -> tuple[int, dict[str, Any]]:
    """Cancel a pending unread steering note before the agent consumes it."""
    nid = (note_id or "").strip()
    if not nid:
        return 400, {"ok": False, "error": "invalid_note_id", "message": "缺少 note_id"}
    with _STEERING_LOCK:
        for idx, item in enumerate(_STEERING_QUEUE):
            if item["id"] == nid:
                _STEERING_QUEUE.pop(idx)
                return 200, {"ok": True, "deleted": nid}
    return 404, {"ok": False, "error": "not_found", "message": "未找到该待投递便签（可能已被 Agent 读取）。"}


def list_steering_notes(session_id: str = "all") -> dict[str, Any]:
    """Return pending and recently delivered steering notes for /activity UI."""
    want_sid = (session_id or "all").strip()
    with _STEERING_LOCK:
        pending = [
            dict(n)
            for n in _STEERING_QUEUE
            if want_sid == "all" or n["session_id"] in ("all", want_sid)
        ]
        delivered = [
            dict(n)
            for n in reversed(_STEERING_DELIVERED)
            if want_sid == "all" or n["session_id"] in ("all", want_sid)
        ][:5]
    return {"pending": pending, "delivered": delivered}


def consume_steering_notes(session_id: str = "") -> str:
    """Pop unread steering notes for this session and return a compact one-line notice (or '' when empty)."""
    req_sid = (session_id or "default").strip() or "default"
    matched: list[dict[str, Any]] = []
    now = time.time()

    with _STEERING_LOCK:
        if not _STEERING_QUEUE:
            return ""
        remaining: list[dict[str, Any]] = []
        for note in _STEERING_QUEUE:
            note_sid = note["session_id"]
            if note_sid == "all" or note_sid == req_sid:
                delivered_note = dict(note)
                delivered_note["status"] = "delivered"
                delivered_note["delivered_at"] = now
                delivered_note["delivered_time_str"] = datetime.fromtimestamp(now).strftime("%H:%M:%S")
                _STEERING_DELIVERED.append(delivered_note)
                matched.append(delivered_note)
            else:
                remaining.append(note)
        if not matched:
            return ""
        _STEERING_QUEUE[:] = remaining

    joined = " | ".join(m["text"] for m in matched)
    return f"\n\n[用户盘中便签（阅后即焚，请优先遵循）] {joined}"
