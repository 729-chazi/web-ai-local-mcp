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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - Python <3.9 fallback
    ZoneInfo = None  # type: ignore[assignment]

from secrets_guard import redact_secrets

_GEMINI_URL_RE = re.compile(r"^https://gemini\.google\.com/(?:u/\d+/)?app/([A-Za-z0-9_-]+)(?:[?#].*)?$")
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CHROME_CANDIDATES = (
    os.environ.get("MCP_HEADLESS_CHROME_BIN", ""),
    os.environ.get("MCP_CHROME_PATH", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)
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
_AISTUDIO_QUOTA_EXHAUSTED: dict[str, str] = {}
_AISTUDIO_DISABLED_TIERS = frozenset({"aistudio-web", "aistudio-web"})
_AISTUDIO_ROTATABLE_FAILURES = frozenset(
    {
        "quota_exceeded",
        "permission_denied",
        "auth_required",
        "login_in_progress",
        "run_not_started",
        "ui_not_ready",
        "composer_lost",
        "worker_error",
        "timeout",
    }
)


def _current_pt_day() -> str:
    """Return current Pacific Time calendar day (YYYY-MM-DD) matching Google AI Studio daily quota reset."""
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
        except Exception:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _is_external_aistudio_quota_exhausted(account_id: str, today_pt: str) -> bool:
    """Best-effort read-only check of <LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR>/quota-state.json if present."""
    ext_dir = os.environ.get("LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR", "").strip()
    if not ext_dir:
        return False
    quota_file = Path(os.path.expanduser(ext_dir)) / "quota-state.json"
    if not quota_file.is_file():
        return False
    try:
        raw = json.loads(quota_file.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(raw, dict):
        return False
    accounts = raw.get("accounts")
    if not isinstance(accounts, dict):
        return False
    acct_state = accounts.get(account_id)
    if not isinstance(acct_state, dict):
        return False
    tiers = acct_state.get("tiers")
    if not isinstance(tiers, dict):
        return False
    for tier_name in ("aistudio-web", "aistudio-web"):
        entry = tiers.get(tier_name)
        if not isinstance(entry, dict):
            continue
        if str(entry.get("exhaustedDate") or "").strip() == today_pt:
            return True
        if entry.get("exhausted") is True and str(entry.get("date") or "").strip() == today_pt:
            return True
    return False


def _is_aistudio_account_exhausted_today(account_id: str) -> bool:
    today_pt = _current_pt_day()
    with _LOCK:
        if _AISTUDIO_QUOTA_EXHAUSTED.get(account_id) == today_pt:
            return True
    return _is_external_aistudio_quota_exhausted(account_id, today_pt)


def _mark_aistudio_account_exhausted_today(account_id: str) -> None:
    today_pt = _current_pt_day()
    with _LOCK:
        _AISTUDIO_QUOTA_EXHAUSTED[account_id] = today_pt


def reset_aistudio_quota_state() -> None:
    """Clear in-memory AI Studio Web daily quota exhaustion marks (primarily for tests/manual reset)."""
    with _LOCK:
        _AISTUDIO_QUOTA_EXHAUSTED.clear()


def _resolve_aistudio_account_order(requested_account: str = "") -> list[str]:
    """Resolve ordered candidate account IDs for AI Studio Web multi-account rotation.

    Precedence:
    1. Explicit non-empty `requested_account` (other than "auto") -> single validated account.
    2. `MCP_AISTUDIO_ACCOUNTS` env var (comma-separated account IDs).
    3. `<LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR>/accounts.json` (enabled accounts without aistudio-web/aistudio-web
       in `disabledTiers`, ordered by `accountOrder` -> `activeAccount` -> remaining `accounts[]`).
    4. Existing isolated profiles under `~/.gemini-local-mcp/watcher-profiles/*`.
    5. Fallback `[_DEFAULT_ACCOUNT_ID]`.
    """
    req = str(requested_account or "").strip()
    if req and req.lower() != "auto":
        return [_validate_account_id(req)]

    env_list = os.environ.get("MCP_AISTUDIO_ACCOUNTS", "").strip()
    if env_list:
        ordered: list[str] = []
        seen: set[str] = set()
        for raw_id in env_list.split(","):
            cid = raw_id.strip()
            if cid and _ACCOUNT_ID_RE.match(cid) and cid not in seen:
                seen.add(cid)
                ordered.append(cid)
        if ordered:
            return ordered

    ext_dir = os.environ.get("LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR", "").strip()
    if ext_dir:
        acc_file = Path(os.path.expanduser(ext_dir)) / "accounts.json"
        if acc_file.is_file():
            try:
                data = json.loads(acc_file.read_text(encoding="utf-8"))
            except Exception:
                data = None
            if isinstance(data, dict):
                eligible_ids: list[str] = []
                eligible_set: set[str] = set()
                for item in data.get("accounts") or []:
                    if not isinstance(item, dict):
                        continue
                    cid = str(item.get("id") or "").strip()
                    if not cid or not _ACCOUNT_ID_RE.match(cid) or cid in eligible_set:
                        continue
                    if item.get("enabled") is False:
                        continue
                    raw_disabled = item.get("disabledTiers") or []
                    disabled_tiers = {
                        str(t).strip().lower() for t in raw_disabled if isinstance(t, str) and t.strip()
                    }
                    if disabled_tiers & _AISTUDIO_DISABLED_TIERS:
                        continue
                    eligible_set.add(cid)
                    eligible_ids.append(cid)
                if eligible_ids:
                    ordered = []
                    seen = set()
                    ask_order = data.get("accountOrder")
                    if isinstance(ask_order, list):
                        for raw_id in ask_order:
                            cid = str(raw_id or "").strip()
                            if cid in eligible_set and cid not in seen:
                                seen.add(cid)
                                ordered.append(cid)
                    active_id = str(data.get("activeAccount") or "").strip()
                    if active_id in eligible_set and active_id not in seen:
                        seen.add(active_id)
                        ordered.append(active_id)
                    for cid in eligible_ids:
                        if cid not in seen:
                            seen.add(cid)
                            ordered.append(cid)
                    if ordered:
                        return ordered

    profiles_root = Path.home() / ".gemini-local-mcp" / "watcher-profiles"
    if profiles_root.is_dir():
        found: list[str] = []
        try:
            for child in sorted(profiles_root.iterdir(), key=lambda p: p.name):
                if child.is_dir() and _ACCOUNT_ID_RE.match(child.name):
                    found.append(child.name)
        except OSError:
            found = []
        if found:
            if _DEFAULT_ACCOUNT_ID in found:
                found.remove(_DEFAULT_ACCOUNT_ID)
                found.insert(0, _DEFAULT_ACCOUNT_ID)
            return found

    return [_DEFAULT_ACCOUNT_ID]


def _validate_gemini_url(url: str) -> str:
    cleaned = str(url or "").strip()
    m = _GEMINI_URL_RE.match(cleaned)
    if not m:
        raise ValueError("仅支持 https://gemini.google.com/app/... 会话链接")
    # 统一归一化为单账号规范 URL，消除 /u/0/ 与 ?pli=1 造成的重复监听与跳错账号
    return f"https://gemini.google.com/app/{m.group(1)}"


def _gemini_web_excluded_accounts() -> set[str]:
    raw = os.environ.get("MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS", "")
    return {x.strip() for x in raw.split(",") if x.strip() and _ACCOUNT_ID_RE.match(x.strip())}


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
    _POLLER_STOP.set()
    with _LOCK:
        proc = _detach_worker_locked()
    _terminate_worker_proc(proc)


atexit.register(_cleanup_on_exit)


_WATCHER_CONFIG_DIR = Path.home() / ".gemini-local-mcp"
_WATCHER_CONFIG_FILE = _WATCHER_CONFIG_DIR / "headless_watcher_config.json"
_POLL_INTERVAL_SECONDS = 12.0
_POLL_SESSION_MAX_AGE_SECONDS = 12 * 3600
_POLL_MAX_SESSIONS_PER_TICK = 3
_POLL_DRAFT_BACKOFF_SECONDS = 120.0
_POLL_ERROR_BACKOFF_SECONDS = 180.0
_POLL_LOGIN_BACKOFF_SECONDS = 15.0
_POLL_IDLE_WARM_TICKS = 3
_POLL_IDLE_MEDIUM_TICKS = 8
_POLL_IDLE_MEDIUM_BACKOFF_SECONDS = 45.0
_POLL_IDLE_LONG_BACKOFF_SECONDS = 240.0
_POLLER_THREAD: threading.Thread | None = None
_POLLER_STOP = threading.Event()


def _resolve_account_id_by_email(account_email: str) -> str:
    """Map a Google email reported by the browser page to a known watcher account_id."""
    needle = str(account_email or "").strip().lower()
    if not needle or "@" not in needle or len(needle) > 160:
        return ""
    for item in list_watcher_accounts():
        if str(item.get("email") or "").strip().lower() == needle:
            acct_id = str(item.get("id") or "").strip()
            if acct_id and _ACCOUNT_ID_RE.match(acct_id):
                return acct_id
    return ""


def _save_watcher_config_locked() -> None:
    try:
        _WATCHER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(_WATCHER_CONFIG_DIR, 0o700)
        except OSError:
            pass
        sorted_sessions = sorted(
            _WATCHED_SESSIONS.values(),
            key=lambda x: int(x.get("last_seen") or 0),
            reverse=True,
        )[:10]
        persisted_sessions = [
            {
                "url": str(s.get("url") or ""),
                "title": str(s.get("title") or "")[:120],
                "account_id": str(s.get("account_id") or ""),
                "last_seen": int(s.get("last_seen") or 0),
                "last_fingerprint": str(s.get("last_fingerprint") or "")[:320],
                "resume_count": int(s.get("resume_count") or 0),
                "lock_model": str(s.get("lock_model") or "")[:32],
            }
            for s in sorted_sessions
            if s.get("url")
        ]
        payload = json.dumps(
            {
                "enabled": bool(_ENABLED),
                "default_account_id": str(_DEFAULT_ACCOUNT_ID),
                "sessions": persisted_sessions,
                "updated_at": int(time.time()),
            },
            ensure_ascii=False,
        )
        tmp_path = _WATCHER_CONFIG_FILE.with_suffix(".json.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
            os.replace(tmp_path, _WATCHER_CONFIG_FILE)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def _watcher_poll_loop() -> None:
    """Proactively poll active Gemini session URLs in headless Chrome even when desktop Chrome is hidden."""
    while not _POLLER_STOP.wait(_POLL_INTERVAL_SECONDS):
        now = time.time()
        with _LOCK:
            if not _ENABLED:
                continue
            candidates = [
                (
                    int(s.get("last_checked_at") or 0),
                    -int(s.get("last_seen") or 0),
                    str(s.get("url") or ""),
                )
                for s in _WATCHED_SESSIONS.values()
                if s.get("url")
                and (now - float(s.get("last_seen") or 0)) <= _POLL_SESSION_MAX_AGE_SECONDS
                and now >= float(s.get("next_poll_at") or 0.0)
            ]
        candidates.sort()
        for _, _, url in candidates[:_POLL_MAX_SESSIONS_PER_TICK]:
            if _POLLER_STOP.is_set():
                break
            with _LOCK:
                if not _ENABLED:
                    break
            try:
                trigger_headless_resume(url, source="poll")
            except Exception:
                pass


def _ensure_poller_thread_locked() -> None:
    global _POLLER_THREAD
    if _POLLER_THREAD is not None and _POLLER_THREAD.is_alive():
        return
    _POLLER_STOP.clear()
    t = threading.Thread(target=_watcher_poll_loop, name="headless-watcher-poller", daemon=True)
    t.start()
    _POLLER_THREAD = t


def restore_watcher_config() -> None:
    """Restore persisted watcher enabled state, default account & watched sessions on startup / hot-restart."""
    global _ENABLED, _DEFAULT_ACCOUNT_ID, _LAST_ERROR
    if not _WATCHER_CONFIG_FILE.is_file():
        return
    try:
        data = json.loads(_WATCHER_CONFIG_FILE.read_text(encoding="utf-8"))
        saved_enabled = bool(data.get("enabled", False))
        raw_acct = str(data.get("default_account_id") or "").strip()
        acct = _validate_account_id(raw_acct) if raw_acct else _DEFAULT_ACCOUNT_ID
        raw_sessions = data.get("sessions") or []
    except Exception:
        return
    with _LOCK:
        _DEFAULT_ACCOUNT_ID = acct
        _ENABLED = saved_enabled
        if isinstance(raw_sessions, list):
            for item in raw_sessions[:10]:
                if not isinstance(item, dict):
                    continue
                try:
                    u = _validate_gemini_url(str(item.get("url") or ""))
                except Exception:
                    continue
                raw_s_acct = str(item.get("account_id") or "").strip()
                s_acct = ""
                if raw_s_acct:
                    try:
                        s_acct = _validate_account_id(raw_s_acct)
                    except Exception:
                        s_acct = ""
                _WATCHED_SESSIONS[u] = {
                    "url": u,
                    "title": str(item.get("title") or "").strip()[:120] or u.rsplit("/", 1)[-1],
                    "account_id": s_acct,
                    "last_seen": int(item.get("last_seen") or int(time.time())),
                    "last_resumed_at": 0,
                    "last_checked_at": 0,
                    "last_fingerprint": str(item.get("last_fingerprint") or "")[:320],
                    "last_status": "watching",
                    "resuming_started_at": 0.0,
                    "resume_count": int(item.get("resume_count") or 0),
                    "lock_model": _restore_persisted_lock_model(item.get("lock_model")),
                }
        if _ENABLED:
            try:
                _ensure_worker_locked()
                _ensure_poller_thread_locked()
                _record_event("start", "", f"服务重启后已自动恢复无头后台续接守护（默认账号：{_DEFAULT_ACCOUNT_ID}）", _DEFAULT_ACCOUNT_ID)
            except Exception as exc:
                _LAST_ERROR = redact_secrets(str(exc))
                _ENABLED = False


def toggle_watcher(enabled: bool, default_account_id: str | None = None) -> dict[str, Any]:
    global _ENABLED, _DEFAULT_ACCOUNT_ID, _LAST_ERROR
    proc_to_stop: subprocess.Popen[str] | None = None
    with _LOCK:
        if default_account_id is not None and str(default_account_id).strip():
            _DEFAULT_ACCOUNT_ID = _validate_account_id(default_account_id)
        _ENABLED = bool(enabled)
        _LAST_ERROR = ""
        for s in _WATCHED_SESSIONS.values():
            s["next_poll_at"] = 0.0
        if _ENABLED:
            _ensure_worker_locked()
            _ensure_poller_thread_locked()
            _record_event("start", "", f"已开启无头 Chrome 后台主动巡检续接（默认账号：{_DEFAULT_ACCOUNT_ID}）", _DEFAULT_ACCOUNT_ID)
        else:
            proc_to_stop = _detach_worker_locked()
            _record_event("stop", "", "已停止无头 Chrome 后台续接守护")
        _save_watcher_config_locked()
    if proc_to_stop is not None:
        _terminate_worker_proc(proc_to_stop)
    return get_watcher_snapshot()


def _find_chrome_binary() -> str:
    for candidate in _CHROME_CANDIDATES:
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("未找到本机 Chrome 可执行文件，请设置 MCP_HEADLESS_CHROME_BIN 或 MCP_CHROME_PATH")


def _is_profile_locked_by_live_process(profile_dir: Path) -> bool:
    lock_path = profile_dir / "SingletonLock"
    try:
        target = os.readlink(lock_path)
    except OSError:
        return False
    idx = target.rfind("-")
    if idx <= 0:
        return True
    lock_host = target[:idx]
    pid_str = target[idx + 1 :]
    if not pid_str.isdigit():
        return True
    try:
        local_host = os.uname().nodename
    except Exception:
        local_host = ""
    if local_host and lock_host and lock_host != local_host:
        return True
    pid = int(pid_str)
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _refresh_global_last_error_locked() -> None:
    """Recompute global _LAST_ERROR from remaining errored sessions so one idle session never masks another's error."""
    global _LAST_ERROR
    for s in _WATCHED_SESSIONS.values():
        err_msg = str(s.get("last_error") or "").strip()
        if err_msg and s.get("last_status") in ("auth_required", "wrong_account_or_missing", "unregistered_account", "failed"):
            _LAST_ERROR = err_msg
            return
    _LAST_ERROR = ""


def launch_watcher_login(account_id: str | None = None) -> dict[str, Any]:
    """Close headless Chrome for account_id and open a visible Chrome window on its isolated watcher profile."""
    with _LOCK:
        target_account = _validate_account_id(account_id) if account_id else _DEFAULT_ACCOUNT_ID
        # 先为目标账号写入登录退避，防止在关闭无头浏览器与可见 Chrome 创建 SingletonLock 之间被后台巡检抢锁
        backoff_until = time.time() + _POLL_LOGIN_BACKOFF_SECONDS
        for s in _WATCHED_SESSIONS.values():
            eff_acct = str(s.get("account_id") or _DEFAULT_ACCOUNT_ID)
            if eff_acct == target_account:
                s["next_poll_at"] = backoff_until

    chrome_bin = _find_chrome_binary()
    profile_dir = _WATCHER_CONFIG_DIR / "watcher-profiles" / target_account
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(_WATCHER_CONFIG_DIR, 0o700)
        os.chmod(profile_dir.parent, 0o700)
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass

    # 全程持有 _WORKER_IO_LOCK 串行化 close_account + 锁检查 + 可见 Chrome 启动，
    # 既避免后台巡检在窗口期重新拉起无头实例，也防止双击并发拉起多个可见登录窗口。
    already_open = False
    with _WORKER_IO_LOCK:
        with _LOCK:
            proc = _WORKER_PROC if (_WORKER_PROC is not None and _WORKER_PROC.poll() is None) else None

        if proc is not None:
            detached_on_err: subprocess.Popen[str] | None = None
            try:
                if proc.poll() is None and proc.stdin is not None and proc.stdout is not None:
                    req_id = uuid.uuid4().hex[:10]
                    proc.stdin.write(
                        json.dumps({"id": req_id, "cmd": "close_account", "account_id": target_account}) + "\n"
                    )
                    proc.stdin.flush()
                    resp_line = _readline_with_timeout(proc, 10.0)
                    if not resp_line:
                        raise RuntimeError("close_account_eof")
                    resp_obj = json.loads(resp_line)
                    if str(resp_obj.get("id") or "") != req_id or not resp_obj.get("ok"):
                        raise RuntimeError("close_account_failed")
            except Exception:
                with _LOCK:
                    detached_on_err = _detach_worker_locked(expected_proc=proc)
                if detached_on_err is not None:
                    _terminate_worker_proc(detached_on_err, io_lock_held=True)

        if _is_profile_locked_by_live_process(profile_dir):
            already_open = True
        else:
            subprocess.Popen(
                [
                    chrome_bin,
                    f"--user-data-dir={profile_dir}",
                    "--profile-directory=Default",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "https://gemini.google.com/app",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

    if already_open:
        return {
            "ok": True,
            "already_open": True,
            "account_id": target_account,
            "watcher": get_watcher_snapshot(),
        }

    with _LOCK:
        backoff_until = time.time() + _POLL_LOGIN_BACKOFF_SECONDS
        for s in _WATCHED_SESSIONS.values():
            eff_acct = str(s.get("account_id") or _DEFAULT_ACCOUNT_ID)
            if eff_acct != target_account:
                continue
            s["next_poll_at"] = backoff_until
            if s.get("last_status") in ("auth_required", "wrong_account_or_missing", "failed"):
                s["last_status"] = "login_in_progress"
                s["last_error"] = ""
        _refresh_global_last_error_locked()
        _record_event(
            "login",
            "",
            f"已打开无头专用 Chrome 登录窗口（账号 {target_account}），登录完成后请按 Cmd+Q 彻底退出该 Chrome 进程，退出后约 12 秒自动恢复巡检",
            target_account,
        )
    return {
        "ok": True,
        "account_id": target_account,
        "watcher": get_watcher_snapshot(),
    }


_LOCK_MODEL_RE = re.compile(r"^[A-Za-z0-9 ._+\-\u4e00-\u9fff]{1,32}$")
_LOCK_MODEL_OFF_TOKENS = frozenset({"off", "none", "0", "false"})


def _sanitize_lock_model(raw: str | None) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() in _LOCK_MODEL_OFF_TOKENS:
        return ""
    if not _LOCK_MODEL_RE.match(val):
        return ""
    return val


def _normalize_explicit_lock_model(raw: str | None) -> str | None:
    """Return None when unspecified (inherit env), 'off' when explicitly disabled, or sanitized model name."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val or val.lower() in _LOCK_MODEL_OFF_TOKENS:
        return "off"
    if not _LOCK_MODEL_RE.match(val):
        return None
    return val


def _restore_persisted_lock_model(raw: Any) -> str:
    if raw is None:
        return ""
    val = str(raw).strip()
    if not val:
        return ""
    if val.lower() in _LOCK_MODEL_OFF_TOKENS:
        return "off"
    return val if _LOCK_MODEL_RE.match(val) else ""


def _resolve_effective_lock_model(explicit: str | None, session_val: str = "") -> str:
    """Resolve final lock_model string sent to worker ('off' disables even when env is set)."""
    if explicit == "off":
        return "off"
    if explicit:
        return explicit
    sess_clean = _restore_persisted_lock_model(session_val)
    if sess_clean == "off":
        return "off"
    if sess_clean:
        return sess_clean
    return _get_env_lock_model()


def _get_env_lock_model() -> str:
    return _sanitize_lock_model(os.environ.get("MCP_HEADLESS_LOCK_MODEL", ""))


def register_watched_session(
    url: str,
    title: str = "",
    account_id: str = "",
    account_email: str = "",
    *,
    reset_backoff: bool = False,
    lock_model: str | None = None,
) -> dict[str, Any]:
    norm_url = _validate_gemini_url(url)
    raw_acct = str(account_id or "").strip()
    raw_email = str(account_email or "").strip().lower()
    resolved_acct = raw_acct if raw_acct else _resolve_account_id_by_email(raw_email)
    acct = _validate_account_id(resolved_acct) if resolved_acct else ""
    unregistered_email = raw_email if (not raw_acct and raw_email and "@" in raw_email and not acct) else ""
    norm_lock_model = _normalize_explicit_lock_model(lock_model)
    has_lock_model = norm_lock_model is not None
    clean_lock_model = norm_lock_model or ""
    now = time.time()
    with _LOCK:
        existing = _WATCHED_SESSIONS.get(norm_url)
        changed = False
        if existing:
            existing["last_seen"] = int(now)
            if has_lock_model and clean_lock_model != existing.get("lock_model", ""):
                existing["lock_model"] = clean_lock_model
                changed = True
            if title and title.strip()[:120] != existing.get("title"):
                existing["title"] = str(title).strip()[:120]
                changed = True
            if acct and acct != existing.get("account_id"):
                existing["account_id"] = acct
                existing["unregistered_email"] = ""
                if existing.get("last_status") == "unregistered_account":
                    existing["last_status"] = "watching"
                    existing["last_error"] = ""
                changed = True
            elif unregistered_email and not existing.get("account_id"):
                existing["unregistered_email"] = unregistered_email
                existing["last_status"] = "unregistered_account"
                existing["last_error"] = f"账号 {unregistered_email} 未配置无头账号，请先在设置面板添加并登录"
                existing["next_poll_at"] = now + _POLL_ERROR_BACKOFF_SECONDS
            # 仅在显式重置（新发消息/开始生成）或账号/标题变化时重置巡检退避，常规 60 秒心跳不打断空闲退避与错误退避
            if existing.get("last_status") != "unregistered_account" and (reset_backoff or changed):
                existing["next_poll_at"] = 0.0
                existing["idle_streak"] = 0
            _refresh_global_last_error_locked()
        else:
            changed = True
            if len(_WATCHED_SESSIONS) >= _MAX_WATCHED_SESSIONS:
                oldest_key = min(_WATCHED_SESSIONS.keys(), key=lambda k: _WATCHED_SESSIONS[k].get("last_seen", 0))
                _WATCHED_SESSIONS.pop(oldest_key, None)
            _WATCHED_SESSIONS[norm_url] = {
                "url": norm_url,
                "title": str(title or "").strip()[:120] or norm_url.rsplit("/", 1)[-1],
                "account_id": acct,  # 留空表示动态跟随 _DEFAULT_ACCOUNT_ID（除非识别到未配置邮箱）
                "unregistered_email": unregistered_email,
                "last_seen": int(now),
                "last_resumed_at": 0,
                "last_checked_at": 0,
                "last_fingerprint": "",
                "last_status": "unregistered_account" if unregistered_email else "watching",
                "last_error": f"账号 {unregistered_email} 未配置无头账号，请先在设置面板添加并登录" if unregistered_email else "",
                "next_poll_at": (now + _POLL_ERROR_BACKOFF_SECONDS) if unregistered_email else 0.0,
                "resuming_started_at": 0.0,
                "resume_count": 0,
                "idle_streak": 0,
                "lock_model": clean_lock_model,
            }
            if unregistered_email:
                _refresh_global_last_error_locked()
        if changed:
            _save_watcher_config_locked()
        snap = dict(_WATCHED_SESSIONS[norm_url])
        if not snap.get("account_id") and not snap.get("unregistered_email"):
            snap["account_id"] = _DEFAULT_ACCOUNT_ID
        return snap


def trigger_headless_resume(
    url: str,
    *,
    title: str = "",
    account_id: str = "",
    account_email: str = "",
    fingerprint: str = "",
    source: str = "trigger",
    lock_model: str | None = None,
) -> dict[str, Any]:
    global _LAST_ERROR, _TOTAL_RESUMED
    norm_url = _validate_gemini_url(url)
    raw_acct = str(account_id or "").strip()
    raw_email = str(account_email or "").strip().lower()
    resolved_acct = raw_acct if raw_acct else _resolve_account_id_by_email(raw_email)
    acct = _validate_account_id(resolved_acct) if resolved_acct else ""
    unregistered_email = raw_email if (not raw_acct and raw_email and "@" in raw_email and not acct) else ""
    fp = str(fingerprint or "").strip()[:320]
    is_poll = source == "poll"
    norm_lock_model = _normalize_explicit_lock_model(lock_model)
    has_lock_model = norm_lock_model is not None
    clean_lock_model = norm_lock_model or ""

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
                "account_id": acct,
                "unregistered_email": unregistered_email,
                "last_seen": int(now),
                "last_resumed_at": 0,
                "last_checked_at": 0,
                "last_fingerprint": "",
                "last_status": "watching",
                "resuming_started_at": 0.0,
                "resume_count": 0,
                "idle_streak": 0,
                "lock_model": clean_lock_model,
            }
            _WATCHED_SESSIONS[norm_url] = sess
        else:
            if not is_poll:
                sess["last_seen"] = int(now)
                sess["next_poll_at"] = 0.0
                sess["idle_streak"] = 0
                if title:
                    sess["title"] = str(title).strip()[:120]
                if acct:
                    sess["account_id"] = acct
                    sess["unregistered_email"] = ""
                if has_lock_model:
                    sess["lock_model"] = clean_lock_model

        if unregistered_email:
            err_msg = f"账号 {unregistered_email} 未配置无头账号，请先在设置面板添加并登录"
            if not sess.get("account_id"):
                sess["unregistered_email"] = unregistered_email
                sess["last_status"] = "unregistered_account"
                sess["last_error"] = err_msg
                sess["next_poll_at"] = now + _POLL_ERROR_BACKOFF_SECONDS
                _refresh_global_last_error_locked()
            return {"ok": False, "reason": "unregistered_account", "error": err_msg}

        bad_email = str(sess.get("unregistered_email") or "") if not sess.get("account_id") else ""
        if bad_email:
            err_msg = f"账号 {bad_email} 未配置无头账号，请先在设置面板添加并登录"
            sess["last_status"] = "unregistered_account"
            sess["last_error"] = err_msg
            sess["next_poll_at"] = now + _POLL_ERROR_BACKOFF_SECONDS
            _refresh_global_last_error_locked()
            return {"ok": False, "reason": "unregistered_account", "error": err_msg}

        target_account = sess.get("account_id") or _DEFAULT_ACCOUNT_ID
        last_fp = str(sess.get("last_fingerprint") or "")
        if fp and last_fp == fp:
            return {"ok": True, "reason": "already_resumed", "account_id": target_account}
        if sess.get("last_status") in ("resuming", "checking") and (now - float(sess.get("resuming_started_at") or 0.0) < _IN_FLIGHT_STALE_SECONDS):
            return {"ok": False, "reason": "in_progress", "account_id": target_account}
        if now - float(sess.get("last_resumed_at") or 0) < _COOLDOWN_SECONDS:
            return {"ok": False, "reason": "cooldown", "account_id": target_account}

        effective_lock_model = _resolve_effective_lock_model(
            norm_lock_model if has_lock_model else None,
            str(sess.get("lock_model") or ""),
        )
        proc = _ensure_worker_locked()
        sess["last_status"] = "checking" if is_poll else "resuming"
        sess["resuming_started_at"] = now

    req_id = uuid.uuid4().hex[:10]
    cmd_payload = {
        "id": req_id,
        "cmd": "resume",
        "url": norm_url,
        "account_id": target_account,
        "last_fingerprint": last_fp,
        "poll_mode": is_poll,
        "lock_model": effective_lock_model,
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
        reason_code = str(res.get("reason") or "")
        worker_fp = str(res.get("fingerprint") or "").strip()[:320]
        if sess is not None:
            sess["last_checked_at"] = int(time.time())
            sess["resuming_started_at"] = 0.0

        if res.get("ok") and reason_code == "resumed":
            _TOTAL_RESUMED += 1
            if sess is not None:
                sess["last_resumed_at"] = int(time.time())
                sess["next_poll_at"] = 0.0
                sess["idle_streak"] = 0
                final_fp = worker_fp or fp
                if final_fp:
                    sess["last_fingerprint"] = final_fp
                sess["last_status"] = "resumed"
                sess["last_error"] = ""
                sess["resume_count"] = int(sess.get("resume_count") or 0) + 1
            _refresh_global_last_error_locked()
            _save_watcher_config_locked()
            mode_txt = "后台主动巡检并已自动续接" if is_poll else "无头后台已自动续接"
            _record_event("resumed", norm_url, f"{mode_txt}（账号 {target_account}）", target_account)
        elif reason_code == "login_in_progress":
            if sess is not None:
                sess["last_status"] = "login_in_progress"
                sess["last_error"] = ""
                sess["next_poll_at"] = time.time() + _POLL_LOGIN_BACKOFF_SECONDS
            _refresh_global_last_error_locked()
        elif reason_code == "already_resumed" or (is_poll and reason_code in ("idle", "still_generating", "draft_present")):
            if sess is not None:
                sess["last_error"] = ""
                if reason_code == "still_generating":
                    sess["last_status"] = "generating"
                    sess["next_poll_at"] = 0.0
                    sess["idle_streak"] = 0
                elif reason_code == "draft_present":
                    sess["last_status"] = "draft_present"
                    sess["next_poll_at"] = time.time() + _POLL_DRAFT_BACKOFF_SECONDS
                    sess["idle_streak"] = 0
                else:
                    streak = int(sess.get("idle_streak") or 0) + 1
                    sess["idle_streak"] = streak
                    sess["last_status"] = "already_resumed" if reason_code == "already_resumed" else "watching"
                    if streak <= _POLL_IDLE_WARM_TICKS:
                        sess["next_poll_at"] = 0.0
                    elif streak <= _POLL_IDLE_MEDIUM_TICKS:
                        sess["next_poll_at"] = time.time() + _POLL_IDLE_MEDIUM_BACKOFF_SECONDS
                    else:
                        sess["next_poll_at"] = time.time() + _POLL_IDLE_LONG_BACKOFF_SECONDS
            _refresh_global_last_error_locked()
        else:
            reason = redact_secrets(str(res.get("error") or reason_code or "failed"))
            _LAST_ERROR = reason
            if sess is not None:
                sess["last_status"] = reason_code or "failed"
                sess["last_error"] = reason
                if is_poll:
                    sess["next_poll_at"] = time.time() + _POLL_ERROR_BACKOFF_SECONDS
            _record_event("skip", norm_url, f"未续接：{reason}", target_account)

    return res


_ACCOUNTS_CACHE: tuple[float, list[dict[str, str]]] = (0.0, [])
_ACCOUNTS_CACHE_TTL = 60.0


def _extract_profile_email(profile_dir: Path) -> str:
    """Read primary signed-in Google email from a local Chrome profile without touching cookies."""
    # 1. Local State -> profile.info_cache.Default.user_name (primary profile account)
    local_state = profile_dir / "Local State"
    if local_state.is_file():
        try:
            obj = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
            info_cache = (obj.get("profile") or {}).get("info_cache") or {}
            default_info = info_cache.get("Default")
            if isinstance(default_info, dict):
                uname = str(default_info.get("user_name") or "").strip()
                if "@" in uname:
                    return uname
            for pval in info_cache.values():
                if isinstance(pval, dict):
                    uname = str(pval.get("user_name") or "").strip()
                    if "@" in uname:
                        return uname
        except Exception:
            pass
    # 2. Fallback: Default/Preferences -> account_info[0].email
    prefs = profile_dir / "Default" / "Preferences"
    if prefs.is_file():
        try:
            obj = json.loads(prefs.read_text(encoding="utf-8", errors="ignore"))
            for item in obj.get("account_info") or []:
                if isinstance(item, dict):
                    email = str(item.get("email") or "").strip()
                    if "@" in email:
                        return email
        except Exception:
            pass
    return ""


def list_watcher_accounts() -> list[dict[str, str]]:
    """Dynamically discover watcher profiles & optional external accounts dir (60s cache)."""
    global _ACCOUNTS_CACHE
    now = time.monotonic()
    cached_ts, cached_list = _ACCOUNTS_CACHE
    if cached_list and (now - cached_ts) < _ACCOUNTS_CACHE_TTL:
        return [dict(item) for item in cached_list]

    by_id: dict[str, dict[str, str]] = {}

    # 1. Discover native watcher profiles under ~/.gemini-local-mcp/watcher-profiles/<account_id>
    watcher_profiles_root = _WATCHER_CONFIG_DIR / "watcher-profiles"
    if watcher_profiles_root.is_dir():
        try:
            for child in sorted(watcher_profiles_root.iterdir()):
                if not child.is_dir() or child.is_symlink():
                    continue
                acct_id = child.name.strip()
                if not acct_id or not _ACCOUNT_ID_RE.match(acct_id):
                    continue
                email = _extract_profile_email(child)
                by_id[acct_id] = {
                    "id": acct_id,
                    "email": email,
                    "display_name": email or ("默认账号" if acct_id == "default" else acct_id),
                }
        except OSError:
            pass

    # 2. Optionally enrich from LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR/accounts.json when configured
    ext_dir = os.environ.get("LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR", "").strip()
    if ext_dir:
        base = Path(os.path.expanduser(ext_dir))
        acc_file = base / "accounts.json"
        if acc_file.is_file():
            try:
                data = json.loads(acc_file.read_text(encoding="utf-8", errors="ignore"))
                raw_accounts = data.get("accounts") or []
                if isinstance(raw_accounts, dict):
                    raw_accounts = [{"id": k, **(v if isinstance(v, dict) else {})} for k, v in raw_accounts.items()]
                for entry in raw_accounts:
                    if not isinstance(entry, dict):
                        continue
                    acct_id = str(entry.get("id") or "").strip()
                    if not acct_id or not _ACCOUNT_ID_RE.match(acct_id):
                        continue
                    pdir = Path(str(entry.get("profileDir") or (base / "profiles" / acct_id)))
                    email = by_id.get(acct_id, {}).get("email") or _extract_profile_email(pdir)
                    label = str(entry.get("label") or "").strip()
                    by_id[acct_id] = {
                        "id": acct_id,
                        "email": email,
                        "display_name": email or label or acct_id,
                    }
            except Exception:
                pass

    items = list(by_id.values())
    if not items:
        items = [{"id": "default", "email": "", "display_name": "默认账号"}]
    else:
        items.sort(key=lambda x: x["id"])

    _ACCOUNTS_CACHE = (now, items)
    return [dict(item) for item in items]


def get_watcher_snapshot() -> dict[str, Any]:
    accounts = list_watcher_accounts()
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
            "poll_interval_seconds": int(_POLL_INTERVAL_SECONDS),
            "default_account_id": _DEFAULT_ACCOUNT_ID,
            "accounts": accounts,
            "total_resumed": _TOTAL_RESUMED,
            "last_error": _LAST_ERROR,
            "sessions": sessions,
            "recent_events": list(_RECENT_EVENTS)[:10],
        }


def dispatch_delegate_task(
    *,
    task_id: str,
    prompt_text: str,
    mention: str = "Web AI Local MCP",
    attachments: list[str] | None = None,
    account_id: str = "",
    lock_model: str | None = None,
) -> dict[str, Any]:
    """Dispatch a delegated task (with optional local file attachments) to Gemini Web via headless Chrome CDP."""
    try:
        acct = _validate_account_id(account_id or _DEFAULT_ACCOUNT_ID)
    except ValueError as exc:
        return {"ok": False, "reason": "invalid_account", "error": redact_secrets(str(exc))}
    # 有的账号只许用在 AI Studio、不许用 Gemini 网页（例如没装本机 MCP 扩展或主人不让碰）：
    # 显式点名就拒绝，没点名就换成第一个允许的账号
    excluded = _gemini_web_excluded_accounts()
    if acct in excluded:
        if str(account_id or "").strip():
            return {
                "ok": False,
                "reason": "account_excluded",
                "error": f"账号 {acct} 已设为不用于 Gemini 网页（MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS）",
            }
        allowed = [a for a in _resolve_aistudio_account_order() if a not in excluded]
        if not allowed:
            return {"ok": False, "reason": "account_excluded", "error": "没有可用于 Gemini 网页的账号"}
        acct = allowed[0]

    effective_lock_model = _resolve_effective_lock_model(_normalize_explicit_lock_model(lock_model))
    req_id = uuid.uuid4().hex[:10]
    cmd_payload = {
        "id": req_id,
        "cmd": "dispatch",
        "task_id": str(task_id or "").strip(),
        "prompt_text": str(prompt_text or "").strip(),
        "mention": str(mention or "Web AI Local MCP").strip() or "Web AI Local MCP",
        "attachments": [str(p) for p in (attachments or []) if str(p or "").strip()],
        "account_id": acct,
        "lock_model": effective_lock_model,
    }
    with _WORKER_IO_LOCK:
        proc = None
        try:
            with _LOCK:
                proc = _ensure_worker_locked()
        except Exception as exc:
            err_text = redact_secrets(str(exc))
            with _LOCK:
                _record_event("error", "https://gemini.google.com/app", f"无头浏览器启动失败：{err_text}", acct)
            return {"ok": False, "reason": "worker_unavailable", "error": err_text}

        try:
            if proc.stdin is None or proc.stdout is None:
                raise RuntimeError("无头浏览器工作进程管道不可用")
            proc.stdin.write(json.dumps(cmd_payload) + "\n")
            proc.stdin.flush()
            resp_line = _readline_with_timeout(proc, 125.0)
            if not resp_line:
                raise RuntimeError("无头浏览器工作进程意外退出")
            res = json.loads(resp_line)
            if not isinstance(res, dict) or str(res.get("id") or "") != req_id:
                raise RuntimeError("无头浏览器工作进程响应 ID 不匹配")
        except Exception as exc:
            err_text = redact_secrets(str(exc))
            with _LOCK:
                detached = _detach_worker_locked(expected_proc=proc)
                _record_event("error", "https://gemini.google.com/app", f"委派投递失败：{err_text}", acct)
            if detached is not None:
                _terminate_worker_proc(detached, io_lock_held=True)
            return {"ok": False, "reason": "worker_error", "error": err_text}

    if res.get("error"):
        res["error"] = redact_secrets(str(res["error"]))
    if res.get("ok"):
        chat_url = str(res.get("chatUrl") or "https://gemini.google.com/app")
        with _LOCK:
            _record_event(
                "dispatched",
                chat_url,
                f"已通过 CDP 投递委派任务 {task_id}（账号 {acct}，附件 {res.get('attachedCount', 0)}）",
                acct,
            )
    return res


def _run_aistudio_web_single(
    *,
    acct: str,
    clean_prompt: str,
    attachments: list[str],
    model: str,
    thinking: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Execute a single-account AI Studio Web UI RPC against the headless Chrome worker."""
    clamped_timeout = max(15.0, min(float(timeout_seconds or 180.0), 1200.0))
    req_id = uuid.uuid4().hex[:10]
    cmd_payload = {
        "id": req_id,
        "cmd": "aistudio_web",
        "prompt_text": clean_prompt,
        "attachments": attachments,
        "account_id": acct,
        "model": str(model or "Pro").strip()[:48] or "Pro",
        "thinking": str(thinking or "high").strip().lower() or "high",
        "timeout_ms": int(clamped_timeout * 1000),
    }

    with _WORKER_IO_LOCK:
        proc = None
        try:
            with _LOCK:
                proc = _ensure_worker_locked()
        except Exception as exc:
            err_text = redact_secrets(str(exc))
            with _LOCK:
                _record_event("error", "https://aistudio.google.com/prompts/new_chat", f"AI Studio 无头浏览器启动失败：{err_text}", acct)
            return {"ok": False, "reason": "worker_unavailable", "error": err_text, "account_id": acct}

        try:
            if proc.stdin is None or proc.stdout is None:
                raise RuntimeError("无头浏览器工作进程管道不可用")
            proc.stdin.write(json.dumps(cmd_payload) + "\n")
            proc.stdin.flush()
            resp_line = _readline_with_timeout(proc, clamped_timeout + 25.0)
            if not resp_line:
                raise RuntimeError("无头浏览器工作进程意外退出")
            res = json.loads(resp_line)
            if not isinstance(res, dict) or str(res.get("id") or "") != req_id:
                raise RuntimeError("无头浏览器工作进程响应 ID 不匹配")
        except Exception as exc:
            err_text = redact_secrets(str(exc))
            with _LOCK:
                detached = _detach_worker_locked(expected_proc=proc)
                _record_event("error", "https://aistudio.google.com/prompts/new_chat", f"AI Studio 网页端调用失败：{err_text}", acct)
            if detached is not None:
                _terminate_worker_proc(detached, io_lock_held=True)
            return {"ok": False, "reason": "worker_error", "error": err_text, "account_id": acct}

    if res.get("error"):
        res["error"] = redact_secrets(str(res["error"]))
    if res.get("text"):
        res["text"] = redact_secrets(str(res["text"]))
    res["account_id"] = acct
    if res.get("ok"):
        with _LOCK:
            _record_event(
                "aistudio_web",
                str(res.get("url") or "https://aistudio.google.com/prompts/new_chat"),
                f"已通过 AI Studio 网页端完成推理（账号 {acct}，模型 {res.get('model', model)}，附件 {res.get('attachedCount', 0)}）",
                acct,
            )
    return res


def run_aistudio_web_task(
    *,
    prompt_text: str,
    attachments: list[str] | None = None,
    account_id: str = "",
    model: str = "Pro",
    thinking: str = "high",
    timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    """Execute a prompt + optional attachments on aistudio.google.com Web UI with multi-account rotation."""
    try:
        candidates = _resolve_aistudio_account_order(account_id)
    except ValueError as exc:
        return {"ok": False, "reason": "invalid_account", "error": redact_secrets(str(exc))}

    clean_prompt = redact_secrets(str(prompt_text or "").strip())
    if not clean_prompt:
        return {"ok": False, "reason": "empty_prompt", "error": "提示词不能为空"}

    clean_attachments = [str(p) for p in (attachments or []) if str(p or "").strip()]
    clamped_timeout = max(15.0, min(float(timeout_seconds or 180.0), 1200.0))
    total_deadline = time.monotonic() + clamped_timeout

    attempts: list[dict[str, str]] = []
    any_needs_human = False
    all_quota = True
    last_res: dict[str, Any] = {}
    multi_account = len(candidates) > 1

    for idx, acct in enumerate(candidates):
        has_next = idx < len(candidates) - 1
        if multi_account and _is_aistudio_account_exhausted_today(acct):
            attempts.append({"account_id": acct, "status": "skipped", "reason": "quota_exhausted_today"})
            continue

        remaining = total_deadline - time.monotonic()
        if attempts and remaining < 15.0:
            attempts.append({"account_id": acct, "status": "skipped", "reason": "budget_exhausted"})
            all_quota = False
            break

        if not multi_account:
            per_attempt_timeout = clamped_timeout
        elif has_next and remaining >= 45.0:
            # Reserve at least 15s (up to 25% of remaining) so a hanging account can still rotate on timeout
            per_attempt_timeout = min(clamped_timeout, max(30.0, remaining * 0.75))
        else:
            per_attempt_timeout = min(clamped_timeout, max(15.0, remaining))
        res = _run_aistudio_web_single(
            acct=acct,
            clean_prompt=clean_prompt,
            attachments=clean_attachments,
            model=model,
            thinking=thinking,
            timeout_seconds=per_attempt_timeout,
        )
        if res.get("ok"):
            attempts.append({"account_id": acct, "status": "ok"})
            res["account_id"] = acct
            res["attempts"] = attempts
            return res

        reason = str(res.get("reason") or "error")
        attempts.append({"account_id": acct, "status": "failed", "reason": reason})
        last_res = res

        if reason == "quota_exceeded":
            _mark_aistudio_account_exhausted_today(acct)
            if multi_account and has_next:
                with _LOCK:
                    _record_event(
                        "quota_rotate",
                        "https://aistudio.google.com/prompts/new_chat",
                        f"AI Studio 账号 {acct} 今日配额已满，尝试切换下一账号",
                        acct,
                    )
            continue

        all_quota = False
        if res.get("needs_human") or reason in ("auth_required", "login_in_progress"):
            any_needs_human = True

        if not multi_account or reason not in _AISTUDIO_ROTATABLE_FAILURES:
            break

        if has_next:
            with _LOCK:
                _record_event(
                    "account_rotate",
                    "https://aistudio.google.com/prompts/new_chat",
                    f"AI Studio 账号 {acct} 失败（{reason}），尝试切换下一账号",
                    acct,
                )

    if attempts and all_quota:
        return {
            "ok": False,
            "reason": "quota_exceeded",
            "account_id": attempts[-1]["account_id"],
            "error": f"所有 AI Studio 账号（{', '.join(candidates)}）今日免费额度均已用尽",
            "attempts": attempts,
        }

    out = dict(last_res or {"ok": False, "reason": "all_accounts_failed", "error": "所有 AI Studio 账号均执行失败"})
    out["attempts"] = attempts
    if any_needs_human:
        out["needs_human"] = True
    return out
