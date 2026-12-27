"""Multi-account session handoff store (`session_handoff`).

Persists structured cross-account / cross-window resume snapshots in
`~/.gemini-local-mcp/session_handoff.json` (plus optional project
`ACTIVE_SESSIONS.md`) so a fresh Gemini account or browser tab can pick up the
exact task state, Git branch/commit, modified files, and Swarm snapshot in one
tool call.
"""

from __future__ import annotations

import json
import os
import subprocess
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
_HANDOFF_NAMESPACE = "session_handoff"
_HANDOFF_STORE_KEY = "store"

_HANDOFF_LOCK = threading.Lock()
_HANDOFF_DB_CACHE_LOCK = threading.Lock()
_HANDOFF_DB_CACHE: tuple[Path, Any] | None = None
_HANDOFF_MIGRATED_SOURCES: set[tuple[Path, tuple[int, int] | None, Path]] = set()


def _read_json_nofollow(path: Path) -> Any:
    if os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                fd = -1
                return json.load(f)
        finally:
            if fd >= 0:
                os.close(fd)
    return json.loads(path.read_text(encoding="utf-8"))


def _get_handoff_db():
    global _HANDOFF_DB_CACHE
    from mcp_server.state_db import StateDB

    if STATE_DIR.is_symlink() or HANDOFF_FILE.is_symlink():
        raise RuntimeError("安全拦截：交接状态目录或文件不能为符号链接。")
    db_path = STATE_DIR / "state.db"
    with _HANDOFF_DB_CACHE_LOCK:
        if _HANDOFF_DB_CACHE is not None and _HANDOFF_DB_CACHE[0] == db_path:
            db = _HANDOFF_DB_CACHE[1]
        else:
            db = StateDB(db_path)
            _HANDOFF_DB_CACHE = (db_path, db)
        cur_ino = db.current_inode()
        mig_key = (db_path, cur_ino, HANDOFF_FILE)
        should_check_mig = (cur_ino is None) or (mig_key not in _HANDOFF_MIGRATED_SOURCES)
    if should_check_mig and HANDOFF_FILE.is_file() and not HANDOFF_FILE.is_symlink():
        def _loader(p: Path) -> dict[str, tuple[Any, float | None]]:
            raw = _read_json_nofollow(p)
            if isinstance(raw, dict) and isinstance(raw.get("projects"), dict):
                return {_HANDOFF_STORE_KEY: (raw, None)}
            return {}
        migrated = db.migrate_json_once(_HANDOFF_NAMESPACE, HANDOFF_FILE, _loader)
        if migrated or db.get("_meta", f"migrated:{_HANDOFF_NAMESPACE}") is not None:
            new_ino = db.current_inode()
            if new_ino is not None:
                with _HANDOFF_DB_CACHE_LOCK:
                    _HANDOFF_MIGRATED_SOURCES.add((db_path, new_ino, HANDOFF_FILE))
    return db


@contextmanager
def _handoff_file_lock() -> Iterator[None]:
    """Thread lock around SQLite WAL handoff transactions (multi-process safety handled by SQLite WAL)."""
    with _HANDOFF_LOCK:
        if STATE_DIR.is_symlink() or HANDOFF_LOCK_FILE.is_symlink():
            raise RuntimeError("安全拦截：状态目录或锁文件不能为符号链接。")
        yield


def _read_handoff_store_unlocked() -> dict[str, Any]:
    if STATE_DIR.is_symlink() or HANDOFF_FILE.is_symlink():
        return {"projects": {}, "latest_project": ""}
    try:
        data = _get_handoff_db().get(_HANDOFF_NAMESPACE, _HANDOFF_STORE_KEY)
        if isinstance(data, dict) and isinstance(data.get("projects"), dict):
            return data
    except Exception:
        pass
    return {"projects": {}, "latest_project": ""}


def _write_handoff_store_unlocked(data: dict[str, Any]) -> None:
    _get_handoff_db().set(_HANDOFF_NAMESPACE, _HANDOFF_STORE_KEY, data)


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

    def _apply_save(cur: Any) -> dict[str, Any]:
        store = cur if isinstance(cur, dict) and isinstance(cur.get("projects"), dict) else {"projects": {}, "latest_project": ""}
        store["projects"][proj_key] = entry
        store["latest_project"] = proj_key
        return store

    with _handoff_file_lock():
        _get_handoff_db().update(
            _HANDOFF_NAMESPACE,
            _HANDOFF_STORE_KEY,
            _apply_save,
            default={"projects": {}, "latest_project": ""},
        )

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
    result_msg = f"未找到项目 `{target}` 的接力快照，无需清理。"

    def _apply_clear(cur: Any) -> dict[str, Any]:
        nonlocal result_msg
        store = cur if isinstance(cur, dict) and isinstance(cur.get("projects"), dict) else {"projects": {}, "latest_project": ""}
        projects = store.get("projects") or {}
        if not target or target.lower() == "all":
            count = len(projects)
            store["projects"] = {}
            store["latest_project"] = ""
            result_msg = f"已清空全部 {count} 条跨账号接力快照。"
            return store
        matched_key = target if target in projects else ""
        if not matched_key:
            t_low = target.lower()
            ci_matches = [k for k in projects if str(k).lower() == t_low]
            if len(ci_matches) == 1:
                matched_key = ci_matches[0]
        if matched_key:
            projects.pop(matched_key, None)
            if store.get("latest_project") == matched_key:
                store["latest_project"] = next(iter(projects.keys()), "")
            result_msg = f"已清空项目 `{matched_key}` 的接力快照。"
        return store

    with _handoff_file_lock():
        _get_handoff_db().update(
            _HANDOFF_NAMESPACE,
            _HANDOFF_STORE_KEY,
            _apply_clear,
            default={"projects": {}, "latest_project": ""},
        )
    return result_msg
