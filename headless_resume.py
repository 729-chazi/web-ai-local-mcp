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
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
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
_AISTUDIO_QUOTA_EXHAUSTED: dict[str, dict[str, Any]] = {}
_AISTUDIO_QUOTA_LOADED: bool = False
_DEFAULT_AISTUDIO_QUOTA_COOLDOWN_SECONDS: float = 3600.0
_ACTIVITY_HOOK: Callable[..., None] | None = None


def set_activity_hook(callback: Callable[..., None] | None) -> None:
    """Register an optional server activity-monitor callback invoked on AI Studio delegation milestones."""
    global _ACTIVITY_HOOK
    _ACTIVITY_HOOK = callback


_MODE_TAG_LABELS = {
    "visual-acceptance": "视觉验收",
    "verify-and-review": "代码审查",
    "review": "代码审查",
    "verify": "测试核验",
}


def format_delegate_mode_tag(mode: str = "", run_id: str = "") -> str:
    """Return a concise bracketed Chinese tag for monitor summaries when mode or run_id is provided."""
    clean = str(mode or "").strip().lower()
    rid = re.sub(r"[^A-Za-z0-9_-]", "", str(run_id or "").strip())[:8]
    if not clean and not rid:
        return ""
    label = _MODE_TAG_LABELS.get(clean, "复审") if clean else ""
    if label and rid:
        return f"[{label} #{rid}] "
    if label:
        return f"[{label}] "
    return f"[#{rid}] "


def _emit_activity(
    action: str,
    target: str,
    summary: str,
    *,
    status: str = "ok",
    category: str = "mutation",
    project_hint: str = "",
    group_key: str = "",
    duration_ms: int | None = None,
) -> None:
    hook = _ACTIVITY_HOOK
    if hook is None:
        return
    try:
        hook(
            action,
            target,
            summary,
            status=status,
            category=category,
            project_hint=project_hint,
            duration_ms=duration_ms,
            **({"group_key": group_key} if group_key else {}),
        )
    except Exception:
        pass


def _aistudio_quota_cooldown_seconds() -> float:
    raw = str(os.environ.get("MCP_AISTUDIO_QUOTA_COOLDOWN_SECONDS") or "").strip()
    if raw:
        try:
            return max(60.0, min(float(raw), 86400.0))
        except ValueError:
            pass
    return _DEFAULT_AISTUDIO_QUOTA_COOLDOWN_SECONDS
_AISTUDIO_DISABLED_TIERS = frozenset({"aistudio-web"})
_AISTUDIO_ROTATABLE_FAILURES = frozenset(
    {
        "quota_exceeded",
        "permission_denied",
        "generation_failed",
        "auth_required",
        "login_in_progress",
        "run_not_started",
        "ui_not_ready",
        "composer_lost",
        "worker_error",
        "timeout",
        "account_busy",
        "media_terms_required",
        "model_not_set",
        "tools_not_set",
    }
)
# 浏览器层面的偶发故障：整轮换号都失败时再从头试一轮
_AISTUDIO_TRANSIENT_FAILURES = frozenset(
    {"ui_not_ready", "composer_lost", "worker_error", "timeout", "run_not_started", "account_busy"}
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
    for tier_name in ("aistudio-web",):
        entry = tiers.get(tier_name)
        if not isinstance(entry, dict):
            continue
        if str(entry.get("exhaustedDate") or "").strip() == today_pt:
            return True
        if entry.get("exhausted") is True and str(entry.get("date") or "").strip() == today_pt:
            return True
    return False


def _aistudio_quota_file() -> Path:
    return _WATCHER_CONFIG_DIR / "aistudio_quota_exhausted.json"


def _allow_quota_disk_io() -> bool:
    return not ("unittest" in sys.modules and _WATCHER_CONFIG_DIR == _DEFAULT_WATCHER_CONFIG_DIR)


def _load_persisted_aistudio_quota_locked(today_pt: str) -> None:
    global _AISTUDIO_QUOTA_LOADED
    _AISTUDIO_QUOTA_LOADED = True
    if not _allow_quota_disk_io():
        return
    quota_path = _aistudio_quota_file()
    if not quota_path.is_file():
        return
    try:
        raw = json.loads(quota_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(raw, dict):
        return
    now_ts = time.time()
    for acct, entry in raw.items():
        if not isinstance(acct, str):
            continue
        # Legacy string-only entries blocked an account for the whole PT day; ignore so 1h cooldown applies cleanly.
        if not isinstance(entry, dict):
            continue
        if str(entry.get("pt_day") or "") != today_pt:
            continue
        try:
            expires_at = float(entry.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if now_ts < expires_at:
            _AISTUDIO_QUOTA_EXHAUSTED[acct] = {"pt_day": today_pt, "expires_at": expires_at}


def _save_persisted_aistudio_quota_locked(today_pt: str) -> None:
    if not _allow_quota_disk_io():
        return
    try:
        _WATCHER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(_WATCHER_CONFIG_DIR, 0o700)
        except OSError:
            pass
        now_ts = time.time()
        prune = {
            acct: entry
            for acct, entry in _AISTUDIO_QUOTA_EXHAUSTED.items()
            if isinstance(entry, dict)
            and str(entry.get("pt_day") or "") == today_pt
            and now_ts < float(entry.get("expires_at") or 0.0)
        }
        quota_path = _aistudio_quota_file()
        tmp_path = quota_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(prune, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, quota_path)
    except Exception:
        pass


def _is_aistudio_account_exhausted_today(account_id: str) -> bool:
    today_pt = _current_pt_day()
    now_ts = time.time()
    with _LOCK:
        if not _AISTUDIO_QUOTA_LOADED:
            _load_persisted_aistudio_quota_locked(today_pt)
        entry = _AISTUDIO_QUOTA_EXHAUSTED.get(account_id)
        if isinstance(entry, dict):
            if str(entry.get("pt_day") or "") == today_pt and now_ts < float(entry.get("expires_at") or 0.0):
                return True
            _AISTUDIO_QUOTA_EXHAUSTED.pop(account_id, None)
            _save_persisted_aistudio_quota_locked(today_pt)
    return _is_external_aistudio_quota_exhausted(account_id, today_pt)


def _mark_aistudio_account_exhausted_today(account_id: str) -> None:
    today_pt = _current_pt_day()
    expires_at = time.time() + _aistudio_quota_cooldown_seconds()
    with _LOCK:
        if not _AISTUDIO_QUOTA_LOADED:
            _load_persisted_aistudio_quota_locked(today_pt)
        _AISTUDIO_QUOTA_EXHAUSTED[account_id] = {"pt_day": today_pt, "expires_at": expires_at}
        _save_persisted_aistudio_quota_locked(today_pt)


def reset_aistudio_quota_state(clear_disk: bool = False) -> None:
    """Clear AI Studio Web daily quota exhaustion marks (primarily for tests/manual reset)."""
    global _AISTUDIO_QUOTA_LOADED
    with _LOCK:
        _AISTUDIO_QUOTA_EXHAUSTED.clear()
        _AISTUDIO_QUOTA_LOADED = True
        if clear_disk and _allow_quota_disk_io():
            try:
                _aistudio_quota_file().unlink(missing_ok=True)
            except OSError:
                pass


def _resolve_aistudio_account_order(requested_account: str = "") -> list[str]:
    """Resolve ordered candidate account IDs for AI Studio Web multi-account rotation.

    Precedence:
    1. Explicit non-empty `requested_account` (other than "auto") -> single validated account.
    2. `MCP_AISTUDIO_ACCOUNTS` env var (comma-separated account IDs).
    3. `<LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR>/accounts.json` (enabled accounts without aistudio-web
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
                    account_order = data.get("accountOrder")
                    if isinstance(account_order, list):
                        for raw_id in account_order:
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


def _terminate_worker_proc(proc: subprocess.Popen[str] | None) -> None:
    """Safely shut down a specific worker process without interleaving stdin JSON."""
    if proc is None or proc.poll() is not None:
        return
    # Only write graceful shutdown JSON when we can serialize stdin access;
    # otherwise go straight to SIGTERM so we never corrupt an in-flight JSON line.
    acquired = _RPC_WRITE_LOCK.acquire(blocking=False)
    try:
        if acquired:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.write(json.dumps({"id": "stop", "cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
            except Exception:
                pass
    finally:
        if acquired:
            _RPC_WRITE_LOCK.release()
    try:
        # 给工作进程足够时间先关掉它开的无头 Chrome；太早强杀会留下没人管的 Chrome 一直占着号的资料夹
        proc.wait(timeout=10)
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
    _forget_sessions_of_locked(proc)
    return proc


def _forget_sessions_of_locked(proc: subprocess.Popen[str] | None) -> None:
    """工作进程没了，它里面留着的追问对话也跟着没了：清掉并放开这些号。Caller holds _LOCK."""
    for sid, sess in list(_AISTUDIO_SESSIONS.items()):
        if sess.get("proc") is proc or proc is None:
            _AISTUDIO_SESSIONS.pop(sid, None)
            acct = str(sess.get("account_id") or "")
            n = _AISTUDIO_BUSY.get(acct, 0) - 1
            if n > 0:
                _AISTUDIO_BUSY[acct] = n
            else:
                _AISTUDIO_BUSY.pop(acct, None)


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


# ---- 与无头浏览器工作进程的多路调用 ----
# 工作进程按号各排各的队，可以同时跑三个号；这里用一条读线程按 id 把回复分给各自的调用方，
# 写入单独加锁，等待回复时不再占着整条通道，所以不同号的任务能并行。
_RPC_WRITE_LOCK = threading.Lock()
_RPC_PENDING_LOCK = threading.Lock()
_RPC_PENDING: dict[str, dict[str, Any]] = {}
_RPC_READER_FOR: subprocess.Popen[str] | None = None


def _rpc_reader_loop(proc: subprocess.Popen[str]) -> None:
    global _RPC_READER_FOR
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            rid = str(obj.get("id") or "")
            with _RPC_PENDING_LOCK:
                slot = _RPC_PENDING.get(rid)
                if slot is not None:
                    slot["res"] = obj
                    slot["event"].set()
            if slot is None and obj.get("session_id"):
                # 调用方已经超时走了，工作进程却在之后留下了对话：没人会再用它，马上关掉放开这个号
                threading.Thread(
                    target=_close_orphan_session, args=(proc, str(obj["session_id"])), daemon=True
                ).start()
    except Exception:
        pass
    finally:
        # 工作进程退出：还在等它回复的调用全部当失败放行，它里面留着的追问对话也一并作废
        with _RPC_PENDING_LOCK:
            for slot in _RPC_PENDING.values():
                if slot.get("proc") is proc and not slot["event"].is_set():
                    slot["res"] = None
                    slot["event"].set()
        with _LOCK:
            if _RPC_READER_FOR is proc:
                _RPC_READER_FOR = None
            _forget_sessions_of_locked(proc)


def _close_orphan_session(proc: subprocess.Popen[str], session_id: str) -> None:
    try:
        _worker_rpc({"cmd": "aistudio_close", "session_id": session_id}, 20.0, proc=proc)
    except Exception:
        pass


def _start_rpc_reader_locked(proc: subprocess.Popen[str]) -> None:
    """Caller holds _LOCK."""
    global _RPC_READER_FOR
    if _RPC_READER_FOR is proc:
        return
    _RPC_READER_FOR = proc
    threading.Thread(target=_rpc_reader_loop, args=(proc,), daemon=True, name="worker-rpc-reader").start()


class _AccountBusy(RuntimeError):
    """The account's login window is being opened; nothing was sent to the worker."""


def _worker_rpc(
    payload: dict[str, Any],
    timeout_s: float,
    proc: subprocess.Popen[str] | None = None,
    guard_account: str = "",
) -> dict[str, Any]:
    """Send one JSON command to the worker and wait for the reply with the same id.

    guard_account: refuse (RuntimeError "account_busy") when that account's login window is being opened; the
    check and the write happen under the same lock that _login_window takes, so a task either reaches the worker
    queue before close_account or sees the flag.

    Raises TimeoutError when no reply arrives in time (the worker keeps running: other accounts may be busy
    in it), RuntimeError when the worker is gone or the pipe is broken.
    """
    with _LOCK:
        if proc is None:
            proc = _ensure_worker_locked()
        elif proc.poll() is not None:
            # 调用方指定的工作进程已经退出：不偷偷换一个新的，免得对着不认识这次任务的新进程发命令
            raise RuntimeError("无头浏览器工作进程意外退出")
        _start_rpc_reader_locked(proc)
    rid = str(payload.get("id") or uuid.uuid4().hex[:10])
    payload = {**payload, "id": rid}
    slot: dict[str, Any] = {"event": threading.Event(), "res": None, "proc": proc}
    with _RPC_PENDING_LOCK:
        _RPC_PENDING[rid] = slot
    try:
        if proc.poll() is not None:
            raise RuntimeError("无头浏览器工作进程意外退出")
        if proc.stdin is None:
            raise RuntimeError("无头浏览器工作进程管道不可用")
        with _RPC_WRITE_LOCK:
            if guard_account and _login_launching(guard_account):
                raise _AccountBusy(guard_account)
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        if not slot["event"].wait(timeout_s):
            raise TimeoutError(f"无头浏览器超过 {int(timeout_s)} 秒未响应")
        res = slot["res"]
        if not isinstance(res, dict):
            raise RuntimeError("无头浏览器工作进程意外退出")
        return res
    finally:
        with _RPC_PENDING_LOCK:
            _RPC_PENDING.pop(rid, None)


def _drop_dead_worker(proc: subprocess.Popen[str] | None) -> None:
    """Only a dead or pipe-broken worker is detached; a slow one is left alone for the other accounts."""
    if proc is None:
        return
    with _LOCK:
        detached = _detach_worker_locked(expected_proc=proc)
    if detached is not None:
        _terminate_worker_proc(detached)


def _cleanup_on_exit() -> None:
    _POLLER_STOP.set()
    with _LOCK:
        proc = _detach_worker_locked()
    _terminate_worker_proc(proc)


atexit.register(_cleanup_on_exit)


_DEFAULT_WATCHER_CONFIG_DIR = Path.home() / ".gemini-local-mcp"
_WATCHER_CONFIG_DIR = _DEFAULT_WATCHER_CONFIG_DIR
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
            (s for s in _WATCHED_SESSIONS.values() if s.get("url") and not s.get("ephemeral_delegate")),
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


_DELEGATE_TERMINAL_STATES = frozenset({"passed", "failed", "needs_human", "cancelled"})


def _is_delegate_task_active(task_id: str) -> bool:
    tid = str(task_id or "").strip()
    if not tid:
        return False
    try:
        import task_bus

        rec = task_bus.get_task(tid)
        if not isinstance(rec, dict):
            return False
        return str(rec.get("state") or "") not in _DELEGATE_TERMINAL_STATES
    except Exception:
        return False


def _register_delegate_watch(
    url: str,
    *,
    task_id: str,
    account_id: str,
    lock_model: str,
    mode: str = "",
    run_id: str = "",
    project_hint: str = "",
) -> None:
    """Register an active delegated Gemini conversation for transient permission auto-approve & nudge polling."""
    try:
        norm_url = _validate_gemini_url(url)
    except Exception:
        return
    m = _GEMINI_URL_RE.match(norm_url)
    if not m or len(m.group(1)) < 6:
        return
    tid = str(task_id or "").strip()
    if not tid:
        return
    now = time.time()
    with _LOCK:
        _WATCHED_SESSIONS[norm_url] = {
            "url": norm_url,
            "title": f"Delegate {tid}",
            "account_id": str(account_id or "").strip(),
            "unregistered_email": "",
            "last_seen": int(now),
            "last_resumed_at": 0,
            "last_checked_at": 0,
            "last_fingerprint": "",
            "last_status": "delegate_watching",
            "resuming_started_at": 0.0,
            "resume_count": 0,
            "idle_streak": 0,
            "lock_model": str(lock_model or "").strip(),
            "ephemeral_delegate": True,
            "delegate_task_id": tid,
            "delegate_mode": str(mode or "").strip(),
            "delegate_run_id": str(run_id or "").strip(),
            "project_hint": str(project_hint or "").strip(),
            "delegate_nudge_count": 0,
            "delegate_max_nudges": 6,
            "delegate_last_nudge_at": 0.0,
            "delegate_dispatched_at": now,
            "next_poll_at": now + 6.0,
        }
        _ensure_poller_thread_locked()


def _watcher_poll_loop() -> None:
    """Proactively poll active Gemini session URLs in headless Chrome even when desktop Chrome is hidden."""
    while not _POLLER_STOP.wait(_POLL_INTERVAL_SECONDS):
        now = time.time()
        with _LOCK:
            stale_delegates = [
                u
                for u, s in _WATCHED_SESSIONS.items()
                if s.get("delegate_task_id") and not _is_delegate_task_active(str(s.get("delegate_task_id") or ""))
            ]
            for u in stale_delegates:
                _WATCHED_SESSIONS.pop(u, None)

            candidates = [
                (
                    int(s.get("last_checked_at") or 0),
                    -int(s.get("last_seen") or 0),
                    str(s.get("url") or ""),
                    bool(s.get("delegate_task_id")),
                )
                for s in _WATCHED_SESSIONS.values()
                if s.get("url")
                and (_ENABLED or bool(s.get("delegate_task_id")))
                and (now - float(s.get("last_seen") or 0)) <= _POLL_SESSION_MAX_AGE_SECONDS
                and now >= float(s.get("next_poll_at") or 0.0)
            ]
        if not candidates:
            continue
        candidates.sort()
        for _, _, url, is_delegate_sess in candidates[:_POLL_MAX_SESSIONS_PER_TICK]:
            if _POLLER_STOP.is_set():
                break
            with _LOCK:
                if not _ENABLED and not is_delegate_sess:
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


# 正在关无头实例、拉起可见登录窗口的号：这段时间里别的任务不许再用它，免得抢同一个浏览器资料夹
_LOGIN_LAUNCHING: set[str] = set()
# 每个号开过几次登录窗口：任务开始和结束时次数不同，说明中间开过登录窗口、它留的对话已被关掉
_LOGIN_EPOCH: dict[str, int] = {}


class _login_window:
    def __init__(self, acct: str) -> None:
        self.acct = acct

    def __enter__(self) -> None:
        # 和 _worker_rpc 的写入用同一把锁：已经写进工作进程的任务排在 close_account 前面，没写进去的会看到标记
        with _RPC_WRITE_LOCK, _LOCK:
            _LOGIN_LAUNCHING.add(self.acct)
            _LOGIN_EPOCH[self.acct] = _LOGIN_EPOCH.get(self.acct, 0) + 1

    def __exit__(self, *exc: Any) -> None:
        with _LOCK:
            _LOGIN_LAUNCHING.discard(self.acct)


def _login_launching(acct: str) -> bool:
    with _LOCK:
        return acct in _LOGIN_LAUNCHING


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

    # _WORKER_IO_LOCK 只防双击并发拉起多个可见登录窗口；别的任务靠 _login_window：
    # 窗口期内它们发不进工作进程（见 _worker_rpc 的 guard_account），已经发进去的排在 close_account 前面先跑完。
    already_open = False
    with _WORKER_IO_LOCK, _login_window(target_account):
        with _LOCK:
            proc = _WORKER_PROC if (_WORKER_PROC is not None and _WORKER_PROC.poll() is None) else None

        if proc is not None:
            try:
                resp_obj = _worker_rpc({"cmd": "close_account", "account_id": target_account}, 10.0, proc=proc)
                if not resp_obj.get("ok"):
                    raise RuntimeError("close_account_failed")
            except TimeoutError:
                pass  # 慢不等于坏：别的号可能正在这个工作进程里跑
            except Exception:
                _drop_dead_worker(proc)
            # 工作进程关浏览器时已把这个号留着的对话关掉，这边的记录也一起清掉
            with _LOCK:
                for sid, sess in list(_AISTUDIO_SESSIONS.items()):
                    if sess.get("account_id") == target_account:
                        _AISTUDIO_SESSIONS.pop(sid, None)
                        n = _AISTUDIO_BUSY.get(target_account, 0) - 1
                        if n > 0:
                            _AISTUDIO_BUSY[target_account] = n
                        else:
                            _AISTUDIO_BUSY.pop(target_account, None)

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
        existing_sess = _WATCHED_SESSIONS.get(norm_url)
        is_delegate_sess = bool(existing_sess and existing_sess.get("delegate_task_id"))
        if not _ENABLED and not is_delegate_sess:
            return {"ok": False, "reason": "watcher_disabled", "message": "无头后台续接守护未开启"}
        if is_delegate_sess and not _is_delegate_task_active(str(existing_sess.get("delegate_task_id") or "")):
            _WATCHED_SESSIONS.pop(norm_url, None)
            return {"ok": True, "reason": "delegate_done"}
        sess = existing_sess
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
        if target_account in _LOGIN_LAUNCHING:
            return {"ok": False, "reason": "login_in_progress", "account_id": target_account}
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

    delegate_tid = ""
    delegate_prompt = ""
    with _LOCK:
        sess_ref = _WATCHED_SESSIONS.get(norm_url)
        if sess_ref and sess_ref.get("delegate_task_id"):
            tid = str(sess_ref.get("delegate_task_id") or "").strip()
            if tid and _is_delegate_task_active(tid):
                nudge_count = int(sess_ref.get("delegate_nudge_count") or 0)
                max_nudges = int(sess_ref.get("delegate_max_nudges") or 6)
                last_touch = max(
                    float(sess_ref.get("delegate_dispatched_at") or 0.0),
                    float(sess_ref.get("delegate_last_nudge_at") or 0.0),
                    float(sess_ref.get("last_resumed_at") or 0.0),
                )
                if nudge_count < max_nudges and (now - last_touch) >= 35.0:
                    delegate_tid = tid
                    delegate_prompt = (
                        f"请继续完成委派任务 {tid} 的核查；如已核查完毕请立即调用 "
                        f"report_task_done(task_id=\"{tid}\", ...) 回传 ≤8 KiB 结构化 JSON 报告；"
                        "若本轮工具调用次数受限尚未查完，请在回复末尾单独一行输出 [NEED_MCP_RESUME]。"
                    )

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
    if delegate_tid:
        cmd_payload["delegate_task_id"] = delegate_tid
        cmd_payload["delegate_prompt"] = delegate_prompt

    try:
        res = _worker_rpc(cmd_payload, _WORKER_RPC_TIMEOUT_SECONDS, proc=proc, guard_account=target_account)
    except _AccountBusy:
        with _LOCK:
            if norm_url in _WATCHED_SESSIONS:
                _WATCHED_SESSIONS[norm_url]["resuming_started_at"] = 0.0
                _WATCHED_SESSIONS[norm_url]["last_status"] = "login_in_progress"
        return {"ok": False, "reason": "login_in_progress", "account_id": target_account}
    except Exception as exc:
        err_text = redact_secrets(str(exc))
        with _LOCK:
            _LAST_ERROR = err_text
            if norm_url in _WATCHED_SESSIONS:
                _WATCHED_SESSIONS[norm_url]["last_status"] = f"error: {err_text[:80]}"
                _WATCHED_SESSIONS[norm_url]["resuming_started_at"] = 0.0
            _record_event("error", norm_url, f"无头续接失败：{err_text}", target_account)
        if not isinstance(exc, TimeoutError):
            _drop_dead_worker(proc)
        return {"ok": False, "reason": "worker_error", "error": err_text}

    delegate_activity: tuple[str, str, str, str] | None = None
    with _LOCK:
        sess = _WATCHED_SESSIONS.get(norm_url)
        reason_code = str(res.get("reason") or "")
        worker_fp = str(res.get("fingerprint") or "").strip()[:320]
        is_delegate = bool(sess and sess.get("delegate_task_id"))
        d_tid = str((sess or {}).get("delegate_task_id") or "")
        d_proj = str((sess or {}).get("project_hint") or "")
        d_tag = format_delegate_mode_tag(
            str((sess or {}).get("delegate_mode") or ""),
            str((sess or {}).get("delegate_run_id") or "") or d_tid[-4:],
        )
        if sess is not None:
            sess["last_checked_at"] = int(time.time())
            sess["resuming_started_at"] = 0.0

        if res.get("ok") and reason_code in ("resumed", "delegate_nudged"):
            _TOTAL_RESUMED += 1
            if sess is not None:
                now_f = time.time()
                sess["last_resumed_at"] = int(now_f)
                sess["next_poll_at"] = (now_f + 35.0) if sess.get("delegate_task_id") else 0.0
                sess["idle_streak"] = 0
                final_fp = worker_fp or fp
                if final_fp:
                    sess["last_fingerprint"] = final_fp
                sess["last_status"] = reason_code
                sess["last_error"] = ""
                sess["resume_count"] = int(sess.get("resume_count") or 0) + 1
                if reason_code == "delegate_nudged":
                    sess["delegate_nudge_count"] = int(sess.get("delegate_nudge_count") or 0) + 1
                    sess["delegate_last_nudge_at"] = now_f
            _refresh_global_last_error_locked()
            _save_watcher_config_locked()
            if reason_code == "delegate_nudged":
                _record_event("resumed", norm_url, f"委派任务未完成，已催办续查（账号 {target_account}）", target_account)
                if d_tid:
                    delegate_activity = (
                        d_tid,
                        f"{d_tag}Gemini 网页端委派任务未完成，已催办续查（账号 {target_account}）",
                        "ok",
                        d_proj,
                    )
            else:
                mode_txt = "后台主动巡检并已自动续接" if is_poll else "无头后台已自动续接"
                _record_event("resumed", norm_url, f"{mode_txt}（账号 {target_account}）", target_account)
        elif res.get("ok") and reason_code == "approved_permission":
            if sess is not None:
                sess["last_status"] = "approved_permission"
                sess["last_error"] = ""
                sess["idle_streak"] = 0
                sess["next_poll_at"] = time.time() + 15.0
            _refresh_global_last_error_locked()
            btn_lbl = str(res.get("label") or "允许")
            _record_event("resumed", norm_url, f"已自动点击权限弹窗「{btn_lbl}」（账号 {target_account}）", target_account)
            if is_delegate and d_tid:
                delegate_activity = (
                    d_tid,
                    f"{d_tag}已自动点击 Gemini 网页端权限弹窗「{btn_lbl}」（账号 {target_account}）",
                    "ok",
                    d_proj,
                )
        elif reason_code == "login_in_progress":
            if sess is not None:
                sess["last_status"] = "login_in_progress"
                sess["last_error"] = ""
                sess["next_poll_at"] = time.time() + _POLL_LOGIN_BACKOFF_SECONDS
            _refresh_global_last_error_locked()
        elif reason_code == "already_resumed" or (is_poll and reason_code in ("idle", "still_generating", "draft_present")):
            if sess is not None:
                sess["last_error"] = ""
                if sess.get("delegate_task_id"):
                    sess["last_status"] = reason_code
                    sess["idle_streak"] = 0
                    sess["next_poll_at"] = time.time() + 20.0
                elif reason_code == "still_generating":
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
            if is_delegate and d_tid:
                delegate_activity = (
                    d_tid,
                    f"{d_tag}Gemini 网页端巡检未续接：{reason}",
                    "error",
                    d_proj,
                )

    if delegate_activity is not None:
        dtid, dsummary, dstatus, dhint = delegate_activity
        _emit_activity("delegate_task", dtid, dsummary, status=dstatus, category="mutation", project_hint=dhint)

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
    mode: str = "",
    run_id: str = "",
    project_hint: str = "",
) -> dict[str, Any]:
    """Dispatch a delegated task (with optional local file attachments) to Gemini Web via headless Chrome CDP."""
    tid_clean = str(task_id or "").strip()
    mode_tag = format_delegate_mode_tag(mode, run_id or tid_clean[-4:])
    explicit_req = str(account_id or "").strip()
    explicit_pinned = bool(explicit_req and explicit_req.lower() != "auto")
    try:
        first_acct = _validate_account_id(explicit_req if explicit_pinned else _DEFAULT_ACCOUNT_ID)
    except ValueError as exc:
        return {"ok": False, "reason": "invalid_account", "error": redact_secrets(str(exc))}
    # 有的账号只许用在 AI Studio、不许用 Gemini 网页（例如没装本机 MCP 扩展或主人不让碰）：
    # 显式点名就拒绝，没点名就按默认号优先并允许在发前受阻时自动切到下一个允许账号
    excluded = _gemini_web_excluded_accounts()
    if explicit_pinned:
        if first_acct in excluded:
            return {
                "ok": False,
                "reason": "account_excluded",
                "error": f"账号 {first_acct} 已设为不用于 Gemini 网页（MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS）",
            }
        candidates = [first_acct]
    else:
        candidates: list[str] = []
        if first_acct not in excluded:
            candidates.append(first_acct)
        for cand in _resolve_aistudio_account_order():
            if cand not in excluded and cand not in candidates:
                candidates.append(cand)
        if not candidates:
            return {"ok": False, "reason": "account_excluded", "error": "没有可用于 Gemini 网页的账号"}

    effective_lock_model = _resolve_effective_lock_model(_normalize_explicit_lock_model(lock_model))
    clean_attachments = [str(p) for p in (attachments or []) if str(p or "").strip()]
    clean_mention = str(mention or "Web AI Local MCP").strip() or "Web AI Local MCP"
    clean_prompt = str(prompt_text or "").strip()

    def _is_presend_rotatable(result: dict[str, Any]) -> bool:
        reason = str(result.get("reason") or "")
        if reason in ("account_busy", "auth_required", "login_in_progress", "no_composer"):
            return True
        if (
            reason == "model_lock_blocked"
            and str(result.get("status") or "") in ("no_picker", "quota_exhausted", "option_not_found")
            and str(result.get("submission_state") or "") == "not_sent"
        ):
            return True
        if (
            reason == "thinking_not_high"
            and str(result.get("submission_state") or "") == "not_sent"
        ):
            return True
        return False

    last_res: dict[str, Any] = {}
    for idx, acct in enumerate(candidates):
        has_next = idx + 1 < len(candidates)
        if _login_launching(acct):
            res: dict[str, Any] = {"ok": False, "reason": "account_busy", "error": "这个号正在打开登录窗口", "account_id": acct}
        else:
            proc = None
            try:
                with _LOCK:
                    proc = _ensure_worker_locked()
            except Exception as exc:
                err_text = redact_secrets(str(exc))
                with _LOCK:
                    _record_event("error", "https://gemini.google.com/app", f"无头浏览器启动失败：{err_text}", acct)
                return {"ok": False, "reason": "worker_unavailable", "error": err_text}

            cmd_payload = {
                "id": uuid.uuid4().hex[:10],
                "cmd": "dispatch",
                "task_id": tid_clean,
                "prompt_text": clean_prompt,
                "mention": clean_mention,
                "attachments": clean_attachments,
                "account_id": acct,
                "lock_model": effective_lock_model,
            }
            try:
                res = _worker_rpc(cmd_payload, 125.0, proc=proc, guard_account=acct)
            except _AccountBusy:
                res = {"ok": False, "reason": "account_busy", "error": "这个号正在打开登录窗口", "account_id": acct}
            except Exception as exc:
                err_text = redact_secrets(str(exc))
                with _LOCK:
                    _record_event("error", "https://gemini.google.com/app", f"委派投递失败：{err_text}", acct)
                if not isinstance(exc, TimeoutError):
                    _drop_dead_worker(proc)
                return {"ok": False, "reason": "worker_error", "error": err_text}

        if res.get("error"):
            res["error"] = redact_secrets(str(res["error"]))
        res["account_id"] = acct
        if res.get("ok"):
            chat_url = str(res.get("chatUrl") or "https://gemini.google.com/app")
            concrete = bool(_GEMINI_URL_RE.match(chat_url))
            with _LOCK:
                _record_event(
                    "dispatched",
                    chat_url,
                    f"已通过 CDP 投递委派任务 {task_id}（账号 {acct}，附件 {res.get('attachedCount', 0)}）",
                    acct,
                )
            model_desc = f"，锁定 {effective_lock_model}" if effective_lock_model and effective_lock_model != "off" else ""
            _emit_activity(
                "delegate_task",
                tid_clean,
                (
                    f"{mode_tag}CDP 已投递到 {acct}{model_desc}（会话={chat_url}，已挂接轮询）"
                    if concrete
                    else f"{mode_tag}CDP 投递完成但未取得具体会话链接（url={chat_url}，账号={acct}）"
                ),
                status="ok" if concrete else "error",
                category="mutation",
                project_hint=project_hint,
            )
            _register_delegate_watch(
                chat_url,
                task_id=tid_clean,
                account_id=acct,
                lock_model=effective_lock_model,
                mode=mode,
                run_id=run_id or tid_clean[-4:],
                project_hint=project_hint,
            )
            return res

        last_res = res
        err_brief = str(res.get("error") or res.get("reason") or "error")[:120]
        if has_next and _is_presend_rotatable(res):
            next_acct = candidates[idx + 1]
            _emit_activity(
                "delegate_task",
                tid_clean,
                f"{mode_tag}CDP 投递前受阻（账号={acct}，原因={err_brief}），自动切换账号 {next_acct} 重试",
                status="error",
                category="mutation",
                project_hint=project_hint,
            )
            continue

        _emit_activity(
            "delegate_task",
            tid_clean,
            f"{mode_tag}CDP 投递失败（账号={acct}，原因={err_brief}）",
            status="error",
            category="mutation",
            project_hint=project_hint,
        )
        return res
    return last_res


def _run_aistudio_web_single(
    *,
    acct: str,
    clean_prompt: str,
    attachments: list[str],
    model: str,
    thinking: str,
    timeout_seconds: float,
    keep_session: bool = False,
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
        "keep_session": bool(keep_session),
    }

    if _login_launching(acct):
        return {"ok": False, "reason": "account_busy", "error": "这个号正在打开登录窗口", "account_id": acct}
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
        res = _worker_rpc(cmd_payload, clamped_timeout + 25.0, proc=proc, guard_account=acct)
    except _AccountBusy:
        return {"ok": False, "reason": "account_busy", "error": "这个号正在打开登录窗口", "account_id": acct}
    except Exception as exc:
        err_text = redact_secrets(str(exc))
        with _LOCK:
            _record_event("error", "https://aistudio.google.com/prompts/new_chat", f"AI Studio 网页端调用失败：{err_text}", acct)
        if not isinstance(exc, TimeoutError):
            _drop_dead_worker(proc)
        return {"ok": False, "reason": "worker_error", "error": err_text, "account_id": acct}
    else:
        if res.get("session_id"):
            res["_proc"] = proc  # 留着的对话记在真正跑它的那个工作进程上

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


# ---- 并行与追问对话 ----
# 同时跑的任务各占一个号；留着追问的对话一直占着它的号，直到关掉或空闲超时
_AISTUDIO_BUSY: dict[str, int] = {}
_AISTUDIO_SESSIONS: dict[str, dict[str, Any]] = {}
_AISTUDIO_SESSION_IDLE_SECONDS = 11 * 60  # 比工作进程的 10 分钟回收略长


def _aistudio_busy_add(acct: str, delta: int) -> None:
    with _LOCK:
        n = _AISTUDIO_BUSY.get(acct, 0) + delta
        if n > 0:
            _AISTUDIO_BUSY[acct] = n
        else:
            _AISTUDIO_BUSY.pop(acct, None)


def _expire_stale_sessions_locked() -> None:
    if not _AISTUDIO_SESSIONS:
        return
    now = time.monotonic()
    for sid, sess in list(_AISTUDIO_SESSIONS.items()):
        owner = sess.get("proc")
        dead = owner is not None and owner.poll() is not None
        if dead or now - float(sess.get("last_used") or 0) > _AISTUDIO_SESSION_IDLE_SECONDS:
            _AISTUDIO_SESSIONS.pop(sid, None)
            acct = str(sess.get("account_id") or "")
            n = _AISTUDIO_BUSY.get(acct, 0) - 1
            if n > 0:
                _AISTUDIO_BUSY[acct] = n
            else:
                _AISTUDIO_BUSY.pop(acct, None)


def _order_by_idle(candidates: list[str]) -> list[str]:
    """空着的号排前面，原有先后不变；全都在忙时原样返回，由工作进程按号排队。"""
    with _LOCK:
        _expire_stale_sessions_locked()
        busy = {a for a, n in _AISTUDIO_BUSY.items() if n > 0}
    return [a for a in candidates if a not in busy] + [a for a in candidates if a in busy]


def _reserve_next_account(candidates: list[str]) -> str:
    """在锁里挑第一个空着的号（都忙就挑第一个）并立刻记为在用。"""
    with _LOCK:
        _expire_stale_sessions_locked()
        pick = next((a for a in candidates if _AISTUDIO_BUSY.get(a, 0) <= 0), candidates[0])
        _AISTUDIO_BUSY[pick] = _AISTUDIO_BUSY.get(pick, 0) + 1
    return pick


def _wait_for_idle_account(candidates: list[str], deadline: float, max_wait: float = 300.0) -> None:
    """全部号都在忙时最多等 max_wait 秒，等出一个未耗尽配额的空号再开始，免得排在忙号后面干等。"""
    def _ready_or_none_usable() -> bool:
        usable = [a for a in candidates if not _is_aistudio_account_exhausted_today(a)]
        if not usable:
            return True
        with _LOCK:
            _expire_stale_sessions_locked()
            return any(_AISTUDIO_BUSY.get(a, 0) <= 0 for a in usable)

    if _ready_or_none_usable():
        return
    stop = min(deadline - 30.0, time.monotonic() + max_wait)
    while time.monotonic() < stop:
        time.sleep(1.0)
        if _ready_or_none_usable():
            return


def run_aistudio_web_task(
    *,
    prompt_text: str,
    attachments: list[str] | None = None,
    account_id: str = "",
    model: str = "Pro",
    thinking: str = "high",
    timeout_seconds: float = 180.0,
    keep_session: bool = False,
    project_hint: str = "",
    group_key: str = "",
    mode: str = "",
    run_id: str = "",
    fail_fast_if_busy: bool = False,
) -> dict[str, Any]:
    """Execute a prompt on aistudio.google.com Web UI with multi-account rotation.

    Browser-level transient failures get one more full rotation while time remains (unless fail_fast_if_busy=True).
    keep_session=True keeps the chat page open and returns session_id for aistudio_followup().
    """
    mode_tag = format_delegate_mode_tag(mode, run_id)
    deadline = time.monotonic() + max(15.0, min(float(timeout_seconds or 180.0), 1200.0))
    res = _run_aistudio_web_rotation(
        prompt_text=prompt_text,
        attachments=attachments,
        account_id=account_id,
        model=model,
        thinking=thinking,
        timeout_seconds=timeout_seconds,
        keep_session=keep_session,
        project_hint=project_hint,
        group_key=group_key,
        mode=mode,
        run_id=run_id,
        fail_fast_if_busy=fail_fast_if_busy,
    )
    attempts = res.get("attempts") or []
    # 额度用完的号不算：剩下的号均为可重试的临时故障时再整轮试一次
    tried = [a for a in attempts if a.get("status") == "failed" and a.get("reason") != "quota_exceeded"]
    remaining = deadline - time.monotonic()
    if (
        not fail_fast_if_busy
        and not res.get("ok")
        and not res.get("needs_human")
        and tried
        and all(str(a.get("reason") or "") in _AISTUDIO_TRANSIENT_FAILURES for a in tried)
        and remaining >= 90.0
    ):
        skipped_quota = sum(
            1 for a in attempts if a.get("status") == "skipped" and a.get("reason") == "quota_exhausted_today"
        )
        tried_desc = ", ".join(f"{a.get('account_id') or '?'}:{a.get('reason') or 'error'}" for a in tried)
        skip_part = f"；配额冷却跳过 {skipped_quota} 个号" if skipped_quota else ""
        retry_msg = f"AI Studio 首轮未发出（{tried_desc}{skip_part}），发起第二轮重试"
        with _LOCK:
            _record_event(
                "account_rotate",
                "https://aistudio.google.com/prompts/new_chat",
                retry_msg,
                "",
            )
        _emit_activity(
            "delegate_aistudio_web",
            f"{model}/{thinking}",
            f"{mode_tag}{retry_msg}",
            status="ok",
            project_hint=project_hint,
            group_key=group_key,
        )
        retry = _run_aistudio_web_rotation(
            prompt_text=prompt_text,
            attachments=attachments,
            account_id=account_id,
            model=model,
            thinking=thinking,
            timeout_seconds=remaining,
            keep_session=keep_session,
            project_hint=project_hint,
            group_key=group_key,
            mode=mode,
            run_id=run_id,
            fail_fast_if_busy=fail_fast_if_busy,
        )
        retry["attempts"] = attempts + list(retry.get("attempts") or [])
        return retry
    return res


def aistudio_followup(
    *, session_id: str, prompt_text: str, timeout_seconds: float = 600.0, attachments: list[str] | None = None
) -> dict[str, Any]:
    """Send one more turn into a kept AI Studio chat (same account, same conversation), optionally with images."""
    sid = str(session_id or "").strip()
    with _LOCK:
        _expire_stale_sessions_locked()
        sess = _AISTUDIO_SESSIONS.get(sid)
    if not sess:
        return {"ok": False, "reason": "session_gone", "error": "这个追问对话已经关掉或过期"}
    clean_prompt = redact_secrets(str(prompt_text or "").strip())
    if not clean_prompt:
        return {"ok": False, "reason": "empty_prompt", "error": "追问内容不能为空"}
    clamped = max(15.0, min(float(timeout_seconds or 600.0), 1200.0))
    acct = str(sess.get("account_id") or "")
    owner = sess.get("proc")
    if owner is None or owner.poll() is not None:
        _forget_session(sid)
        return {"ok": False, "reason": "session_gone", "error": "留着对话的浏览器进程已经退出", "account_id": acct}
    try:
        res = _worker_rpc(
            {
                "cmd": "aistudio_followup",
                "session_id": sid,
                "prompt_text": clean_prompt,
                "timeout_ms": int(clamped * 1000),
                "attachments": [str(p) for p in (attachments or []) if str(p or "").strip()][:6],
            },
            clamped + 25.0,
            proc=owner,
        )
    except TimeoutError as exc:
        res = {"ok": False, "reason": "timeout", "error": redact_secrets(str(exc))}
    except Exception as exc:
        res = {"ok": False, "reason": "worker_error", "error": redact_secrets(str(exc))}
        _drop_dead_worker(owner)
    if res.get("reason") == "quota_exceeded":
        _mark_aistudio_account_exhausted_today(acct)
    if res.get("ok") or (res.get("keep_session") and res.get("reason") == "media_terms_required"):
        # 只是图没挂上（上传条款没确认）：对话还能用，留着让调用方不带图再问
        with _LOCK:
            if sid in _AISTUDIO_SESSIONS:
                _AISTUDIO_SESSIONS[sid]["last_used"] = time.monotonic()
    else:
        # 追问失败后这页对话不再可靠：让工作进程关掉它，再放开这个号
        aistudio_close_session(session_id=sid)
    if res.get("error"):
        res["error"] = redact_secrets(str(res["error"]))
    if res.get("text"):
        res["text"] = redact_secrets(str(res["text"]))
    res["account_id"] = acct
    return res


def _forget_session(sid: str) -> None:
    with _LOCK:
        sess = _AISTUDIO_SESSIONS.pop(sid, None)
    if sess:
        _aistudio_busy_add(str(sess.get("account_id") or ""), -1)


def aistudio_close_session(*, session_id: str) -> dict[str, Any]:
    sid = str(session_id or "").strip()
    with _LOCK:
        sess = _AISTUDIO_SESSIONS.get(sid)
    if not sess:
        return {"ok": True, "closed": False}
    owner = sess.get("proc")
    res: dict[str, Any] = {"ok": True, "closed": False}
    if owner is not None and owner.poll() is None:
        try:
            res = _worker_rpc({"cmd": "aistudio_close", "session_id": sid}, 20.0, proc=owner)
        except Exception as exc:
            res = {"ok": False, "reason": "worker_error", "error": redact_secrets(str(exc))}
    _forget_session(sid)
    return res


def _run_aistudio_web_rotation(
    *,
    prompt_text: str,
    attachments: list[str] | None = None,
    account_id: str = "",
    model: str = "Pro",
    thinking: str = "high",
    timeout_seconds: float = 180.0,
    keep_session: bool = False,
    project_hint: str = "",
    group_key: str = "",
    mode: str = "",
    run_id: str = "",
    fail_fast_if_busy: bool = False,
) -> dict[str, Any]:
    """One pass over the accounts (idle ones first)."""
    mode_tag = format_delegate_mode_tag(mode, run_id)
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
    if len(candidates) > 1 and not fail_fast_if_busy:
        _wait_for_idle_account(candidates, total_deadline)

    attempts: list[dict[str, str]] = []
    any_needs_human = False
    auth_required_accounts: list[str] = []
    all_quota = True
    last_res: dict[str, Any] = {}
    multi_account = len(candidates) > 1
    remaining_accts = list(candidates)

    while remaining_accts:
        if fail_fast_if_busy:
            with _LOCK:
                _expire_stale_sessions_locked()
                idle_pick = next((a for a in remaining_accts if _AISTUDIO_BUSY.get(a, 0) <= 0), None)
                if idle_pick is not None:
                    _AISTUDIO_BUSY[idle_pick] = _AISTUDIO_BUSY.get(idle_pick, 0) + 1
            if idle_pick is None:
                acct = remaining_accts.pop(0)
                if multi_account and _is_aistudio_account_exhausted_today(acct):
                    attempts.append({"account_id": acct, "status": "skipped", "reason": "quota_exhausted_today"})
                    continue
                all_quota = False
                last_res = {
                    "ok": False,
                    "reason": "account_busy",
                    "account_id": acct,
                    "error": f"账号 {acct} 正忙，跳过阻塞等待",
                }
                attempts.append({"account_id": acct, "status": "failed", "reason": "account_busy"})
                continue
            acct = idle_pick
            remaining_accts.remove(acct)
            reserved = True
        else:
            # 选号和占号在同一把锁里做完：同时起的几个任务不会挑中同一个空号
            acct = _reserve_next_account(remaining_accts) if multi_account else remaining_accts[0]
            remaining_accts.remove(acct)
            reserved = multi_account
        has_next = bool(remaining_accts)
        if multi_account and _is_aistudio_account_exhausted_today(acct):
            _aistudio_busy_add(acct, -1)
            attempts.append({"account_id": acct, "status": "skipped", "reason": "quota_exhausted_today"})
            _emit_activity(
                "delegate_aistudio_web",
                f"{acct} · {model}/{thinking}",
                f"{mode_tag}AI Studio 账号 {acct} 处于配额冷却中，跳过",
                status="ok",
                project_hint=project_hint,
                group_key=group_key,
            )
            continue

        remaining = total_deadline - time.monotonic()
        if attempts and remaining < 15.0:
            if reserved:
                _aistudio_busy_add(acct, -1)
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
        if not reserved:
            _aistudio_busy_add(acct, 1)
        _emit_activity(
            "delegate_aistudio_web",
            f"{acct} · {model}/{thinking}",
            f"{mode_tag}AI Studio 网页端开始尝试账号 {acct}（附件={len(clean_attachments)}，超时={int(per_attempt_timeout)}s）",
            status="ok",
            project_hint=project_hint,
            group_key=group_key,
        )
        kept = False
        with _LOCK:
            epoch_before = _LOGIN_EPOCH.get(acct, 0)
        try:
            res = _run_aistudio_web_single(
                acct=acct,
                clean_prompt=clean_prompt,
                attachments=clean_attachments,
                model=model,
                thinking=thinking,
                timeout_seconds=per_attempt_timeout,
                keep_session=keep_session,
            )
            owner = res.pop("_proc", None)
            sid = str(res.get("session_id") or "") if res.get("ok") else ""
            if sid and owner is not None and owner.poll() is None:
                # 留着的对话继续占着这个号，关掉或过期时再放开；这期间号被拿去开登录窗口，对话已被关掉，不再记
                with _LOCK:
                    if acct not in _LOGIN_LAUNCHING and _LOGIN_EPOCH.get(acct, 0) == epoch_before:
                        _AISTUDIO_SESSIONS[sid] = {"account_id": acct, "last_used": time.monotonic(), "proc": owner}
                        kept = True
                if not kept:
                    res.pop("session_id", None)
            elif sid:
                res.pop("session_id", None)  # 跑它的工作进程已经没了，这个对话不能再追问
        finally:
            if not kept:
                _aistudio_busy_add(acct, -1)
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
            _emit_activity(
                "delegate_aistudio_web",
                f"{acct} · {model}/{thinking}",
                (
                    f"{mode_tag}AI Studio 账号 {acct} 触发配额上限（冷却 {int(_aistudio_quota_cooldown_seconds() // 60)} 分钟），"
                    + ("自动切换下一账号" if (multi_account and has_next) else "无更多账号可切")
                ),
                status="error",
                project_hint=project_hint,
                group_key=group_key,
            )
            if multi_account and has_next:
                with _LOCK:
                    _record_event(
                        "quota_rotate",
                        "https://aistudio.google.com/prompts/new_chat",
                        f"AI Studio 账号 {acct} 触发配额冷却，尝试切换下一账号",
                        acct,
                    )
            continue

        all_quota = False
        if res.get("needs_human") or reason in ("auth_required", "login_in_progress"):
            any_needs_human = True
            if acct not in auth_required_accounts:
                auth_required_accounts.append(acct)

        if not multi_account or reason not in _AISTUDIO_ROTATABLE_FAILURES:
            break

        next_desc = "自动切换下一账号" if has_next else "本轮已无其他可切账号"
        _emit_activity(
            "delegate_aistudio_web",
            f"{acct} · {model}/{thinking}",
            f"{mode_tag}AI Studio 账号 {acct} 失败（{reason}），{next_desc}",
            status="error",
            project_hint=project_hint,
            group_key=group_key,
        )
        with _LOCK:
            _record_event(
                "account_rotate",
                "https://aistudio.google.com/prompts/new_chat",
                f"AI Studio 账号 {acct} 失败（{reason}），{next_desc}",
                acct,
            )

    if attempts and all_quota:
        return {
            "ok": False,
            "reason": "quota_exceeded",
            "account_id": attempts[-1]["account_id"],
            "error": f"所有 AI Studio 账号（{', '.join(candidates)}）当前均在配额冷却中",
            "attempts": attempts,
        }

    out = dict(last_res or {"ok": False, "reason": "all_accounts_failed", "error": "所有 AI Studio 账号均执行失败"})
    out["attempts"] = attempts
    if auth_required_accounts:
        out["auth_required_accounts"] = auth_required_accounts
        missing = ", ".join(auth_required_accounts)
        err_text = str(out.get("error") or "")
        if missing and missing not in err_text:
            out["error"] = f"{err_text}（以下账号需重新登录: {missing}）"
    if any_needs_human:
        out["needs_human"] = True
    return out
