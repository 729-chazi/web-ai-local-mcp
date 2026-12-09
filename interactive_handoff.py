"""Interactive local user-question queue and multi-account session handoff store.

Provides:
1. Local Agent Question Queue (`ask_user_question`): renders real-time interactive
   question cards on `/activity` with multiple-choice options and free-text input,
   optional macOS desktop notification, and thread-safe blocking wait until answered.
2. Multi-Account Session Handoff (`session_handoff`): persists structured cross-account /
   cross-window resume snapshots in `~/.gemini-local-mcp/session_handoff.json` (plus
   optional project `ACTIVE_SESSIONS.md`) so a fresh Gemini account or browser tab can
   pick up the exact task state, Git branch/commit, modified files, and Swarm snapshot
   in one tool call.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from safety import is_protected_write_path
from secrets_guard import is_protected_secret_file, redact_secrets

STATE_DIR = Path.home() / ".gemini-local-mcp"
HANDOFF_FILE = STATE_DIR / "session_handoff.json"
HANDOFF_LOCK_FILE = STATE_DIR / ".session_handoff.lock"

_QUESTION_LOCK = threading.Lock()
_PENDING_QUESTIONS: dict[str, dict[str, Any]] = {}
_MAX_PENDING_QUESTIONS = 5

_HANDOFF_LOCK = threading.Lock()


@contextmanager
def _handoff_file_lock() -> Iterator[None]:
    """Thread + cross-process flock guard for session_handoff.json."""
    with _HANDOFF_LOCK:
        if STATE_DIR.is_symlink():
            raise RuntimeError("安全拦截：状态目录不能为符号链接。")
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(STATE_DIR, 0o700)
        if HANDOFF_LOCK_FILE.is_symlink():
            raise RuntimeError("安全拦截：锁文件不能为符号链接。")
        fd = os.open(HANDOFF_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _send_macos_notification(title: str, body: str) -> None:
    """Fire a best-effort non-blocking macOS notification without shell/AppleScript injection."""
    if sys.platform != "darwin":
        return
    script = (
        "on run argv\n"
        "  display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run\n"
    )
    try:
        subprocess.Popen(
            ["osascript", "-e", script, title[:80], body[:180]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def create_pending_question(
    *,
    question: str,
    context: str = "",
    options: list[str] | None = None,
    multi_select: bool = False,
    allow_free_text: bool = True,
    timeout_seconds: int = 45,
    session_id: str = "",
    notify: bool = True,
) -> tuple[str, threading.Event, int]:
    """Register a pending interactive question for `/activity` and return (qid, event, timeout)."""
    q_text = redact_secrets(str(question or "").strip())
    if not q_text:
        raise ValueError("question 不能为空。")
    ctx_text = redact_secrets(str(context or "").strip())[:1500]

    clean_opts: list[str] = []
    if isinstance(options, list):
        for opt in options[:8]:
            s = redact_secrets(str(opt or "").strip())
            if s and s not in clean_opts:
                clean_opts.append(s[:160])

    effective_allow_free = bool(allow_free_text) or len(clean_opts) == 0
    clamped_timeout = max(10, min(int(timeout_seconds), 300))
    now_mono = time.monotonic()
    now_wall = time.time()
    qid = secrets.token_hex(6)
    ev = threading.Event()

    entry = {
        "id": qid,
        "question": q_text[:400],
        "context": ctx_text,
        "options": clean_opts,
        "multi_select": bool(multi_select) and len(clean_opts) > 1,
        "allow_free_text": effective_allow_free,
        "session_id": str(session_id or ""),
        "created_at": now_wall,
        "expires_at": now_wall + clamped_timeout,
        "deadline_mono": now_mono + clamped_timeout,
        "event": ev,
        "status": "pending",
        "selected": [],
        "free_text": "",
    }
    with _QUESTION_LOCK:
        # 清理已过期遗留项并严格限制并发待答提问上限
        if len(_PENDING_QUESTIONS) >= _MAX_PENDING_QUESTIONS:
            expired = [k for k, v in _PENDING_QUESTIONS.items() if v["deadline_mono"] <= now_mono]
            for k in expired:
                _PENDING_QUESTIONS.pop(k, None)
        if len(_PENDING_QUESTIONS) >= _MAX_PENDING_QUESTIONS:
            raise RuntimeError(
                f"当前待回复的本地提问数量已达上限（{_MAX_PENDING_QUESTIONS}），请先在 /activity 处理现有提问。"
            )
        _PENDING_QUESTIONS[qid] = entry

    if notify:
        _send_macos_notification("Web AI Local MCP 需要你确认", q_text[:120])
    return qid, ev, clamped_timeout


def list_pending_questions() -> list[dict[str, Any]]:
    """Return JSON-serializable summary of pending interactive questions for `/activity/events`."""
    now = time.monotonic()
    out: list[dict[str, Any]] = []
    with _QUESTION_LOCK:
        for qid, q in list(_PENDING_QUESTIONS.items()):
            rem = max(0, int(round(q["deadline_mono"] - now)))
            if q["status"] != "pending" or rem <= 0:
                continue
            out.append(
                {
                    "id": qid,
                    "question": q["question"],
                    "context": q["context"],
                    "options": list(q["options"]),
                    "multi_select": bool(q["multi_select"]),
                    "allow_free_text": bool(q["allow_free_text"]),
                    "session_id": q["session_id"],
                    "remaining_seconds": rem,
                    "expires_at": q["expires_at"],
                    "created_at": q["created_at"],
                }
            )
    out.sort(key=lambda item: item["created_at"])
    return out


def submit_question_answer(
    qid: str,
    *,
    selected: list[str] | None = None,
    free_text: str = "",
    cancelled: bool = False,
) -> tuple[bool, str]:
    """Resolve a pending question from `/activity` UI and wake the waiting MCP tool."""
    clean_id = str(qid or "").strip()
    if not clean_id:
        return False, "缺少 question_id"
    with _QUESTION_LOCK:
        entry = _PENDING_QUESTIONS.get(clean_id)
        if not entry:
            return False, "该提问已过期或已处理"
        if entry["status"] != "pending":
            return False, "该提问已完成回复"

        if cancelled:
            entry["status"] = "cancelled"
            entry["selected"] = []
            entry["free_text"] = ""
            entry["event"].set()
            return True, "已取消本次提问"

        allowed_opts = set(entry["options"])
        chosen: list[str] = []
        if isinstance(selected, list):
            for s in selected:
                val = str(s or "").strip()
                if val and (not allowed_opts or val in allowed_opts) and val not in chosen:
                    chosen.append(val)
        if not entry["multi_select"] and len(chosen) > 1:
            chosen = chosen[:1]

        txt = redact_secrets(str(free_text or "").strip())[:2000]
        if not chosen and not txt:
            return False, "请至少选择一个选项或输入回复内容"

        entry["status"] = "answered"
        entry["selected"] = chosen
        entry["free_text"] = txt
        entry["event"].set()
        return True, "回复已提交给本地代理"


def wait_for_question_answer(qid: str, ev: threading.Event, timeout_seconds: int) -> dict[str, Any]:
    """Block in worker thread until the user answers in `/activity` or timeout expires."""
    try:
        signaled = ev.wait(timeout=timeout_seconds)
        with _QUESTION_LOCK:
            entry = _PENDING_QUESTIONS.pop(qid, None)
        if not entry:
            return {"status": "timeout", "selected": [], "free_text": ""}
        if not signaled or entry["status"] == "pending":
            return {"status": "timeout", "selected": [], "free_text": ""}
        return {
            "status": entry["status"],
            "selected": list(entry.get("selected") or []),
            "free_text": str(entry.get("free_text") or ""),
        }
    finally:
        with _QUESTION_LOCK:
            _PENDING_QUESTIONS.pop(qid, None)


def _read_handoff_store_unlocked() -> dict[str, Any]:
    if HANDOFF_FILE.is_symlink() or not HANDOFF_FILE.is_file():
        return {"projects": {}, "latest_project": ""}
    try:
        data = json.loads(HANDOFF_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("projects"), dict):
            return data
    except Exception:
        pass
    return {"projects": {}, "latest_project": ""}


def _write_handoff_store_unlocked(data: dict[str, Any]) -> None:
    if STATE_DIR.is_symlink() or HANDOFF_FILE.is_symlink():
        raise RuntimeError("安全拦截：交接状态目录或文件不能为符号链接。")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    tmp_path = HANDOFF_FILE.with_name(
        f".session_handoff.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, HANDOFF_FILE)
        os.chmod(HANDOFF_FILE, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _detect_git_state(project_path: str) -> dict[str, str]:
    p = Path(os.path.expanduser(project_path)).resolve() if project_path else None
    if not p or not p.is_dir():
        return {}
    git_dir = p / ".git"
    if not git_dir.exists():
        return {}
    try:
        if hasattr(os, "getuid") and git_dir.stat().st_uid != os.getuid():
            return {}
    except OSError:
        return {}
    out: dict[str, str] = {}
    safe_git_prefix = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "diff.external=",
        "-C",
        str(p),
    ]
    try:
        br = subprocess.run(
            [*safe_git_prefix, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if br.returncode == 0 and br.stdout.strip():
            out["branch"] = br.stdout.strip()
        head = subprocess.run(
            [*safe_git_prefix, "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if head.returncode == 0 and head.stdout.strip():
            out["commit"] = head.stdout.strip()
        st = subprocess.run(
            [*safe_git_prefix, "status", "-s"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if st.returncode == 0:
            dirty = [ln.strip() for ln in st.stdout.splitlines() if ln.strip()][:25]
            if dirty:
                out["dirty_files"] = ", ".join(dirty)
    except Exception:
        pass
    return out


def _format_handoff_markdown(entry: dict[str, Any]) -> str:
    lines = [
        f"# 跨账号会话接力快照：{entry.get('project') or '默认项目'}",
        f"- 更新时间：{entry.get('updated_at_iso') or ''}",
    ]
    if entry.get("project_path"):
        lines.append(f"- 项目目录：`{entry['project_path']}`")
    if entry.get("account_hint"):
        lines.append(f"- 账号交接备注：{entry['account_hint']}")
    git_info = entry.get("git") or {}
    if git_info.get("branch"):
        lines.append(f"- Git 状态：分支 `{git_info['branch']}`，提交 `{git_info.get('commit', '')}`")
    if git_info.get("dirty_files"):
        lines.append(f"- 未提交改动：{git_info['dirty_files']}")
    if entry.get("goal"):
        lines.append(f"\n## 当前目标\n{entry['goal']}")
    if entry.get("summary"):
        lines.append(f"\n## 当前进度摘要\n{entry['summary']}")
    completed = entry.get("completed") or []
    if completed:
        lines.append("\n## 已完成")
        for item in completed:
            lines.append(f"- [x] {item}")
    pending = entry.get("pending") or []
    if pending:
        lines.append("\n## 待完成")
        for item in pending:
            lines.append(f"- [ ] {item}")
    if entry.get("next_step"):
        lines.append(f"\n## 接棒后第一步\n{entry['next_step']}")
    mod_files = entry.get("modified_files") or []
    if mod_files:
        lines.append("\n## 关键改动文件")
        for fp in mod_files:
            lines.append(f"- `{fp}`")
    swarm = entry.get("swarm_summary") or {}
    if swarm.get("goal") or swarm.get("tasks"):
        lines.append(f"\n## Swarm 协作板快照\n- 目标：{swarm.get('goal') or '无'}")
        for t in (swarm.get("tasks") or [])[:12]:
            lines.append(f"- [{t.get('status', 'pending')}] {t.get('id', '')} {t.get('title', '')}：{t.get('note', '')}")
    return "\n".join(lines).strip() + "\n"


def save_session_handoff(
    *,
    project: str,
    goal: str = "",
    summary: str = "",
    completed: list[str] | None = None,
    pending: list[str] | None = None,
    next_step: str = "",
    modified_files: list[str] | None = None,
    project_path: str = "",
    account_hint: str = "",
    swarm_snapshot: dict[str, Any] | None = None,
    write_markdown: bool = False,
) -> tuple[dict[str, Any], str]:
    """Save a structured multi-account handoff snapshot and optionally export ACTIVE_SESSIONS.md."""
    proj_key = redact_secrets(str(project or "").strip())[:100]
    if not proj_key:
        if project_path:
            proj_key = Path(os.path.expanduser(project_path)).resolve().name
        else:
            proj_key = "default"

    norm_path = str(Path(os.path.expanduser(project_path)).resolve()) if project_path else ""
    git_info = _detect_git_state(norm_path) if norm_path else {}

    swarm_compact: dict[str, Any] = {}
    if isinstance(swarm_snapshot, dict) and (swarm_snapshot.get("goal") or swarm_snapshot.get("tasks")):
        swarm_compact = {
            "goal": redact_secrets(str(swarm_snapshot.get("goal") or ""))[:200],
            "tasks": [
                {
                    "id": str(t.get("id") or ""),
                    "title": redact_secrets(str(t.get("title") or ""))[:120],
                    "status": str(t.get("status") or ""),
                    "note": redact_secrets(str(t.get("note") or ""))[:160],
                }
                for t in (swarm_snapshot.get("tasks") or [])[:12]
                if isinstance(t, dict)
            ],
        }

    entry = {
        "project": proj_key,
        "project_path": norm_path,
        "goal": redact_secrets(str(goal or "").strip())[:800],
        "summary": redact_secrets(str(summary or "").strip())[:3000],
        "completed": [redact_secrets(str(x).strip())[:240] for x in (completed or []) if str(x).strip()][:30],
        "pending": [redact_secrets(str(x).strip())[:240] for x in (pending or []) if str(x).strip()][:30],
        "next_step": redact_secrets(str(next_step or "").strip())[:600],
        "modified_files": [redact_secrets(str(x).strip())[:300] for x in (modified_files or []) if str(x).strip()][:40],
        "account_hint": redact_secrets(str(account_hint or "").strip())[:200],
        "git": git_info,
        "swarm_summary": swarm_compact,
        "updated_at": time.time(),
        "updated_at_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    with _handoff_file_lock():
        store = _read_handoff_store_unlocked()
        store["projects"][proj_key] = entry
        store["latest_project"] = proj_key
        _write_handoff_store_unlocked(store)

    md_path_str = ""
    if write_markdown and project_path:
        expanded_raw = os.path.abspath(os.path.expanduser(project_path))
        raw_proj = Path(expanded_raw)
        if raw_proj.is_dir():
            proj_dir = raw_proj.resolve()
            # 拒绝路径链中任意父级/自身符号链接逃逸
            has_symlink_component = str(proj_dir) != expanded_raw
            md_target = proj_dir / "ACTIVE_SESSIONS.md"
            if (
                not has_symlink_component
                and not is_protected_write_path(proj_dir)
                and not is_protected_write_path(md_target)
                and not is_protected_secret_file(md_target)
                and not md_target.is_symlink()
            ):
                tmp_md = proj_dir / f".ACTIVE_SESSIONS.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
                fd = os.open(tmp_md, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(_format_handoff_markdown(entry))
                    os.replace(tmp_md, md_target)
                    md_path_str = str(md_target)
                except Exception:
                    try:
                        tmp_md.unlink(missing_ok=True)
                    except Exception:
                        pass
                    raise

    return entry, md_path_str


def load_session_handoff(project: str = "") -> tuple[dict[str, Any] | None, str]:
    """Load the latest or project-specific handoff snapshot formatted as Markdown."""
    with _handoff_file_lock():
        store = _read_handoff_store_unlocked()
    projects = store.get("projects") or {}
    if not projects:
        return None, "当前没有已保存的跨账号接力快照。"

    target = str(project or "").strip()
    if target:
        entry = projects.get(target)
        if not entry:
            # 允许不区分大小写匹配
            for k, v in projects.items():
                if k.lower() == target.lower():
                    entry = v
                    break
        if not entry:
            avail = "、".join(sorted(projects.keys()))
            return None, f"未找到项目 `{target}` 的接力快照。当前可用项目：{avail}"
        return entry, _format_handoff_markdown(entry)

    latest_key = str(store.get("latest_project") or "")
    entry = projects.get(latest_key)
    if not entry:
        entry = max(projects.values(), key=lambda x: float(x.get("updated_at") or 0))
    return entry, _format_handoff_markdown(entry)


def list_session_handoffs() -> list[dict[str, Any]]:
    with _handoff_file_lock():
        store = _read_handoff_store_unlocked()
    projects = store.get("projects") or {}
    items = sorted(projects.values(), key=lambda x: float(x.get("updated_at") or 0), reverse=True)
    return [
        {
            "project": it.get("project", ""),
            "updated_at_iso": it.get("updated_at_iso", ""),
            "goal": str(it.get("goal") or "")[:120],
            "next_step": str(it.get("next_step") or "")[:120],
            "account_hint": it.get("account_hint", ""),
        }
        for it in items
    ]


def clear_session_handoff(project: str = "") -> str:
    target = str(project or "").strip()
    with _handoff_file_lock():
        store = _read_handoff_store_unlocked()
        projects = store.get("projects") or {}
        if not target or target.lower() == "all":
            count = len(projects)
            store["projects"] = {}
            store["latest_project"] = ""
            _write_handoff_store_unlocked(store)
            return f"已清空全部 {count} 条跨账号接力快照。"
        if target in projects:
            projects.pop(target, None)
            if store.get("latest_project") == target:
                store["latest_project"] = next(iter(projects.keys()), "")
            _write_handoff_store_unlocked(store)
            return f"已清空项目 `{target}` 的接力快照。"
    return f"未找到项目 `{target}` 的接力快照，无需清理。"
