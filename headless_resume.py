"""Optional Headless Chrome Background Auto-Resume Daemon manager.

Receives background-tab resume triggers from the Tampermonkey userscript when Chrome
freezes inactive tab rendering, and delegates the actual `@Web AI Local MCP 继续`
submission to a managed headless Chrome CDP worker (`scripts/headless-resume-worker.mjs`)
with `Emulation.setFocusEmulationEnabled(true)` and isolated profiles under
`~/.gemini-local-mcp/watcher-profiles/<account_id>`.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import select
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from secrets_guard import redact_secrets

_GEMINI_URL_RE = re.compile(r"^https://gemini\.google\.com/(?:u/\d+/)?app/[A-Za-z0-9_-]+(?:[?#].*)?$")
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_WORKER_SCRIPT = Path(__file__).resolve().parent / "scripts" / "headless-resume-worker.mjs"
_MAX_WATCHED_SESSIONS = 20
_MAX_RECENT_EVENTS = 30
_COOLDOWN_SECONDS = 15.0
_IN_FLIGHT_STALE_SECONDS = 65.0
_WORKER_RPC_TIMEOUT_SECONDS = 55.0

_LOCK = threading.Lock()
_ENABLED = False
_DEFAULT_ACCOUNT_ID = "acct-1"
_WORKER_PROC: subprocess.Popen[str] | None = None
_WORKER_IO_LOCK = threading.Lock()
_WATCHED_SESSIONS: dict[str, dict[str, Any]] = {}
_RECENT_EVENTS: deque[dict[str, Any]] = deque(maxlen=_MAX_RECENT_EVENTS)
_LAST_ERROR = ""
_TOTAL_RESUMED = 0


def _validate_gemini_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not _GEMINI_URL_RE.match(cleaned):
        raise ValueError("仅支持 https://gemini.google.com/app/... 会话链接")
    return cleaned.split("#", 1)[0]


def _validate_account_id(account_id: str) -> str:
    cleaned = str(account_id or "").strip() or _DEFAULT_ACCOUNT_ID
    if not _ACCOUNT_ID_RE.match(cleaned):
        raise ValueError(f"无效的账号 ID：{cleaned}")
    return cleaned


def _record_event(kind: str, url: str, message: str, account_id: str = "") -> None:
    _RECENT_EVENTS.appendleft(
        {
            "ts": int(time.time()),
            "kind": kind,
            "url": url,
            "account_id": account_id,
            "message": redact_secrets(message)[:200],
        }
    )


def _terminate_worker_proc(proc: subprocess.Popen[str] | None, *, io_lock_held: bool = False) -> None:
    """Safely shut down a specific worker process without interleaving stdin JSON."""
    if proc is None or proc.poll() is not None:
        return
    # Only write graceful shutdown JSON when we can serialize stdin access;
    # otherwise go straight to SIGTERM so we never corrupt an in-flight JSON line.
    acquired = False
    if not io_lock_held:
        acquired = _WORKER_IO_LOCK.acquire(blocking=False)
    try:
        if io_lock_held or acquired:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.write(json.dumps({"id": "stop", "cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
            except Exception:
                pass
    finally:
        if acquired:
            _WORKER_IO_LOCK.release()
    try:
        proc.wait(timeout=3)
        return
    except Exception:
        pass
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=3)
        return
    except Exception:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=1)
    except Exception:
        pass


def _detach_worker_locked(expected_proc: subprocess.Popen[str] | None = None) -> subprocess.Popen[str] | None:
    """Detach and return the active worker proc if it matches expected_proc (or unconditionally if None)."""
    global _WORKER_PROC
    if expected_proc is not None and _WORKER_PROC is not expected_proc:
        return None
    proc = _WORKER_PROC
    _WORKER_PROC = None
    return proc


def _ensure_worker_locked() -> subprocess.Popen[str]:
    global _WORKER_PROC
    if _WORKER_PROC is not None and _WORKER_PROC.poll() is None:
        return _WORKER_PROC
    if not _WORKER_SCRIPT.is_file():
        raise RuntimeError(f"未找到无头续接工作脚本：{_WORKER_SCRIPT}")
    _WORKER_PROC = subprocess.Popen(
        ["node", str(_WORKER_SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    return _WORKER_PROC


def _readline_with_timeout(proc: subprocess.Popen[str], timeout_s: float) -> str:
    """Read a single JSON response line from worker stdout with a strict wall-clock timeout."""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    buf = bytearray()
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"无头续接超时（超过 {int(timeout_s)} 秒未响应）")
        ready, _, _ = select.select([fd], [], [], min(remaining, 1.0))
        if not ready:
            if proc.poll() is not None:
                break
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        nl_idx = chunk.find(b"\n")
        if nl_idx != -1:
            buf.extend(chunk[: nl_idx + 1])
            break
        buf.extend(chunk)
        if len(buf) > 256 * 1024:
            raise RuntimeError("无头续接工作进程返回数据过大")
    return buf.decode("utf-8", errors="replace")


def _cleanup_on_exit() -> None:
    with _LOCK:
        proc = _detach_worker_locked()
    _terminate_worker_proc(proc)


atexit.register(_cleanup_on_exit)


def toggle_watcher(enabled: bool, default_account_id: str | None = None) -> dict[str, Any]:
    global _ENABLED, _DEFAULT_ACCOUNT_ID, _LAST_ERROR
    proc_to_stop: subprocess.Popen[str] | None = None
    with _LOCK:
        if default_account_id is not None and str(default_account_id).strip():
            _DEFAULT_ACCOUNT_ID = _validate_account_id(default_account_id)
        _ENABLED = bool(enabled)
        _LAST_ERROR = ""
        if _ENABLED:
            _ensure_worker_locked()
            _record_event("start", "", f"已开启无头 Chrome 后台续接守护（默认账号：{_DEFAULT_ACCOUNT_ID}）", _DEFAULT_ACCOUNT_ID)
        else:
            proc_to_stop = _detach_worker_locked()
            _record_event("stop", "", "已停止无头 Chrome 后台续接守护")
    if proc_to_stop is not None:
        _terminate_worker_proc(proc_to_stop)
    return get_watcher_snapshot()


def register_watched_session(url: str, title: str = "", account_id: str = "") -> dict[str, Any]:
    norm_url = _validate_gemini_url(url)
    acct = _validate_account_id(account_id) if account_id else ""
    now = time.time()
    with _LOCK:
        existing = _WATCHED_SESSIONS.get(norm_url)
        if existing:
            existing["last_seen"] = int(now)
            if title:
                existing["title"] = str(title).strip()[:120]
            if acct:
                existing["account_id"] = acct
        else:
            if len(_WATCHED_SESSIONS) >= _MAX_WATCHED_SESSIONS:
                oldest_key = min(_WATCHED_SESSIONS.keys(), key=lambda k: _WATCHED_SESSIONS[k].get("last_seen", 0))
                _WATCHED_SESSIONS.pop(oldest_key, None)
            _WATCHED_SESSIONS[norm_url] = {
                "url": norm_url,
                "title": str(title or "").strip()[:120] or norm_url.rsplit("/", 1)[-1],
                "account_id": acct,  # 留空表示动态跟随 _DEFAULT_ACCOUNT_ID
                "last_seen": int(now),
                "last_resumed_at": 0,
                "last_fingerprint": "",
                "last_status": "watching",
                "resuming_started_at": 0.0,
                "resume_count": 0,
            }
        snap = dict(_WATCHED_SESSIONS[norm_url])
        if not snap.get("account_id"):
            snap["account_id"] = _DEFAULT_ACCOUNT_ID
        return snap


def trigger_headless_resume(
    url: str,
    *,
    title: str = "",
    account_id: str = "",
    fingerprint: str = "",
) -> dict[str, Any]:
    global _LAST_ERROR, _TOTAL_RESUMED
    norm_url = _validate_gemini_url(url)
    fp = str(fingerprint or "").strip()[:320]

    with _LOCK:
        if not _ENABLED:
            return {"ok": False, "reason": "watcher_disabled", "message": "无头后台续接守护未开启"}
        sess = _WATCHED_SESSIONS.get(norm_url)
        now = time.time()
        if sess is None:
            if len(_WATCHED_SESSIONS) >= _MAX_WATCHED_SESSIONS:
                oldest_key = min(_WATCHED_SESSIONS.keys(), key=lambda k: _WATCHED_SESSIONS[k].get("last_seen", 0))
                _WATCHED_SESSIONS.pop(oldest_key, None)
            sess = {
                "url": norm_url,
                "title": str(title or "").strip()[:120] or norm_url.rsplit("/", 1)[-1],
                "account_id": _validate_account_id(account_id) if account_id else "",
                "last_seen": int(now),
                "last_resumed_at": 0,
                "last_fingerprint": "",
                "last_status": "watching",
                "resuming_started_at": 0.0,
                "resume_count": 0,
            }
            _WATCHED_SESSIONS[norm_url] = sess
        else:
            sess["last_seen"] = int(now)
            if title:
                sess["title"] = str(title).strip()[:120]
            if account_id:
                sess["account_id"] = _validate_account_id(account_id)

        target_account = sess.get("account_id") or _DEFAULT_ACCOUNT_ID
        if fp and sess.get("last_fingerprint") == fp:
            return {"ok": True, "reason": "already_resumed", "account_id": target_account}
        if sess.get("last_status") == "resuming" and (now - float(sess.get("resuming_started_at") or 0.0) < _IN_FLIGHT_STALE_SECONDS):
            return {"ok": False, "reason": "in_progress", "account_id": target_account}
        if now - float(sess.get("last_resumed_at") or 0) < _COOLDOWN_SECONDS:
            return {"ok": False, "reason": "cooldown", "account_id": target_account}

        proc = _ensure_worker_locked()
        sess["last_status"] = "resuming"
        sess["resuming_started_at"] = now

    req_id = uuid.uuid4().hex[:10]
    cmd_payload = {
        "id": req_id,
        "cmd": "resume",
        "url": norm_url,
        "account_id": target_account,
    }

    with _WORKER_IO_LOCK:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(cmd_payload) + "\n")
            proc.stdin.flush()
            resp_line = _readline_with_timeout(proc, _WORKER_RPC_TIMEOUT_SECONDS)
            if not resp_line:
                raise RuntimeError("无头续接工作进程意外退出")
            res = json.loads(resp_line)
        except Exception as exc:
            err_text = redact_secrets(str(exc))
            with _LOCK:
                _LAST_ERROR = err_text
                if norm_url in _WATCHED_SESSIONS:
                    _WATCHED_SESSIONS[norm_url]["last_status"] = f"error: {err_text[:80]}"
                    _WATCHED_SESSIONS[norm_url]["resuming_started_at"] = 0.0
                detached = _detach_worker_locked(expected_proc=proc)
                _record_event("error", norm_url, f"无头续接失败：{err_text}", target_account)
            if detached is not None:
                _terminate_worker_proc(detached, io_lock_held=True)
            return {"ok": False, "reason": "worker_error", "error": err_text}

    with _LOCK:
        sess = _WATCHED_SESSIONS.get(norm_url)
        if res.get("ok"):
            _TOTAL_RESUMED += 1
            _LAST_ERROR = ""
            if sess is not None:
                sess["last_resumed_at"] = int(time.time())
                if fp:
                    sess["last_fingerprint"] = fp
                sess["last_status"] = "resumed"
                sess["resuming_started_at"] = 0.0
                sess["resume_count"] = int(sess.get("resume_count") or 0) + 1
            _record_event("resumed", norm_url, f"无头后台已自动续接（账号 {target_account}）", target_account)
        else:
            reason = str(res.get("error") or res.get("reason") or "failed")
            _LAST_ERROR = redact_secrets(reason)
            if sess is not None:
                sess["last_status"] = str(res.get("reason") or "failed")
                sess["resuming_started_at"] = 0.0
            _record_event("skip", norm_url, f"未续接：{reason}", target_account)

    return res


def get_watcher_snapshot() -> dict[str, Any]:
    with _LOCK:
        running = _WORKER_PROC is not None and _WORKER_PROC.poll() is None
        sessions = []
        for v in _WATCHED_SESSIONS.values():
            item = dict(v)
            if not item.get("account_id"):
                item["account_id"] = _DEFAULT_ACCOUNT_ID
            sessions.append(item)
        sessions.sort(key=lambda s: s.get("last_seen", 0), reverse=True)
        return {
            "enabled": _ENABLED,
            "running": running,
            "default_account_id": _DEFAULT_ACCOUNT_ID,
            "total_resumed": _TOTAL_RESUMED,
            "last_error": _LAST_ERROR,
            "sessions": sessions,
            "recent_events": list(_RECENT_EVENTS)[:10],
        }
