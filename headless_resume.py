"""Optional Headless Chrome Background Auto-Resume Daemon manager.

Receives background-tab resume triggers from the Tampermonkey userscript when Chrome
freezes inactive tab rendering, and delegates the actual `@Web AI Local MCP 继续`
submission to a managed headless Chrome CDP worker (`scripts/headless-resume-worker.mjs`)
with `Emulation.setFocusEmulationEnabled(true)` and isolated profiles under
`~/.gemini-local-mcp/watcher-profiles/<account_id>`.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
import weakref
from collections import deque
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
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
_PLAYWRIGHT_WORKER_SCRIPT = Path(__file__).resolve().parent / "scripts" / "worker" / "playwright-worker.mjs"


def _resolve_worker_script() -> Path:
    """Resolve active headless worker engine (`MCP_WORKER_ENGINE=playwright|legacy|auto`)."""
    engine = str(os.environ.get("MCP_WORKER_ENGINE", "auto") or "auto").strip().lower()
    if engine == "legacy":
        return _WORKER_SCRIPT
    pw_ready = (
        _PLAYWRIGHT_WORKER_SCRIPT.is_file()
        and (Path(__file__).resolve().parent / "node_modules" / "playwright-core").is_dir()
    )
    if engine == "playwright":
        if not pw_ready:
            raise RuntimeError(
                "MCP_WORKER_ENGINE=playwright 已指定，但缺少 scripts/worker/playwright-worker.mjs 或 node_modules/playwright-core"
            )
        return _PLAYWRIGHT_WORKER_SCRIPT
    return _PLAYWRIGHT_WORKER_SCRIPT if pw_ready else _WORKER_SCRIPT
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
_RETIRED_DELEGATE_DIGESTS: dict[str, None] = {}
_DELEGATE_CHAT_BY_TASK: dict[str, dict[str, Any]] = {}
_DELEGATE_VISIBLE_STALL_SECONDS = 180.0


def _delegate_url_digest(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _schedule_close_delegate_tab_async(*, task_id: str, account_id: str = "", url: str = "") -> None:
    """Best-effort non-blocking close of an isolated live delegate tab in the headless worker."""
    tid = str(task_id or "").strip()
    if not tid or _POLLER_STOP.is_set():
        return
    proc = _WORKER_PROC
    if proc is None or proc.poll() is not None:
        return
    acct = str(account_id or "").strip() or _DEFAULT_ACCOUNT_ID
    clean_url = str(url or "").strip()

    def _run() -> None:
        try:
            _worker_rpc(
                {
                    "id": uuid.uuid4().hex[:10],
                    "cmd": "close_delegate_tab",
                    "task_id": tid,
                    "account_id": acct,
                    "url": clean_url,
                },
                10.0,
                proc=proc,
            )
        except Exception:
            pass

    try:
        threading.Thread(target=_run, name=f"headless-close-tab-{tid[-8:]}", daemon=True).start()
    except Exception:
        pass


def _retire_delegate_locked(url: str) -> None:
    _RETIRED_DELEGATE_DIGESTS[_delegate_url_digest(url)] = None
    while len(_RETIRED_DELEGATE_DIGESTS) > 128:
        _RETIRED_DELEGATE_DIGESTS.pop(next(iter(_RETIRED_DELEGATE_DIGESTS)))
    removed = _WATCHED_SESSIONS.pop(url, None)
    _save_watcher_config_locked()
    if isinstance(removed, dict) and removed.get("delegate_task_id"):
        _schedule_close_delegate_tab_async(
            task_id=str(removed.get("delegate_task_id") or ""),
            account_id=str(removed.get("account_id") or _DEFAULT_ACCOUNT_ID),
            url=url,
        )


def retire_delegate_task(task_id: str) -> bool:
    """Retire an active delegated Gemini watch entry and close its isolated live tab if open."""
    tid = str(task_id or "").strip()
    if not tid:
        return False
    retired = False
    fallback_info: dict[str, Any] | None = None
    with _LOCK:
        urls = [u for u, s in _WATCHED_SESSIONS.items() if str(s.get("delegate_task_id") or "") == tid]
        for u in urls:
            _retire_delegate_locked(u)
            retired = True
        if not retired:
            rec = _DELEGATE_CHAT_BY_TASK.get(tid)
            if isinstance(rec, dict):
                fallback_info = dict(rec)
    if fallback_info:
        _schedule_close_delegate_tab_async(
            task_id=tid,
            account_id=str(fallback_info.get("account_id") or _DEFAULT_ACCOUNT_ID),
            url=str(fallback_info.get("url") or ""),
        )
        retired = True
    return retired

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
    rid = re.sub(r"[^A-Za-z0-9_-]", "", str(run_id or "").strip())[:32]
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
    activity_phase: str = "",
    task_id: str = "",
    run_id: str = "",
) -> None:
    hook = _ACTIVITY_HOOK
    if hook is None:
        return
    try:
        extra: dict[str, Any] = {}
        if group_key:
            extra["group_key"] = group_key
        if activity_phase:
            extra["activity_phase"] = activity_phase
        if task_id:
            extra["task_id"] = task_id
        if run_id:
            extra["run_id"] = run_id
        hook(
            action,
            target,
            summary,
            status=status,
            category=category,
            project_hint=project_hint,
            duration_ms=duration_ms,
            **extra,
        )
    except Exception:
        pass


_AISTUDIO_FAILURE_STAGES = frozenset({"browser_connect", "navigation", "composer", "page_settle",
    "model_settings", "attachments", "input", "submission", "generation", "authentication", "quota", "transport"})
_AISTUDIO_SAFE_LEGACY_UNSENT = frozenset({"ui_not_ready", "composer_lost", "model_not_set", "thinking_not_set",
    "tools_not_set", "account_busy", "login_in_progress", "worker_unavailable", "session_gone"})


def _aistudio_failure_meta(res: dict[str, Any]) -> dict[str, str]:
    reason = str(res.get("reason") or "error")
    phase = str(res.get("failure_stage") or "")
    state = str(res.get("submission_state") or "")
    if state not in ("not_sent", "rejected", "unknown", "confirmed"):
        # An old worker may omit metadata. Do not infer that a timed-out or
        # apparently unstarted submission was definitely never sent.
        state = "not_sent" if reason in _AISTUDIO_SAFE_LEGACY_UNSENT else "unknown"
    return {"failure_stage": phase if phase in _AISTUDIO_FAILURE_STAGES else "transport",
            "submission_state": state}



# The worker's existing error includes the current visible page notice. Inspect
# it in memory only, never persist the notice or arbitrary model/page text.
_AISTUDIO_QUOTA_KIND_LABELS = {
    "daily": "网页明确每日额度",
    "short_rate": "网页提示短时限流",
    "unknown": "无法细分",
}


def _safe_aistudio_quota_kind(value: Any) -> str:
    return value if isinstance(value, str) and value in _AISTUDIO_QUOTA_KIND_LABELS else "unknown"


def _classify_aistudio_quota_notice(res: dict[str, Any]) -> str:
    """Describe only the evidence in a current worker quota notice, not Google's backend counter."""
    prefix = "AI Studio 网页端配额受限："
    err = res.get("error")
    if res.get("reason") != "quota_exceeded" or not isinstance(err, str) or not err.startswith(prefix):
        return "unknown"
    notice = " ".join(err[len(prefix):].split())
    # Long/mixed page text is not reliable enough to classify; generic
    # RESOURCE_EXHAUSTED, 429 and "rate limit" may refer to daily or short limits.
    if not notice or len(notice) > 500:
        return "unknown"
    daily_term = (
        r"\bdaily\s+(?:(?:usage|request|token)\s+)?(?:quota|limit)\b|"
        r"\btoday['’]s\s+(?:quota|limit)\b|\b(?:requests?|tokens?)\s+per\s+day(?:\s+(?:quota|limit))?\b|"
        r"\b(?:quota|limit)\s+(?:for\s+)?today\b"
    )
    daily_zh = r"(?:每日|今日|每天)(?:的)?(?:使用|用量|请求)?(?:额度|配额|上限|限制)"
    short_term = (
        r"\b(?:requests?|tokens?)\s+per\s+(?:second|minute)(?:\s+(?:quota|limit))?\b|"
        r"\b(?:per[- ]minute|per[- ]second)\s+(?:quota|limit)\b"
    )
    short_zh = r"每(?:秒|分钟)(?:请求|令牌|用量|使用)?(?:配额|额度|上限|限制)"
    rate_term = r"\brate\s+limits?\b"
    used = r"(?:exceeded|reached|exhausted|used\s+up|depleted|hit|run\s+out\s+of)"
    # Require an affirmative, nearby exhaustion phrase, rather than
    # accidentally classifying documentation/reset text or a negated limit.
    def hit(clause: str, term: str) -> bool:
        return bool(re.search(
            rf"(?:{term})\s+(?:(?:has\s+been|have\s+been|is|are|was|were|already)\s+)*{used}\b|"
            rf"\b{used}\s+(?:(?:the|your|current|free|available)\s+)*(?:{term})", clause, re.I))

    def hit_zh(clause: str, term: str) -> bool:
        return bool(re.search(
            rf"(?:{term})(?:已|已经|已被|均已)?(?:用完|耗尽|达到|超出|超过|用尽|已满|被限流)|"
            rf"(?:已|已经)?(?:达到|超出|超过|用完|耗尽|用尽)(?:{term})", clause))

    daily = short_rate = rate_exceeded = False
    affirmative_clauses = []
    for clause in re.split(r"[.!?。！？;；,，]+", notice):
        if re.search(r"\b(?:not|never|no\s+longer|hasn['’]t|haven['’]t|didn['’]t|isn['’]t|wasn['’]t|"
                     r"if|when|unless|might|could|may|avoid|prevent|example|possible)\b|"
                     r"尚未|并未|没有|未达到|未超出|未用完|未耗尽|如果|假如|若|可能|避免|示例",
                     clause, re.I):
            continue
        affirmative_clauses.append(clause)
        daily = daily or hit(clause, daily_term) or hit_zh(clause, daily_zh)
        short_rate = short_rate or hit(clause, short_term) or hit_zh(clause, short_zh) or "请求过于频繁" in clause
        rate_exceeded = rate_exceeded or hit(clause, rate_term)
    # A generic "retry in N seconds" also happens just before a daily reset.
    # Only support the narrower interpretation on an explicit rate-limit
    # rejection plus a short wait, and never if daily information is mixed in.
    retry = re.search(r"\bretry\s+(?:in|after)\s+(\d{1,4})\s*(seconds?|minutes?)\b", "; ".join(affirmative_clauses), re.I)
    if rate_exceeded and retry and not re.search(rf"(?:{daily_term})|(?:{daily_zh})", notice, re.I):
        seconds = int(retry.group(1)) * (60 if retry.group(2).lower().startswith("minute") else 1)
        short_rate = short_rate or 0 < seconds <= 3600
    if daily == short_rate:
        return "unknown"
    return "daily" if daily else "short_rate"


def _aistudio_short_retry_delay(res: dict[str, Any], quota_kind: str) -> int | None:
    """Extract an explicit short retry countdown (1..300s) from a confirmed short_rate notice."""
    if quota_kind != "short_rate" or res.get("reason") != "quota_exceeded":
        return None
    err = str(res.get("error") or "")
    prefix = "AI Studio 网页端配额受限："
    notice = " ".join((err[len(prefix):] if err.startswith(prefix) else err).split())
    if not notice or len(notice) > 500:
        return None
    if re.search(r"\bdaily\b|per\s+day|today['’]?s|每日|今日|每天", notice, re.I):
        return None
    m_en = re.findall(r"\b(?:retry|try\s+again)\s+(?:in|after)\s+(\d{1,3})\s*(seconds?|secs?|s|minutes?|mins?|m)\b", notice, re.I)
    m_zh = re.findall(r"(\d{1,3})\s*(秒钟?|分钟?)\s*后\s*(?:再试|重试)", notice)
    candidates: list[int] = []
    for raw, unit in m_en:
        u = unit.lower()
        sec = int(raw) * (60 if u.startswith("m") else 1)
        if 1 <= sec <= 300:
            candidates.append(sec)
    for raw, unit in m_zh:
        sec = int(raw) * (60 if unit.startswith("分") else 1)
        if 1 <= sec <= 300:
            candidates.append(sec)
    if len(candidates) == 1:
        return candidates[0]
    return None


def _aistudio_quota_diagnostics(entry: Any) -> dict[str, Any]:
    """Allowlisted fields only, backward-compatible with an old quota record."""
    if not isinstance(entry, dict):
        return {"quota_kind": "unknown"}
    result: dict[str, Any] = {"quota_kind": _safe_aistudio_quota_kind(entry.get("quota_kind"))}
    expiry = entry.get("expires_at")
    if type(expiry) in (int, float) and 0 < expiry < 253402300799:
        result["quota_cooldown_until"] = expiry
    provider = entry.get("provider_reset_at")
    if type(provider) in (int, float) and 0 < provider < 253402300799:
        result["quota_provider_reset_at"] = provider
    retry_after = entry.get("retry_after_seconds")
    if type(retry_after) is int and 1 <= retry_after <= 300:
        result["retry_after_seconds"] = retry_after
    return result


def _aistudio_quota_activity_text(meta: dict[str, Any]) -> str:
    kind = _safe_aistudio_quota_kind(meta.get("quota_kind"))
    now_ts = time.time()
    parts = [f"配额信号={_AISTUDIO_QUOTA_KIND_LABELS[kind]}"]
    expiry = meta.get("quota_cooldown_until")
    provider = meta.get("quota_provider_reset_at")
    has_provider = type(provider) in (int, float)
    has_active_local = type(expiry) in (int, float) and expiry > now_ts
    if has_active_local or not has_provider:
        cutoff = "未知（无本地记录）"
        try:
            if type(expiry) in (int, float):
                cutoff = datetime.fromtimestamp(expiry).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
                cutoff += "（PT换日可提前解除）"
        except (ValueError, OSError, OverflowError):
            pass
        parts.append(f"本地冷却截止={cutoff}")
    if has_provider:
        try:
            when = datetime.fromtimestamp(provider).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
            parts.append(f"Google 预计复位={when}（同一模型）")
        except (ValueError, OSError, OverflowError):
            pass
    return "，".join(parts)


def aistudio_failure_activity_suffix(res: dict[str, Any]) -> str:
    """Non-content diagnostics: first observed page error, not alleged onset."""
    meta = _aistudio_failure_meta(res)
    fields = [f"阶段={meta['failure_stage']}", f"提交={meta['submission_state']}"]
    observed = res.get("failure_observed_after_ms")
    if type(observed) is int and 0 <= observed <= 1200000:
        fields.append(f"本轮首次观察错误={observed/1000:.1f}s")
    retried = res.get("retried_after")
    if isinstance(retried,str) and retried in ("permission_denied","ui_not_ready","composer_lost","worker_unavailable"):
        fields.append(f"同账号恢复后={retried}")
    if res.get("reason") == "quota_exceeded" and "quota_kind" in res:
        fields.append(_aistudio_quota_activity_text(res))
    return "，" + "，".join(fields)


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
        "worker_unavailable",
        "thinking_not_set",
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
    {"ui_not_ready", "composer_lost", "worker_unavailable", "worker_error", "timeout", "run_not_started", "account_busy"}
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


def _aistudio_pt_midnight(now: float) -> float | None:
    if ZoneInfo is None:
        return None
    try:
        tz = ZoneInfo("America/Los_Angeles")
        next_day = datetime.fromtimestamp(now, tz).date() + timedelta(days=1)
        return datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz).timestamp()
    except (ValueError, OSError, OverflowError, KeyError):
        return None


_GENERIC_AISTUDIO_MODEL_KEYS = {
    "", "pro", "flash", "thinking", "fast", "ultra", "gemini", "default", "auto",
}


def _aistudio_model_quota_key(model: str) -> str:
    # Scope an extended hold only to specific/concrete model identifiers.
    # Generic labels like Pro/Flash (with or without thinking level) can select
    # several actual models, so they keep the existing local cooldown only.
    normalized = re.sub(r"[\s_-]+", " ", str(model or "Pro").strip()[:48].casefold())
    normalized = re.sub(r"\s+(?:高|中|低|high|medium|low)$", "", normalized).strip()
    if normalized in _GENERIC_AISTUDIO_MODEL_KEYS:
        return ""
    return normalized


def _aistudio_provider_reset(res: dict[str, Any], kind: str, now: float) -> float | None:
    # The worker sets first-observed timing only in the actual turn after
    # checking the model. A loading-page signal cannot prove model identity.
    elapsed = res.get("failure_observed_after_ms")
    if (kind != "daily" or res.get("failure_stage") != "quota"
            or res.get("submission_state") not in {"rejected", "unknown", "confirmed"}
            or type(elapsed) is not int or not 0 <= elapsed <= 1200000):
        return None
    msg = str(res.get("error") or "").partition("AI Studio 网页端配额受限：")[2]
    # A single affirmative, bounded countdown in the same explicit notice.
    # No inference from "tomorrow", a generic retry, or arbitrary dates.
    matches = list(re.finditer(r"[（(]\s*resets?\s+in\s+([^()（）]{1,70})\s*[)）]", msg, re.I))
    if len(matches) != 1:
        return None
    match = matches[0]
    subject = re.split(r"[.!?。！？;；,，]+", msg[:match.start()])[-1]
    if _classify_aistudio_quota_notice({
        "reason":"quota_exceeded", "error":"AI Studio 网页端配额受限：" + subject,
    }) != "daily":
        return None
    countdown = match.group(1).strip().casefold()
    unit_rx = r"(\d{1,2})\s*(hours?|小时|minutes?|分钟|seconds?|秒钟|秒)"
    tokens = re.findall(unit_rx, countdown)
    remainder = re.sub(unit_rx, "", countdown)
    if not tokens or re.sub(r"[\s,，]+|\band\b", "", remainder):
        return None
    weights = {"hour":3600,"小时":3600,"minute":60,"分钟":60,"second":1,"秒钟":1,"秒":1}
    seen = set()
    delay = 0
    for raw, unit in tokens:
        weight = weights.get(unit if unit in weights else unit.rstrip("s"))
        value = int(raw)
        if weight is None or weight in seen or not 0 <= value < (26 if weight == 3600 else 60):
            return None
        seen.add(weight)
        delay += value * weight
    boundary = _aistudio_pt_midnight(now)
    # Corroborate against the documented PT reset. The page truncates minutes;
    # protect against clock/locale ambiguity, odd timers, and long lockouts.
    if boundary is None or not 0 < delay <= 25 * 3600 or abs((now + delay) - boundary) > 120:
        return None
    return boundary


def _aistudio_valid_provider_resets(entry: dict[str, Any], now: float) -> dict[str, float]:
    raw = entry.get("provider_resets")
    boundary = _aistudio_pt_midnight(now)
    if not isinstance(raw, dict) or boundary is None or not 0 < boundary - now <= 25 * 3600:
        return {}
    return {key: boundary for key, deadline in list(raw.items())[:32]
            if isinstance(key, str) and key and key == _aistudio_model_quota_key(key)
            and type(deadline) in (int, float) and deadline == boundary}


def _aistudio_quota_expiry(entry: dict[str, Any]) -> float:
    try:
        value = float(entry.get("expires_at") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if 0 < value < 253402300799 else 0.0


def _aistudio_entry_for_model(entry: dict[str, Any], model: str, now: float) -> dict[str, Any]:
    reset = _aistudio_valid_provider_resets(entry, now).get(_aistudio_model_quota_key(model))
    out = {
        "expires_at": _aistudio_quota_expiry(entry),
        "quota_kind": "daily" if reset else _safe_aistudio_quota_kind(entry.get("quota_kind")),
    }
    if reset:
        out["provider_reset_at"] = reset
    else:
        retry_after = entry.get("retry_after_seconds")
        if type(retry_after) is int and 1 <= retry_after <= 300:
            out["retry_after_seconds"] = retry_after
    return out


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
        expires_at = _aistudio_quota_expiry(entry)
        provider = _aistudio_valid_provider_resets(entry, now_ts)
        if now_ts < expires_at or provider:
            _AISTUDIO_QUOTA_EXHAUSTED[acct] = {
                "pt_day": today_pt, "expires_at": expires_at,
                "quota_kind": _safe_aistudio_quota_kind(entry.get("quota_kind")),
                **({"provider_resets": provider} if provider else {}),
            }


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
            and (now_ts < _aistudio_quota_expiry(entry) or _aistudio_valid_provider_resets(entry, now_ts))
        }
        quota_path = _aistudio_quota_file()
        tmp_path = quota_path.with_name(f"{quota_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(prune, ensure_ascii=False, indent=2))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, quota_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def _aistudio_account_quota_hold(account_id: str, model: str = "") -> dict[str, Any] | None:
    today_pt = _current_pt_day()
    now_ts = time.time()
    with _LOCK:
        if not _AISTUDIO_QUOTA_LOADED:
            _load_persisted_aistudio_quota_locked(today_pt)
        entry = _AISTUDIO_QUOTA_EXHAUSTED.get(account_id)
        if isinstance(entry, dict):
            if str(entry.get("pt_day") or "") == today_pt:
                view = _aistudio_entry_for_model(entry, model, now_ts)
                if now_ts < view["expires_at"] or view.get("provider_reset_at"):
                    return _aistudio_quota_diagnostics(view)
                # Another model may still be waiting for its confirmed reset.
                if _aistudio_valid_provider_resets(entry, now_ts):
                    entry = None
            if entry is not None:
                _AISTUDIO_QUOTA_EXHAUSTED.pop(account_id, None)
                _save_persisted_aistudio_quota_locked(today_pt)
    if _is_external_aistudio_quota_exhausted(account_id, today_pt):
        return {"quota_kind": "unknown"}
    return None


def _is_aistudio_account_exhausted_today(account_id: str, model: str = "") -> bool:
    return _aistudio_account_quota_hold(account_id, model) is not None


def _mark_aistudio_account_exhausted_today(
    account_id: str, *, quota_kind: str = "unknown", model: str = "", result: dict[str, Any] | None = None
) -> dict[str, Any]:
    today_pt = _current_pt_day()
    now = time.time()
    expires_at = now + _aistudio_quota_cooldown_seconds()
    model_key = _aistudio_model_quota_key(model)
    provider_reset = _aistudio_provider_reset(result or {}, quota_kind, now) if model_key else None
    short_retry = _aistudio_short_retry_delay(result or {}, quota_kind)
    if short_retry is not None and provider_reset is None:
        expires_at = now + max(short_retry + 2, 10)
    with _LOCK:
        if not _AISTUDIO_QUOTA_LOADED:
            _load_persisted_aistudio_quota_locked(today_pt)
        old = _AISTUDIO_QUOTA_EXHAUSTED.get(account_id, {})
        provider = _aistudio_valid_provider_resets(old, now) if old.get("pt_day") == today_pt else {}
        if provider_reset and (model_key in provider or len(provider) < 32):
            provider[model_key] = provider_reset
        entry = {
            "pt_day": today_pt, "expires_at": expires_at,
            "quota_kind": _safe_aistudio_quota_kind(quota_kind),
            **({"retry_after_seconds": short_retry} if short_retry is not None else {}),
            **({"provider_resets": provider} if provider else {}),
        }
        _AISTUDIO_QUOTA_EXHAUSTED[account_id] = entry
        _save_persisted_aistudio_quota_locked(today_pt)
        view = _aistudio_entry_for_model(entry, model, now)
        if short_retry is not None:
            view["retry_after_seconds"] = short_retry
        return view


def get_aistudio_doctor_snapshot() -> dict[str, Any]:
    """Zero-quota, zero-network snapshot of delegate models, accounts, and persisted quota holds."""
    ai_model = str(os.environ.get("AI_STUDIO_MODEL") or os.environ.get("GEMINI_MODEL") or "Pro").strip() or "Pro"
    lock_model = str(os.environ.get("MCP_HEADLESS_LOCK_MODEL") or "").strip()
    ext_dir = os.environ.get("LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR", "").strip()
    ext_exists = bool(ext_dir and (Path(os.path.expanduser(ext_dir)) / "accounts.json").is_file())
    try:
        accounts = _resolve_aistudio_account_order("")
    except Exception:
        accounts = [_DEFAULT_ACCOUNT_ID]
    excluded = sorted(_gemini_web_excluded_accounts())
    now_ts = time.time()
    account_states: list[dict[str, Any]] = []
    for acct in accounts:
        hold = _aistudio_account_quota_hold(acct, ai_model)
        if hold is None:
            account_states.append({"id": acct, "status": "available"})
        else:
            until = hold.get("quota_provider_reset_at") or hold.get("quota_cooldown_until")
            rem_s = max(0, int(until - now_ts)) if type(until) in (int, float) else None
            account_states.append({
                "id": acct,
                "status": "cooldown",
                "quota_kind": hold.get("quota_kind", "unknown"),
                "remaining_seconds": rem_s,
            })
    return {
        "ai_studio_model": ai_model,
        "headless_lock_model": lock_model or "off",
        "external_accounts_configured": bool(ext_dir),
        "external_accounts_ready": ext_exists,
        "accounts": account_states,
        "gemini_web_excluded": excluded,
    }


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


def _gemini_web_preferred_accounts() -> list[str]:
    """Optional comma-separated preferred account order for Gemini Web delegation (`MCP_GEMINI_WEB_ACCOUNTS`)."""
    raw = os.environ.get("MCP_GEMINI_WEB_ACCOUNTS", "")
    ordered: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        cid = part.strip()
        if cid and _ACCOUNT_ID_RE.match(cid) and cid not in seen:
            seen.add(cid)
            ordered.append(cid)
    return ordered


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
    script = _resolve_worker_script()
    if not script.is_file():
        raise RuntimeError(f"未找到无头续接工作脚本：{script}")
    _WORKER_PROC = subprocess.Popen(
        ["node", str(script)],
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

_RPC_RESTART_FROZEN = False


def _worker_exited(proc: Any) -> bool:
    try:
        return proc.poll() is not None
    except Exception:
        return False


def _resume_ack_in_delivery(slot: dict[str, Any]) -> bool:
    return bool(slot.get("command") == "resume" and slot.get("acked")
                and callable(slot.get("late_resume_reply")))


def _late_resume_reconciling(slot: dict[str, Any]) -> bool:
    return bool(_resume_ack_in_delivery(slot) and slot.get("cleanup_started"))


def _prune_finished_worker_rpc_locked() -> None:
    for rid, slot in list(_RPC_PENDING.items()):
        if _worker_exited(slot.get("proc")) and not _resume_ack_in_delivery(slot):
            slot["event"].set()
            _RPC_PENDING.pop(rid, None)


def worker_rpc_pending_count() -> int:
    with _RPC_PENDING_LOCK:
        _prune_finished_worker_rpc_locked()
        return len(_RPC_PENDING)


def try_freeze_worker_rpc() -> bool:
    """Atomically block new worker writes only when all actual replies drained."""
    global _RPC_RESTART_FROZEN
    with _RPC_PENDING_LOCK:
        _prune_finished_worker_rpc_locked()
        if _RPC_PENDING:
            return False
        _RPC_RESTART_FROZEN = True
        return True


def unfreeze_worker_rpc() -> None:
    global _RPC_RESTART_FROZEN
    with _RPC_PENDING_LOCK:
        _RPC_RESTART_FROZEN = False


class _WorkerRestarting(RuntimeError):
    """Known pre-submit rejection when a non-force restart reserved the gate."""




def _deliver_late_resume_reply(proc: subprocess.Popen[str], rid: str, slot: dict[str, Any],
                               reply: dict[str, Any]) -> None:
    try:
        callback = slot.get("late_resume_reply")
        if callable(callback):
            callback(reply)
    except Exception:
        # The session's original persisted unknown ticket remains conservative.
        pass
    finally:
        with _RPC_PENDING_LOCK:
            if _RPC_PENDING.get(rid) is slot and slot.get("proc") is proc:
                _RPC_PENDING.pop(rid, None)


def _start_late_resume_reply(proc: subprocess.Popen[str], rid: str, slot: dict[str, Any],
                             reply: dict[str, Any]) -> None:
    threading.Thread(target=_deliver_late_resume_reply, args=(proc, rid, slot, reply),
                     daemon=True).start()


def _resume_rpc_pending(request_id: str) -> bool:
    if not request_id:
        return False
    with _RPC_PENDING_LOCK:
        _prune_finished_worker_rpc_locked()
        slot = _RPC_PENDING.get(request_id)
        return bool(slot is not None and slot.get("command") == "resume")


def _finish_resume_reply(proc: subprocess.Popen[str], request_id: str) -> None:
    """Normal ACK remains a live local write until its matching apply exits."""
    with _RPC_PENDING_LOCK:
        slot = _RPC_PENDING.get(request_id)
        if slot is not None and slot.get("proc") is proc and _resume_ack_in_delivery(slot)                 and slot.get("caller_apply_pending") and not slot.get("abandoned"):
            _RPC_PENDING.pop(request_id, None)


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
            cleanup_sid = ""
            cleanup_rid = None
            late_slot = None
            with _RPC_PENDING_LOCK:
                slot = _RPC_PENDING.get(rid)
                if slot is not None and slot.get("proc") is proc:
                    slot["res"] = obj
                    slot["acked"] = True
                    slot["event"].set()
                    if slot.get("command") == "aistudio_close" and (obj.get("ok") is True or obj.get("reason") == "session_gone"):
                        parent_rid = slot.get("cleanup_parent")
                        parent = _RPC_PENDING.get(parent_rid)
                        if parent is not None and parent.get("proc") is proc and parent.get("cleanup_session_id") == slot.get("session_id"):
                            _RPC_PENDING.pop(parent_rid, None)
                    if slot.get("abandoned") and not slot.get("cleanup_started"):
                        if slot.get("command") == "resume" and callable(slot.get("late_resume_reply")):
                            slot["cleanup_started"] = True
                            late_slot = slot
                        else:
                            cleanup_sid = str(obj.get("session_id") or "") if slot.get("command") != "aistudio_close" else ""
                            if cleanup_sid:
                                # Keep this ticket until cleanup itself has an
                                # acknowledgement (or the owning worker exits).
                                cleanup_rid = rid
                                slot["cleanup_started"] = True
                                slot["cleanup_session_id"] = cleanup_sid
                            else:
                                _RPC_PENDING.pop(rid, None)
                elif slot is None and obj.get("session_id"):
                    cleanup_sid = str(obj["session_id"])
                    # Legacy unsolicited late response: reserve cleanup
                    # before spawning the asynchronous close.
                    cleanup_rid = "cleanup-" + uuid.uuid4().hex
                    _RPC_PENDING[cleanup_rid] = {"event":threading.Event(),"proc":proc,
                        "abandoned":True,"attempted":True,"acked":False,
                        "cleanup_started":True,"cleanup_session_id":cleanup_sid}
            if late_slot is not None:
                _start_late_resume_reply(proc, rid, late_slot, obj)
            if cleanup_sid:
                threading.Thread(target=_close_orphan_session,
                    args=(proc, cleanup_sid, cleanup_rid), daemon=True).start()
    except Exception:
        pass
    finally:
        # EOF/read failure is not proof that the Node process has exited.
        # Wake waiting callers, but retain unknown sent tickets until actual
        # process exit or matching reply.
        dead = _worker_exited(proc)
        with _RPC_PENDING_LOCK:
            for rid, slot in list(_RPC_PENDING.items()):
                if slot.get("proc") is proc and not slot.get("acked"):
                    slot["res"] = None
                    slot["event"].set()
                if slot.get("proc") is proc and dead and not _resume_ack_in_delivery(slot):
                    _RPC_PENDING.pop(rid, None)
        with _LOCK:
            if _RPC_READER_FOR is proc:
                _RPC_READER_FOR = None
            _forget_sessions_of_locked(proc)


def _close_orphan_session(proc: subprocess.Popen[str], session_id: str, cleanup_rid: str | None = None) -> None:
    closed = False
    try:
        res = _worker_rpc({"cmd": "aistudio_close", "session_id": session_id}, 20.0, proc=proc,
                          cleanup_parent=cleanup_rid)
        closed = res.get("ok") is True or res.get("reason") == "session_gone"
    except Exception:
        pass
    if cleanup_rid is not None:
        with _RPC_PENDING_LOCK:
            # A failed/timed-out close does not prove cleanup. Retain the
            # parent until an exact linked positive ACK (even after timeout)
            # or the owning worker exits; an early ACK may have removed it.
            parent = _RPC_PENDING.get(cleanup_rid)
            if parent is not None and parent.get("proc") is proc and parent.get("cleanup_session_id") == session_id:
                if closed or _worker_exited(proc):
                    _RPC_PENDING.pop(cleanup_rid, None)


def _start_rpc_reader_locked(proc: subprocess.Popen[str]) -> None:
    """Caller holds _LOCK."""
    global _RPC_READER_FOR
    if _RPC_READER_FOR is proc:
        return
    _RPC_READER_FOR = proc
    threading.Thread(target=_rpc_reader_loop, args=(proc,), daemon=True, name="worker-rpc-reader").start()


class _AccountBusy(RuntimeError):
    """The account's login window is being opened; nothing was sent to the worker."""


class _ResumeBindingChanged(RuntimeError):
    """The reserved session no longer matches at send time; nothing was written."""


def _worker_rpc(
    payload: dict[str, Any],
    timeout_s: float,
    proc: subprocess.Popen[str] | None = None,
    guard_account: str = "",
    cleanup_parent: str | None = None,
    late_resume_reply: Callable[[dict[str, Any]], None] | None = None,
    guard_resume: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Send one JSON command to the worker and wait for the reply with the same id.

    guard_account: refuse (RuntimeError "account_busy") when that account's login window is being opened; the
    check and the write happen under the same lock that _login_window takes, so a task either reaches the worker
    queue before close_account or sees the flag.

    Raises TimeoutError when no reply arrives in time (the worker keeps running: other accounts may be busy
    in it), RuntimeError when the worker is gone or the pipe is broken.
    """
    with _RPC_PENDING_LOCK:
        if _RPC_RESTART_FROZEN:
            raise _WorkerRestarting("worker restart gate is frozen; nothing sent")
    with _LOCK:
        if proc is None:
            proc = _ensure_worker_locked()
        elif proc.poll() is not None:
            # 调用方指定的工作进程已经退出：不偷偷换一个新的，免得对着不认识这次任务的新进程发命令
            raise RuntimeError("无头浏览器工作进程意外退出")
        _start_rpc_reader_locked(proc)
    rid = str(payload.get("id") or uuid.uuid4().hex[:10])
    payload = {**payload, "id": rid}
    slot: dict[str, Any] = {"event": threading.Event(), "res": None, "proc": proc,
        "command":payload.get("cmd"), "session_id":payload.get("session_id"),
        "cleanup_parent":cleanup_parent, "late_resume_reply":late_resume_reply,
        "attempted":False, "acked":False, "abandoned":False}
    with _RPC_PENDING_LOCK:
        if _RPC_RESTART_FROZEN:
            raise _WorkerRestarting("worker restart gate is frozen; nothing sent")
        _RPC_PENDING[rid] = slot
    try:
        if proc.poll() is not None:
            raise RuntimeError("无头浏览器工作进程意外退出")
        if proc.stdin is None:
            raise RuntimeError("无头浏览器工作进程管道不可用")
        # Serialize the final reservation check with the actual pipe write.
        # Match the login window's write-lock -> state-lock order, and never
        # hold the state lock while waiting for a browser reply.
        with _RPC_WRITE_LOCK, (_LOCK if guard_resume is not None else nullcontext()):
            if guard_account and (guard_account in _LOGIN_LAUNCHING if guard_resume is not None
                                  else _login_launching(guard_account)):
                raise _AccountBusy(guard_account)
            if guard_resume is not None and not guard_resume():
                raise _ResumeBindingChanged("resume binding changed; nothing sent")
            with _RPC_PENDING_LOCK:
                slot["attempted"] = True
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        if not slot["event"].wait(timeout_s):
            # Record abandonment even if the matching ACK arrives in the
            # tiny interval between timeout and the finally block.
            with _RPC_PENDING_LOCK:
                slot["abandoned"] = True
            raise TimeoutError(f"无头浏览器超过 {int(timeout_s)} 秒未响应")
        res = slot["res"]
        if not isinstance(res, dict):
            raise RuntimeError("无头浏览器工作进程意外退出")
        return res
    finally:
        cleanup_sid = ""
        late_result = None
        with _RPC_PENDING_LOCK:
            if _late_resume_reconciling(slot):
                pass  # matching ACK callback owns local persistence
            elif not slot["attempted"] or (_worker_exited(proc) and not _resume_ack_in_delivery(slot)):
                _RPC_PENDING.pop(rid, None)
            elif slot["acked"] and not slot["abandoned"]:
                if _resume_ack_in_delivery(slot):
                    slot["caller_apply_pending"] = True
                else:
                    _RPC_PENDING.pop(rid, None)
            elif slot["acked"]:
                # ACK raced the timeout. The caller must not accept it as
                # progress; reserve cleanup for a late kept conversation.
                if not slot.get("cleanup_started"):
                    if slot.get("command") == "resume" and callable(slot.get("late_resume_reply")):
                        slot["cleanup_started"] = True
                        late_result = slot["res"]
                    else:
                        cleanup_sid = str((slot.get("res") or {}).get("session_id") or "") if slot.get("command") != "aistudio_close" else ""
                        if cleanup_sid:
                            slot["cleanup_started"] = True
                            slot["cleanup_session_id"] = cleanup_sid
                        else:
                            _RPC_PENDING.pop(rid, None)
            else:
                slot["abandoned"] = True
        if late_result is not None:
            _start_late_resume_reply(proc, rid, slot, late_result)
        if cleanup_sid:
            threading.Thread(target=_close_orphan_session,args=(proc,cleanup_sid,rid),daemon=True).start()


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
_DELEGATE_WATCH_MAX_AGE_SECONDS = 45 * 60
try:
    _DELEGATE_SCHEDULE_TO_START_SECONDS = max(
        60.0,
        min(1800.0, float(os.environ.get("MCP_DELEGATE_SCHEDULE_TO_START_S", "240") or "240")),
    )
except ValueError:
    _DELEGATE_SCHEDULE_TO_START_SECONDS = 240.0
try:
    _DELEGATE_LEASE_GRACE_SECONDS = max(
        90.0,
        min(1800.0, float(os.environ.get("MCP_DELEGATE_LEASE_GRACE_S", "240") or "240")),
    )
except ValueError:
    _DELEGATE_LEASE_GRACE_SECONDS = 240.0
_POLL_MAX_SESSIONS_PER_TICK = 3
_POLL_DRAFT_BACKOFF_SECONDS = 120.0
_POLL_ERROR_BACKOFF_SECONDS = 180.0
_DELEGATE_INITIAL_POLL_DELAY_SECONDS = 15.0
_DELEGATE_TRANSIENT_ERROR_REASONS = frozenset({"wrong_account_or_missing", "load_timeout", "no_composer"})
_DELEGATE_TRANSIENT_BACKOFF_SCHEDULE = (20.0, 45.0, 90.0)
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


_UNKNOWN_PENDING_TTL_SECONDS = 180.0
_FOREGROUND_VISIBLE_TTL_SECONDS = 75.0
_FOREGROUND_LEASE_DEFAULT_SECONDS = 75.0
_FOREGROUND_LEASE_MIN_SECONDS = 15.0
_FOREGROUND_LEASE_MAX_SECONDS = 120.0
_FOREGROUND_SEND_GRACE_SECONDS = 25.0
_FOREGROUND_SEND_COOLDOWN_SECONDS = 15.0
_HEADLESS_POST_RESUME_SETTLE_SECONDS = 60.0
_HEADLESS_GENERATING_STALE_SECONDS = 300.0


def is_watcher_enabled() -> bool:
    """Lightweight read-only check for watcher enabled flag without scanning accounts or sorting sessions."""
    with _LOCK:
        return bool(_ENABLED)


def _has_active_pending_locked(sess: dict[str, Any], now: float) -> bool:
    """Return True only when a non-expired resume_pending ticket exists (for read-only observe_pending)."""
    if not sess:
        return False
    pending = _safe_resume_pending(sess.get("resume_pending"))
    return bool(pending and not _is_expired_unknown_pending(pending, now))


def _headless_work_active_locked(sess: dict[str, Any], now: float) -> bool:
    """Return True only when headless automation initiated or owns an active resume/generation cycle."""
    if not sess:
        return False
    status = str(sess.get("last_status") or "")
    if status == "resuming" and (
        now - float(sess.get("resuming_started_at") or 0.0) < _IN_FLIGHT_STALE_SECONDS
    ):
        return True
    pending = _safe_resume_pending(sess.get("resume_pending"))
    if pending and not _is_expired_unknown_pending(pending, now):
        if pending.get("kind") in ("sentinel", "nudge") or status in ("resuming", "submit_observation_pending"):
            return True
    if sess.get("headless_turn_active"):
        if status in ("checking", "resuming") and (
            now - float(sess.get("resuming_started_at") or 0.0) < _IN_FLIGHT_STALE_SECONDS
        ):
            return True
        if status in ("generating", "still_generating", "approved_permission"):
            last_checked = float(sess.get("last_checked_at") or 0.0)
            if last_checked <= 0.0 or (now - last_checked) < _HEADLESS_GENERATING_STALE_SECONDS:
                return True
        if status == "resumed" and (now - float(sess.get("last_resumed_at") or 0.0)) < _HEADLESS_POST_RESUME_SETTLE_SECONDS:
            return True
    return False


def _is_resume_rpc_in_flight_locked(sess: dict[str, Any], now: float) -> bool:
    """Return True when a headless resume RPC is actively pending or inside its pre-RPC reservation window."""
    if not sess:
        return False
    if _resume_rpc_pending(str(sess.get("resume_rpc_id") or "")):
        return True
    status = str(sess.get("last_status") or "")
    return status in ("resuming", "checking") and (
        now - float(sess.get("resuming_started_at") or 0.0) < _IN_FLIGHT_STALE_SECONDS
    )


def _headless_rpc_or_pending_busy_locked(sess: dict[str, Any], now: float) -> bool:
    """Strict concurrency guard: True whenever any headless RPC, pending ticket, or active headless turn exists."""
    if not sess:
        return False
    if _is_resume_rpc_in_flight_locked(sess, now):
        return True
    pending = _safe_resume_pending(sess.get("resume_pending"))
    if pending and not _is_expired_unknown_pending(pending, now):
        return True
    return _headless_work_active_locked(sess, now)


def _is_ordinary_foreground_owned_locked(sess: dict[str, Any], now: float) -> bool:
    """Return True when an ordinary conversation is currently visible or leased by a foreground headed tab."""
    if not sess or sess.get("delegate_task_id"):
        return False
    return (
        float(sess.get("foreground_lease_until") or 0.0) > now
        or float(sess.get("foreground_visible_until") or 0.0) > now
    )


def summarize_session_for_bridge(sess: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Build the minimal, PII-free session acknowledgement payload returned to the page userscript."""
    ts = time.time() if now is None else float(now)
    pending = _safe_resume_pending(sess.get("resume_pending"))
    has_active_pending = bool(pending and not _is_expired_unknown_pending(pending, ts))
    headless_active = _headless_work_active_locked(sess, ts)
    return {
        "registered": True,
        "delegate_managed": bool(sess.get("delegate_task_id")),
        "resume_pending": has_active_pending,
        "delegate_retired": sess.get("delegate_retired") is True,
        "headless_phase": "running" if headless_active else "idle",
        "headless_resume_count": int(sess.get("resume_count") or 0),
        "headless_last_resumed_at": int(sess.get("last_resumed_at") or 0),
        "foreground_leased": float(sess.get("foreground_lease_until") or 0.0) > ts,
        "auto_resume_paused": bool(sess.get("auto_resume_paused")),
    }


def _safe_resume_pending(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    attempt_id = str(value.get("id") or "")
    if not re.fullmatch(r"[a-f0-9]{10}", attempt_id):
        return {}
    kind = value.get("kind")
    turns = value.get("user_turns")
    digest = str(value.get("fingerprint_hash") or "")
    raw_ts = value.get("created_at")
    created_at = int(raw_ts) if type(raw_ts) in (int, float) and raw_ts > 0 else 0
    if kind in ("sentinel", "nudge") and type(turns) is int and turns > 0 and re.fullmatch(r"[a-f0-9]{64}", digest):
        out: dict[str, Any] = {"id": attempt_id, "kind": kind, "user_turns": turns, "fingerprint_hash": digest}
        if created_at:
            out["created_at"] = created_at
        return out
    out_u: dict[str, Any] = {"id": attempt_id, "kind": "unknown"}
    if created_at:
        out_u["created_at"] = created_at
    return out_u


def _is_expired_unknown_pending(pending: dict[str, Any], now: float) -> bool:
    """Return True when an unconfirmed kind='unknown' placeholder ticket is stale and safe to expire."""
    if not pending or pending.get("kind") != "unknown":
        return False
    created_at = float(pending.get("created_at") or 0.0)
    return created_at <= 0.0 or (now - created_at) >= _UNKNOWN_PENDING_TTL_SECONDS


def _save_watcher_config_locked() -> bool:
    try:
        _WATCHER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(_WATCHER_CONFIG_DIR, 0o700)
        except OSError:
            pass
        sorted_sessions = sorted(
            (s for s in _WATCHED_SESSIONS.values() if s.get("url") and not s.get("ephemeral_delegate")),
            key=lambda x: (bool(_safe_resume_pending(x.get("resume_pending"))), int(x.get("last_seen") or 0)),
            reverse=True,
        )
        # Retain every unresolved ordinary attempt within the existing watch
        # capacity, plus the normal recent history; do not drop a safety gate
        # merely because its page hasn't sent a recent heartbeat.
        pending_count = sum(bool(_safe_resume_pending(s.get("resume_pending"))) for s in sorted_sessions)
        sorted_sessions = sorted_sessions[:max(10, pending_count)]
        persisted_sessions = [
            {
                "url": str(s.get("url") or ""),
                "title": str(s.get("title") or "")[:120],
                "account_id": str(s.get("account_id") or ""),
                "last_seen": int(s.get("last_seen") or 0),
                "last_fingerprint": str(s.get("last_fingerprint") or "")[:320],
                "last_fingerprint_hash": str(s.get("last_fingerprint_hash") or "")[:64],
                "resume_count": int(s.get("resume_count") or 0),
                "lock_model": str(s.get("lock_model") or "")[:32],
                "resume_pending": _safe_resume_pending(s.get("resume_pending")),
                "auto_resume_paused": bool(s.get("auto_resume_paused")),
            }
            for s in sorted_sessions
        ]
        payload = json.dumps(
            {
                "enabled": bool(_ENABLED),
                "default_account_id": str(_DEFAULT_ACCOUNT_ID),
                "sessions": persisted_sessions,
                "retired_delegate_digests": list(_RETIRED_DELEGATE_DIGESTS),
                "updated_at": int(time.time()),
            },
            ensure_ascii=False,
        )
        tmp_path = _WATCHER_CONFIG_FILE.with_name(
            f"{_WATCHER_CONFIG_FILE.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, _WATCHER_CONFIG_FILE)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return True
    except Exception:
        return False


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
    group_key: str = "",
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
        _RETIRED_DELEGATE_DIGESTS.pop(_delegate_url_digest(norm_url), None)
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
            "delegate_activity_group": group_key or "未归属 · 网页委派",
            "delegate_nudge_count": 0,
            "delegate_max_nudges": 6,
            "delegate_last_nudge_at": 0.0,
            "delegate_dispatched_at": now,
            "delegate_dispatched_at_orig": now,
            "delegate_dispatched_mono": time.monotonic(),
            "delegate_transient_error_streak": 0,
            "next_poll_at": now + _DELEGATE_INITIAL_POLL_DELAY_SECONDS,
        }
        _DELEGATE_CHAT_BY_TASK[tid] = {
            "url": norm_url,
            "account_id": str(account_id or "").strip(),
            "mode": str(mode or "").strip(),
            "run_id": str(run_id or "").strip(),
            "project_hint": str(project_hint or "").strip(),
            "group_key": group_key or "未归属 · 网页委派",
            "cleanup_scheduled": False,
        }
        while len(_DELEGATE_CHAT_BY_TASK) > 128:
            _DELEGATE_CHAT_BY_TASK.pop(next(iter(_DELEGATE_CHAT_BY_TASK)))
        _ensure_poller_thread_locked()
    from task_bus import observe_delegate_followup
    observe_delegate_followup(tid, initial=True)


def _next_watcher_candidate_locked(now: float, visited: set[str], slots_left: int,
                                   ordinary_serviced: bool) -> tuple[str, bool, tuple[dict[str,Any],str,str,str]] | None:
    """Choose due work, preserving a slot for ordinary observations if both classes are busy."""
    now_mono = time.monotonic()

    def _delegate_age_exceeded(sess: dict[str, Any]) -> bool:
        d_mono = float(sess.get("delegate_dispatched_mono") or 0.0)
        d_at = float(sess.get("delegate_dispatched_at") or sess.get("last_seen") or 0.0)
        d_orig = float(sess.get("delegate_dispatched_at_orig") or 0.0)
        if d_mono > 0.0 and (d_orig <= 0.0 or abs(d_at - d_orig) < 1.0):
            return (now_mono - d_mono) > _DELEGATE_WATCH_MAX_AGE_SECONDS
        return (now - d_at) > _DELEGATE_WATCH_MAX_AGE_SECONDS

    stale_delegates = [
        u for u, s in _WATCHED_SESSIONS.items()
        if s.get("delegate_task_id") and (
            not _is_delegate_task_active(str(s.get("delegate_task_id") or ""))
            or _delegate_age_exceeded(s)
        )
    ]
    for u in stale_delegates:
        _retire_delegate_locked(u)

    candidates = [
        (max(float(s.get("last_checked_at") or 0),float(s.get("_poll_scheduled_at") or 0)),
         -int(s.get("last_seen") or 0), str(s.get("url") or ""), bool(s.get("delegate_task_id")),s)
        for s in _WATCHED_SESSIONS.values()
        if s.get("url") and str(s.get("url")) not in visited
        and (_ENABLED or bool(s.get("delegate_task_id")))
        and (now - float(s.get("last_seen") or 0)) <= _POLL_SESSION_MAX_AGE_SECONDS
        and now >= float(s.get("next_poll_at") or 0.0)
        and (bool(s.get("delegate_task_id"))
             or (
                 _has_active_pending_locked(s, now)
                 if bool(s.get("auto_resume_paused"))
                 else (_headless_work_active_locked(s, now) or not _is_ordinary_foreground_owned_locked(s, now))
             ))
    ]
    candidates.sort(key=lambda item:item[:4])
    active = next((item for item in candidates if item[3]), None)
    ordinary = next((item for item in candidates if not item[3]), None)
    # The first due formal review goes before maintenance. If both classes
    # remain due, reserve one of the existing slots for ordinary sessions so
    # ongoing reviews cannot starve them indefinitely. Each class retains the
    # previous least-recently-checked ordering.
    if active is not None and (ordinary is None or ordinary_serviced or slots_left > 1):
        chosen = active
    else:
        chosen = ordinary or active
    if chosen is None:
        return None
    sess=chosen[4]
    # Scheduling an attempt (including an early busy/login refusal) is not a
    # successful check. Rotate it out of the head of its class without changing
    # last_checked_at, last_seen, backoff, or any delivery/approval state.
    sess["_poll_scheduled_at"]=now
    binding=(sess,str(sess.get("account_id") or _DEFAULT_ACCOUNT_ID),
             str(sess.get("lock_model") or ""),str(sess.get("delegate_task_id") or ""))
    return chosen[2],chosen[3],binding


def _sweep_delegate_bus_timeouts() -> None:
    """Run layered Schedule-To-Start / Start-To-Close sweep on task_bus and emit activity events."""
    try:
        from task_bus import sweep_timed_out_tasks
        events = sweep_timed_out_tasks(
            schedule_to_start_s=_DELEGATE_SCHEDULE_TO_START_SECONDS,
            start_to_close_s=float(_DELEGATE_WATCH_MAX_AGE_SECONDS),
        )
    except Exception:
        return
    for ev in events:
        task = ev.get("task") or {}
        tid = str(task.get("task_id") or "").strip()
        if not tid:
            continue
        rid = str(task.get("run_id") or "").strip() or tid[-4:]
        mode = str(task.get("mode") or "").strip()
        mode_tag = format_delegate_mode_tag(mode, rid)
        cwd = str(task.get("cwd") or "")
        gkey = str(ev.get("activity_group_key") or "未归属 · 网页委派")
        elapsed = int(float(ev.get("elapsed_sec") or 0.0))
        kind = str(ev.get("kind") or "")
        if kind == "schedule_to_start_stalled":
            _emit_activity(
                "delegate_task",
                tid,
                f"{mode_tag}派发后超过 {elapsed}s 仍未被网页端领取（Schedule-To-Start 告警）",
                status="error",
                category="mutation",
                project_hint=cwd,
                group_key=gkey,
                activity_phase="stalled",
                task_id=tid,
                run_id=rid,
            )
        elif kind == "start_to_close_timeout":
            try:
                retire_delegate_task(tid)
            except Exception:
                pass
            _emit_activity(
                "delegate_task",
                tid,
                f"{mode_tag}执行超时已自动回收（Start-To-Close={elapsed}s）",
                status="error",
                category="mutation",
                project_hint=cwd,
                group_key=gkey,
                activity_phase="failed",
                task_id=tid,
                run_id=rid,
            )

    try:
        from task_bus import reconcile_orphaned_tasks
        orphans = reconcile_orphaned_tasks(lease_grace_s=_DELEGATE_LEASE_GRACE_SECONDS)
    except Exception:
        orphans = []
    for ev in orphans:
        task = ev.get("task") or {}
        tid = str(task.get("task_id") or "").strip()
        if not tid:
            continue
        try:
            retire_delegate_task(tid)
        except Exception:
            pass
        if ev.get("already_reported_wait_ended"):
            continue
        rid = str(task.get("run_id") or "").strip() or tid[-4:]
        mode = str(task.get("mode") or "").strip()
        mode_tag = format_delegate_mode_tag(mode, rid)
        cwd = str(task.get("cwd") or "")
        gkey = str(ev.get("activity_group_key") or "未归属 · 网页委派")
        idle_sec = int(float(ev.get("idle_sec") or 0.0))
        _emit_activity(
            "delegate_task",
            tid,
            f"{mode_tag}调用方失联超过 {idle_sec}s（Lease 租约过期），已自动对账回收",
            status="error",
            category="mutation",
            project_hint=cwd,
            group_key=gkey,
            activity_phase="failed",
            task_id=tid,
            run_id=rid,
        )


def _watcher_poll_loop() -> None:
    """Poll active Gemini URLs fairly, without preempting an in-flight observation."""
    while not _POLLER_STOP.wait(_POLL_INTERVAL_SECONDS):
        _sweep_delegate_bus_timeouts()
        visited: set[str] = set()
        ordinary_serviced = False
        # Re-evaluate between the existing bounded serial calls. A new formal
        # review can take the next slot after a slow ordinary observation ends,
        # but never interrupts it or increases the per-tick request count.
        for slot in range(_POLL_MAX_SESSIONS_PER_TICK):
            if _POLLER_STOP.is_set():
                break
            with _LOCK:
                chosen = _next_watcher_candidate_locked(time.time(), visited,
                    _POLL_MAX_SESSIONS_PER_TICK - slot, ordinary_serviced)
                if chosen is None:
                    break
                url, is_delegate_sess, binding = chosen
                visited.add(url)
                ordinary_serviced = ordinary_serviced or not is_delegate_sess
            try:
                trigger_headless_resume(url, source="poll", _poll_binding=binding)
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
        retired = data.get("retired_delegate_digests")
        if isinstance(retired, list):
            for item in retired[-128:]:
                if isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item):
                    _RETIRED_DELEGATE_DIGESTS[item] = None
        raw_sessions = data.get("sessions") or []
    except Exception:
        return
    with _LOCK:
        _DEFAULT_ACCOUNT_ID = acct
        _ENABLED = saved_enabled
        if isinstance(raw_sessions, list):
            for item in raw_sessions[:_MAX_WATCHED_SESSIONS]:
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
                    "last_fingerprint_hash": str(item.get("last_fingerprint_hash") or "")[:64] if re.fullmatch(r"[a-f0-9]{64}",str(item.get("last_fingerprint_hash") or "")) else "",
                    "last_status": "watching",
                    "resuming_started_at": 0.0,
                    "resume_count": int(item.get("resume_count") or 0),
                    "lock_model": _restore_persisted_lock_model(item.get("lock_model")),
                    "resume_pending": (
                        {}
                        if _is_expired_unknown_pending(_safe_resume_pending(item.get("resume_pending")), time.time())
                        else _safe_resume_pending(item.get("resume_pending"))
                    ),
                    "auto_resume_paused": bool(item.get("auto_resume_paused")),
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
_LOCK_MODEL_INHERIT_TOKENS = frozenset({"default", "inherit"})


def _sanitize_lock_model(raw: str | None) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() in _LOCK_MODEL_OFF_TOKENS or val.lower() in _LOCK_MODEL_INHERIT_TOKENS:
        return ""
    if not _LOCK_MODEL_RE.match(val):
        return ""
    return val


def get_default_headless_lock_model() -> str:
    """Return sanitized local MCP_HEADLESS_LOCK_MODEL default (empty string if unset or off)."""
    return _sanitize_lock_model(os.environ.get("MCP_HEADLESS_LOCK_MODEL", ""))


def _normalize_explicit_lock_model(raw: str | None) -> str | None:
    """Return None when unspecified, '' when explicitly inheriting env default ('default'/'inherit'), 'off' when disabled, or sanitized model name."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val or val.lower() in _LOCK_MODEL_OFF_TOKENS:
        return "off"
    if val.lower() in _LOCK_MODEL_INHERIT_TOKENS:
        return ""
    if not _LOCK_MODEL_RE.match(val):
        return None
    return val


def _restore_persisted_lock_model(raw: Any) -> str:
    if raw is None:
        return ""
    val = str(raw).strip()
    if not val or val.lower() in _LOCK_MODEL_INHERIT_TOKENS:
        return ""
    if val.lower() in _LOCK_MODEL_OFF_TOKENS:
        return "off"
    return val if _LOCK_MODEL_RE.match(val) else ""


def _resolve_effective_lock_model(explicit: str | None, session_val: str = "") -> str:
    """Resolve final lock_model string sent to worker ('off' disables even when env is set; '' explicitly inherits env)."""
    if explicit == "off":
        return "off"
    if explicit == "":
        return _get_env_lock_model()
    if explicit:
        return explicit
    sess_clean = _restore_persisted_lock_model(session_val)
    if sess_clean == "off":
        return "off"
    if sess_clean:
        return sess_clean
    return _get_env_lock_model()


def _get_env_lock_model() -> str:
    return get_default_headless_lock_model()


def register_watched_session(
    url: str,
    title: str = "",
    account_id: str = "",
    account_email: str = "",
    *,
    reset_backoff: bool = False,
    lock_model: str | None = None,
    foreground_visible: bool | None = None,
    auto_resume_enabled: bool | None = None,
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
        if existing and existing.get("delegate_task_id") and not _is_delegate_task_active(str(existing["delegate_task_id"])):
            _retire_delegate_locked(norm_url)
        if _delegate_url_digest(norm_url) in _RETIRED_DELEGATE_DIGESTS:
            return {"delegate_retired": True}
        changed = False
        if existing:
            # Ordinary heartbeat/extension metadata must not rebind a live
            # delegated conversation's account, model, or frozen project.
            if existing.get("delegate_task_id"):
                return dict(existing)
            if auto_resume_enabled is False:
                if not existing.get("auto_resume_paused"):
                    existing["auto_resume_paused"] = True
                    changed = True
            elif auto_resume_enabled is True:
                if existing.get("auto_resume_paused"):
                    existing["auto_resume_paused"] = False
                    changed = True
            if foreground_visible is True:
                existing["foreground_visible_until"] = now + _FOREGROUND_VISIBLE_TTL_SECONDS
            elif foreground_visible is False:
                prev_visible_until = float(existing.get("foreground_visible_until") or 0.0)
                existing["foreground_visible_until"] = 0.0
                in_lease_or_grace = float(existing.get("foreground_lease_until") or 0.0) > now
                if not in_lease_or_grace:
                    existing["foreground_lease_until"] = 0.0
                    existing["foreground_lease_id"] = ""
                    cur_status = str(existing.get("last_status") or "")
                    cur_p = _safe_resume_pending(existing.get("resume_pending"))
                    has_active_p = bool(cur_p and not _is_expired_unknown_pending(cur_p, now))
                    in_cooldown = (now - float(existing.get("last_resumed_at") or 0.0)) < _COOLDOWN_SECONDS
                    if (
                        prev_visible_until > now
                        and not existing.get("auto_resume_paused")
                        and not has_active_p
                        and not in_cooldown
                        and not str(existing.get("last_error") or "").strip()
                        and cur_status in ("watching", "already_resumed", "generating", "still_generating", "resumed")
                    ):
                        existing["next_poll_at"] = 0.0
                        existing["idle_streak"] = 0
            rpc_in_flight = _is_resume_rpc_in_flight_locked(existing, now)
            cur_pending = _safe_resume_pending(existing.get("resume_pending"))
            if cur_pending:
                # Allow ordinary conversations to clear stale unknown placeholders or unlock
                # when the user explicitly interacts, NEVER while an RPC or reservation is actively in flight.
                if not rpc_in_flight and (reset_backoff or _is_expired_unknown_pending(cur_pending, now)):
                    existing.pop("resume_pending", None)
                    existing["last_error"] = ""
                    existing["headless_turn_active"] = False
                    if existing.get("last_status") in (
                        "submit_observation_pending",
                        "resumed",
                        "generating",
                        "still_generating",
                        "approved_permission",
                    ):
                        existing["last_status"] = "watching"
                    changed = True
                else:
                    if changed:
                        _save_watcher_config_locked()
                    return dict(existing)
            elif reset_backoff and not rpc_in_flight:
                existing["headless_turn_active"] = False
                if existing.get("last_status") in ("resumed", "generating", "still_generating", "approved_permission"):
                    existing["last_status"] = "watching"
            existing["last_seen"] = int(now)
            if has_lock_model and clean_lock_model != existing.get("lock_model", ""):
                existing_lock = str(existing.get("lock_model") or "")
                # Explicit 'inherit'/'default' (clean_lock_model == "") is a no-op when
                # the session already resolves to the current env default (e.g. after
                # trigger_headless_resume persisted effective_lock_model), preventing
                # routine 45s heartbeats from wiping idle/error backoff.
                if not (
                    clean_lock_model == ""
                    and existing_lock != "off"
                    and _resolve_effective_lock_model(None, existing_lock) == _get_env_lock_model()
                ):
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
            # 仅在显式重置（新发消息/开始生成）或账号/标题变化时重置巡检退避，常规心跳不打断空闲退避、错误退避或发送宽限期；手动暂停期间不重置为立即可巡检
            if (
                existing.get("last_status") != "unregistered_account"
                and not existing.get("auto_resume_paused")
                and (reset_backoff or changed)
            ):
                grace_until = float(existing.get("foreground_lease_until") or 0.0)
                existing["next_poll_at"] = grace_until if grace_until > now else 0.0
                existing["idle_streak"] = 0
            _refresh_global_last_error_locked()
        else:
            changed = True
            if len(_WATCHED_SESSIONS) >= _MAX_WATCHED_SESSIONS:
                evictable = [k for k, item in _WATCHED_SESSIONS.items()
                             if not item.get("delegate_task_id") and not _safe_resume_pending(item.get("resume_pending"))
                             and not item.get("resuming_started_at")]
                if not evictable:
                    return {"ok": False, "reason": "watcher_capacity"}
                oldest_key = min(evictable, key=lambda k: _WATCHED_SESSIONS[k].get("last_seen", 0))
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
                "foreground_visible_until": (now + _FOREGROUND_VISIBLE_TTL_SECONDS) if foreground_visible is True else 0.0,
                "auto_resume_paused": auto_resume_enabled is False,
            }
            if unregistered_email:
                _refresh_global_last_error_locked()
        if changed:
            _save_watcher_config_locked()
        snap = dict(_WATCHED_SESSIONS[norm_url])
        if not snap.get("account_id") and not snap.get("unregistered_email"):
            snap["account_id"] = _DEFAULT_ACCOUNT_ID
        return snap


def acquire_foreground_resume_lease(
    url: str,
    *,
    title: str = "",
    account_id: str = "",
    account_email: str = "",
    lock_model: str | None = None,
    lease_seconds: float = _FOREGROUND_LEASE_DEFAULT_SECONDS,
) -> dict[str, Any]:
    """Grant a short exclusive foreground sending lease for an ordinary dialogue tab."""
    norm_url = _validate_gemini_url(url)
    raw_acct = str(account_id or "").strip()
    raw_email = str(account_email or "").strip().lower()
    resolved_acct = raw_acct if raw_acct else _resolve_account_id_by_email(raw_email)
    acct = _validate_account_id(resolved_acct) if resolved_acct else ""
    norm_lock_model = _normalize_explicit_lock_model(lock_model)
    has_lock_model = norm_lock_model is not None
    clean_lock_model = norm_lock_model or ""
    ttl = max(_FOREGROUND_LEASE_MIN_SECONDS, min(_FOREGROUND_LEASE_MAX_SECONDS, float(lease_seconds or _FOREGROUND_LEASE_DEFAULT_SECONDS)))
    now = time.time()
    with _LOCK:
        existing = _WATCHED_SESSIONS.get(norm_url)
        if existing and existing.get("delegate_task_id") and not _is_delegate_task_active(str(existing["delegate_task_id"])):
            _retire_delegate_locked(norm_url)
            existing = None
        if _delegate_url_digest(norm_url) in _RETIRED_DELEGATE_DIGESTS:
            return {"ok": False, "reason": "delegate_retired"}
        if existing and existing.get("delegate_task_id"):
            return {"ok": False, "reason": "delegate_managed", "session": summarize_session_for_bridge(existing, now)}
        if existing is not None:
            rpc_in_flight = _is_resume_rpc_in_flight_locked(existing, now)
            pending = _safe_resume_pending(existing.get("resume_pending"))
            if not rpc_in_flight and _is_expired_unknown_pending(pending, now):
                existing.pop("resume_pending", None)
                pending = {}
                _save_watcher_config_locked()

            if _headless_rpc_or_pending_busy_locked(existing, now):
                return {"ok": False, "reason": "headless_in_progress", "session": summarize_session_for_bridge(existing, now)}
            if now - float(existing.get("last_resumed_at") or 0.0) < _COOLDOWN_SECONDS:
                return {"ok": False, "reason": "headless_cooldown", "session": summarize_session_for_bridge(existing, now)}
            if existing.get("foreground_lease_id") and float(existing.get("foreground_lease_until") or 0.0) > now:
                return {"ok": False, "reason": "foreground_leased", "session": summarize_session_for_bridge(existing, now)}
            if now - float(existing.get("last_foreground_resume_at") or 0.0) < _FOREGROUND_SEND_COOLDOWN_SECONDS:
                return {"ok": False, "reason": "cooldown", "session": summarize_session_for_bridge(existing, now)}

            existing["last_seen"] = int(now)
            if title and title.strip()[:120] != existing.get("title"):
                existing["title"] = str(title).strip()[:120]
            if acct and acct != existing.get("account_id"):
                existing["account_id"] = acct
                existing["unregistered_email"] = ""
            if has_lock_model and clean_lock_model != existing.get("lock_model", ""):
                existing["lock_model"] = clean_lock_model
        else:
            if len(_WATCHED_SESSIONS) >= _MAX_WATCHED_SESSIONS:
                evictable = [k for k, item in _WATCHED_SESSIONS.items()
                             if not item.get("delegate_task_id") and not _safe_resume_pending(item.get("resume_pending"))
                             and not item.get("resuming_started_at")]
                if not evictable:
                    return {"ok": False, "reason": "watcher_capacity"}
                oldest_key = min(evictable, key=lambda k: _WATCHED_SESSIONS[k].get("last_seen", 0))
                _WATCHED_SESSIONS.pop(oldest_key, None)
            existing = {
                "url": norm_url,
                "title": str(title or "").strip()[:120] or norm_url.rsplit("/", 1)[-1],
                "account_id": acct,
                "unregistered_email": "",
                "last_seen": int(now),
                "last_resumed_at": 0,
                "last_checked_at": 0,
                "last_fingerprint": "",
                "last_status": "watching",
                "last_error": "",
                "next_poll_at": 0.0,
                "resuming_started_at": 0.0,
                "resume_count": 0,
                "idle_streak": 0,
                "lock_model": clean_lock_model,
            }
            _WATCHED_SESSIONS[norm_url] = existing
            _save_watcher_config_locked()

        lease_id = uuid.uuid4().hex[:10]
        existing["foreground_lease_id"] = lease_id
        existing["foreground_lease_until"] = now + ttl
        existing["foreground_visible_until"] = max(float(existing.get("foreground_visible_until") or 0.0), now + ttl)
        existing["last_foreground_resume_at"] = now
        existing["next_poll_at"] = max(float(existing.get("next_poll_at") or 0.0), now + ttl)
        existing["idle_streak"] = 0
        return {
            "ok": True,
            "reason": "granted",
            "lease_id": lease_id,
            "expires_in": int(ttl),
            "session": summarize_session_for_bridge(existing, now),
        }


def release_foreground_resume_lease(
    url: str,
    *,
    lease_id: str = "",
    sent: bool = False,
) -> dict[str, Any]:
    """Release an ordinary conversation's foreground sending lease after completion or abort."""
    norm_url = _validate_gemini_url(url)
    clean_id = str(lease_id or "").strip()
    now = time.time()
    with _LOCK:
        sess = _WATCHED_SESSIONS.get(norm_url)
        if not sess or sess.get("delegate_task_id"):
            return {"ok": True, "released": False}
        cur_id = str(sess.get("foreground_lease_id") or "")
        if not cur_id or not clean_id or cur_id != clean_id:
            return {"ok": True, "released": False}
        sess["foreground_lease_id"] = ""
        if sent:
            grace_until = now + _FOREGROUND_SEND_GRACE_SECONDS
            sess["foreground_lease_until"] = grace_until
            sess["last_foreground_resume_at"] = now
            sess["next_poll_at"] = max(float(sess.get("next_poll_at") or 0.0), grace_until)
        else:
            sess["foreground_lease_until"] = 0.0
            sess["last_foreground_resume_at"] = 0.0
            if (
                not str(sess.get("last_error") or "").strip()
                and sess.get("last_status") != "unregistered_account"
                and not sess.get("auto_resume_paused")
            ):
                sess["next_poll_at"] = 0.0
        return {"ok": True, "released": True, "session": summarize_session_for_bridge(sess, now)}


def is_managed_resume_session(url: str) -> bool:
    """Boolean only for the bridge: a registered delegate/pending watch owns sending."""
    try:
        normalized = _validate_gemini_url(url)
    except ValueError:
        return False
    with _LOCK:
        session = _WATCHED_SESSIONS.get(normalized) or {}
        return bool((session and _ENABLED) or session.get("delegate_task_id") or session.get("resume_pending")
                    or _delegate_url_digest(normalized) in _RETIRED_DELEGATE_DIGESTS)


def trigger_headless_resume(
    url: str,
    *,
    title: str = "",
    account_id: str = "",
    account_email: str = "",
    fingerprint: str = "",
    source: str = "trigger",
    lock_model: str | None = None,
    _poll_binding: tuple[dict[str,Any],str,str,str] | None = None,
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
        if _delegate_url_digest(norm_url) in _RETIRED_DELEGATE_DIGESTS:
            return {"ok": False, "reason": "delegate_retired"}
        existing_sess = _WATCHED_SESSIONS.get(norm_url)
        if is_poll:
            # A scheduled observation cannot create a session that has been
            # removed, nor follow a replacement URL/account/model/task binding.
            # Registration remains a separate action, never a side effect of poll.
            if existing_sess is None:
                return {"ok":False,"reason":"watcher_unregistered"}
            effective_account=str(existing_sess.get("account_id") or _DEFAULT_ACCOUNT_ID)
            effective_model=str(existing_sess.get("lock_model") or "")
            effective_task=str(existing_sess.get("delegate_task_id") or "")
            if _poll_binding is not None and (existing_sess is not _poll_binding[0]
                    or (effective_account,effective_model,effective_task) != _poll_binding[1:]):
                return {"ok":False,"reason":"watcher_poll_stale"}
            if ((acct and acct != effective_account) or unregistered_email
                    or (has_lock_model and clean_lock_model != effective_model)):
                return {"ok":False,"reason":"watcher_poll_binding_mismatch"}
        is_delegate_sess = bool(existing_sess and existing_sess.get("delegate_task_id"))
        if not _ENABLED and not is_delegate_sess:
            return {"ok": False, "reason": "watcher_disabled", "message": "无头后台续接守护未开启"}
        if is_delegate_sess and not _is_delegate_task_active(str(existing_sess.get("delegate_task_id") or "")):
            _retire_delegate_locked(norm_url)
            return {"ok": True, "reason": "delegate_done"}
        bound_sess = bool(existing_sess and (is_delegate_sess or existing_sess.get("resume_pending")))
        if bound_sess:
            if ((acct and acct != existing_sess.get("account_id")) or unregistered_email
                    or (has_lock_model and clean_lock_model != existing_sess.get("lock_model", ""))):
                return {"ok": False, "reason": "delegate_binding_mismatch",
                        "error": "委派会话已绑定原账号和模型，未发送续接消息"}
        sess = existing_sess
        now = time.time()
        if sess is None:
            if len(_WATCHED_SESSIONS) >= _MAX_WATCHED_SESSIONS:
                evictable = [k for k, item in _WATCHED_SESSIONS.items()
                             if not item.get("delegate_task_id") and not _safe_resume_pending(item.get("resume_pending"))
                             and not item.get("resuming_started_at")]
                if not evictable:
                    return {"ok": False, "reason": "watcher_capacity"}
                oldest_key = min(evictable, key=lambda k: _WATCHED_SESSIONS[k].get("last_seen", 0))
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
            if not is_delegate_sess and float(sess.get("foreground_lease_until") or 0.0) > now:
                return {
                    "ok": False,
                    "reason": "foreground_leased",
                    "account_id": str(sess.get("account_id") or _DEFAULT_ACCOUNT_ID),
                }
            if not is_delegate_sess and sess.get("auto_resume_paused") and not _has_active_pending_locked(sess, now):
                return {
                    "ok": False,
                    "reason": "paused_by_user",
                    "account_id": str(sess.get("account_id") or _DEFAULT_ACCOUNT_ID),
                }
            if not is_poll and not bound_sess:
                sess["last_seen"] = int(now)
                sess["next_poll_at"] = 0.0
                sess["idle_streak"] = 0
                # Explicit handoff from page (only when no active foreground lease/grace exists) yields visible flag.
                sess["foreground_visible_until"] = 0.0
                sess["foreground_lease_until"] = 0.0
                sess["foreground_lease_id"] = ""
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
        if _is_resume_rpc_in_flight_locked(sess, now):
            return {"ok": False, "reason": "in_progress", "account_id": target_account}
        last_fp = str(sess.get("last_fingerprint") or "")
        last_fp_hash = str(sess.get("last_fingerprint_hash") or "")
        pending = _safe_resume_pending(sess.get("resume_pending"))
        if _is_expired_unknown_pending(pending, now):
            sess.pop("resume_pending", None)
            pending = {}
            if not is_delegate_sess:
                _save_watcher_config_locked()
        if not is_delegate_sess and not pending and sess.get("auto_resume_paused"):
            return {"ok": False, "reason": "paused_by_user", "account_id": target_account}
        if is_poll and not is_delegate_sess and not _headless_work_active_locked(sess, now) and _is_ordinary_foreground_owned_locked(sess, now):
            return {"ok": False, "reason": "foreground_active", "account_id": target_account}
        if is_poll and not is_delegate_sess and _AISTUDIO_BUSY.get(target_account, 0) > 0:
            sess["next_poll_at"] = now + _POLL_LOGIN_BACKOFF_SECONDS
            return {"ok": False, "reason": "account_busy", "account_id": target_account}
        if fp and last_fp == fp and not pending:
            return {"ok": True, "reason": "already_resumed", "account_id": target_account}
        if now - float(sess.get("last_resumed_at") or 0) < _COOLDOWN_SECONDS:
            return {"ok": False, "reason": "cooldown", "account_id": target_account}

        effective_lock_model = (str(sess.get("lock_model") or "off") if bound_sess
            else _resolve_effective_lock_model(norm_lock_model if has_lock_model else None,
                                              str(sess.get("lock_model") or "")))
        proc = _ensure_worker_locked()
        sess["last_status"] = "checking" if is_poll else "resuming"
        sess["resuming_started_at"] = now
        # Reserve an attempt before RPC; if its reply is lost, conservatively
        # retain unknown (with TTL) rather than risk submitting twice. No raw text here.
        req_id = uuid.uuid4().hex[:10]
        attempt_record = pending or {"id": req_id, "kind": "unknown", "created_at": int(now)}
        sess["resume_pending"] = attempt_record
        sess["resume_rpc_id"] = req_id
        bound_task_id = str(sess.get("delegate_task_id") or "")
        if not pending:
            sess["account_id"] = target_account
            sess["lock_model"] = effective_lock_model
            if not is_delegate_sess and _save_watcher_config_locked() is False:
                sess.pop("resume_pending", None)
                sess.pop("resume_rpc_id", None)
                sess["resuming_started_at"] = 0.0
                sess["last_status"] = "watcher_state_write_failed"
                sess["last_error"] = "未能保存续接防重票，未发送"
                sess["next_poll_at"] = now + _POLL_ERROR_BACKOFF_SECONDS
                _refresh_global_last_error_locked()
                _record_event("error", norm_url, "未能保存续接防重票，未发送", target_account)
                return {"ok": False, "reason": "watcher_state_write_failed", "error": "未能保存续接防重票，未发送"}
        bound_record = sess

    def owns_reservation_locked() -> bool:
        return (_WATCHED_SESSIONS.get(norm_url) is bound_record
                and bound_record.get("resume_rpc_id") == req_id
                and _safe_resume_pending(bound_record.get("resume_pending")) == attempt_record
                and bound_record.get("account_id") == target_account
                and bound_record.get("lock_model") == effective_lock_model
                and str(bound_record.get("delegate_task_id") or "") == bound_task_id)

    def may_send_locked() -> bool:
        return (owns_reservation_locked()
                and _delegate_url_digest(norm_url) not in _RETIRED_DELEGATE_DIGESTS
                and (_is_delegate_task_active(bound_task_id) if bound_task_id else (
                    _ENABLED and (bool(pending) or not bound_record.get("auto_resume_paused"))
                )))

    def reject_unsent_locked(reason: str) -> dict[str, Any]:
        # A pre-write rejection proves only this reservation was not sent.
        # Never clear a replacement's ticket or an older unknown attempt.
        if owns_reservation_locked():
            bound_record["resuming_started_at"] = 0.0
            bound_record["last_status"] = reason
            bound_record.pop("resume_rpc_id", None)
            if not pending:
                bound_record.pop("resume_pending", None)
                if not bound_task_id and _save_watcher_config_locked() is False:
                    bound_record["resume_pending"] = attempt_record
                    bound_record["last_status"] = "submit_observation_pending"
        return {"ok": False, "reason": reason, "account_id": target_account}

    delegate_tid = ""
    delegate_prompt = ""
    with _LOCK:
        if not may_send_locked():
            reason = (
                "paused_by_user"
                if (not bound_task_id and not pending and bound_record.get("auto_resume_paused"))
                else "resume_binding_changed"
            )
            return reject_unsent_locked(reason)
        if bound_task_id:
            # Always pass delegate_task_id so the worker can attach to the live isolated delegate tab
            # for instant permission auto-approve; only include delegate_prompt when nudging is due.
            delegate_tid = bound_task_id
            nudge_count = int(bound_record.get("delegate_nudge_count") or 0)
            max_nudges = int(bound_record.get("delegate_max_nudges") or 6)
            last_touch = max(
                float(bound_record.get("delegate_dispatched_at") or 0.0),
                float(bound_record.get("delegate_last_nudge_at") or 0.0),
                float(bound_record.get("last_resumed_at") or 0.0),
            )
            if pending.get("kind") == "nudge" or (not pending and nudge_count < max_nudges and (now - last_touch) >= 35.0):
                delegate_prompt = (
                    f"请继续完成委派任务 {bound_task_id} 的核查；如已核查完毕请立即调用 "
                    f"report_task_done(task_id=\"{bound_task_id}\", ...) 回传完整结构化 JSON 报告（含全部问题与未查项）；"
                    "若本轮工具调用次数受限尚未查完，请在回复末尾单独一行输出 [NEED_MCP_RESUME]。"
                )

    cmd_payload = {
        "id": req_id,
        "cmd": "resume",
        "url": norm_url,
        "account_id": target_account,
        "last_fingerprint": last_fp,
        "last_fingerprint_hash": last_fp_hash,
        "poll_mode": is_poll,
        "lock_model": effective_lock_model,
        "resume_attempt_id": attempt_record["id"],
        **({"observe_pending": pending} if pending else {}),
    }
    if delegate_tid:
        cmd_payload["delegate_task_id"] = delegate_tid
        if delegate_prompt:
            cmd_payload["delegate_prompt"] = delegate_prompt

    reply_ready = threading.Event()
    def apply_reply(response: dict[str, Any], *, late: bool = False) -> dict[str, Any]:
        return _apply_resume_reply(norm_url=norm_url, bound_record=bound_record, target_account=target_account,
            effective_lock_model=effective_lock_model, bound_task_id=bound_task_id, req_id=req_id,
            pending=pending, attempt_record=attempt_record, fp=fp, is_poll=is_poll, res=response, late=late)

    def late_resume_reply(response: dict[str, Any]) -> None:
        if reply_ready.wait(5.0):
            apply_reply(response, late=True)

    try:
        res = _worker_rpc(cmd_payload, _WORKER_RPC_TIMEOUT_SECONDS, proc=proc, guard_account=target_account,
                          late_resume_reply=late_resume_reply, guard_resume=may_send_locked)
    except (_AccountBusy, _WorkerRestarting, _ResumeBindingChanged) as exc:
        with _LOCK:
            if isinstance(exc, _ResumeBindingChanged):
                reason = (
                    "paused_by_user"
                    if (not bound_task_id and not pending and bound_record.get("auto_resume_paused"))
                    else "resume_binding_changed"
                )
            else:
                reason = "login_in_progress"
            return reject_unsent_locked(reason)
    except Exception as exc:
        err_text = redact_secrets(str(exc))
        with _LOCK:
            _LAST_ERROR = err_text
            if owns_reservation_locked():
                bound_record["last_status"] = "submit_observation_pending"
                bound_record["last_error"] = "续接请求回复未收到，等待确认，未重发"
                bound_record["resuming_started_at"] = 0.0
                bound_record["next_poll_at"] = time.time() + _POLL_ERROR_BACKOFF_SECONDS
            _record_event("error", norm_url, "续接请求回复未收到，等待确认，未重发", target_account)
        if not isinstance(exc, TimeoutError):
            _drop_dead_worker(proc)
        return {"ok": False, "reason": "submit_observation_pending", "error": "续接请求回复未收到，等待确认，未重发"}
    finally:
        reply_ready.set()

    try:
        return apply_reply(res)
    finally:
        _finish_resume_reply(proc, req_id)


# These worker outcomes either precede the resume click or positively
# identify an already observed user turn. Generic errors are not proof.
_LATE_RESUME_NO_SEND = frozenset({
    "login_in_progress", "account_busy", "auth_required", "wrong_account_or_missing",
    "no_composer", "load_timeout", "still_generating", "idle", "no_sentinel",
    "conversation_not_ready", "already_resumed", "draft_present", "model_lock_blocked",
    "conversation_changed", "focus_failed", "send_button_missing", "approved_permission",
})


def _safe_resume_ack(res: dict[str, Any], pending: dict[str, Any],
                          attempt_record: dict[str, Any], is_delegate: bool) -> bool:
    reason = res.get("reason")
    if type(res.get("ok")) is not bool or not isinstance(reason, str):
        return False
    attempt = _safe_resume_pending(res.get("resume_attempt"))
    if pending:
        return (res["ok"] is True and reason == "resume_observed" and
                attempt == pending and pending.get("kind") in ("sentinel", "nudge", "unknown"))
    if reason in _LATE_RESUME_NO_SEND and not res.get("resume_attempt"):
        # A normal idle/result ACK is a completed original command, not
        # a new attempt and not a request to send again. Reject inconsistent
        # success flags as malformed rather than treating them as no-send.
        if reason == "still_generating":
            return True  # poll and direct user calls report different ok flags
        if reason in ("idle","already_resumed","approved_permission"):
            return res["ok"] is True
        return res["ok"] is False
    if (attempt.get("id") != attempt_record.get("id") or
            attempt.get("kind") not in ("sentinel", "nudge") or
            (attempt.get("kind") == "nudge" and not is_delegate)):
        return False
    return ((res["ok"] is False and reason == "submit_unconfirmed") or
            (res["ok"] is True and
             ((reason == "resumed" and attempt["kind"] == "sentinel") or
              (reason == "delegate_nudged" and attempt["kind"] == "nudge"))))


def _clear_delegate_stall_state_locked(sess: dict[str, Any] | None) -> None:
    if not isinstance(sess, dict):
        return
    sess.pop("visible_progress_signature", None)
    sess.pop("visible_progress_seen", None)
    sess.pop("visible_progress_max_turns", None)
    sess.pop("visible_progress_max_chars", None)
    sess.pop("last_visible_progress_at", None)
    sess.pop("visible_stall_reported", None)


def _apply_resume_reply(*, norm_url: str, bound_record: dict[str, Any], target_account: str,
                        effective_lock_model: str, bound_task_id: str, req_id: str,
                        pending: dict[str, Any], attempt_record: dict[str, Any], fp: str,
                        is_poll: bool, res: dict[str, Any], late: bool = False) -> dict[str, Any]:
    global _LAST_ERROR, _TOTAL_RESUMED
    delegate_activity: tuple[str, str, str, str, str] | None = None
    with _LOCK:
        sess = _WATCHED_SESSIONS.get(norm_url)
        if (sess is not bound_record or sess.get("resume_rpc_id") != req_id
                or _safe_resume_pending(sess.get("resume_pending")) != attempt_record
                or sess.get("account_id") != target_account
                or sess.get("lock_model") != effective_lock_model
                or str(sess.get("delegate_task_id") or "") != bound_task_id):
            return {"ok": False, "reason": "conversation_changed"}
        if bound_task_id and not _is_delegate_task_active(bound_task_id):
            _retire_delegate_locked(norm_url)
            return {"ok": True, "reason": "delegate_done"}
        reason_code = str(res.get("reason") or "")
        ack_safe = _safe_resume_ack(res, pending, attempt_record, bool(bound_task_id))
        # Timeliness isn't evidence of delivery. Even on-time generic worker
        # errors may have occurred after the click; preserve the original
        # pending guard unless the same attempt has a positively known result.
        if not ack_safe:
            reason_code = "submit_observation_pending"
        prior_snapshot = dict(sess)
        prior_total = _TOTAL_RESUMED
        ordinary_resume_event = ""
        sess.pop("resume_rpc_id", None)
        confirmed_observation = (ack_safe and bool(pending) and res.get("ok") is True and reason_code == "resume_observed"
                                 and _safe_resume_pending(res.get("resume_attempt")) == pending
                                 and pending.get("kind") in ("sentinel", "nudge", "unknown"))
        if not confirmed_observation and (pending or reason_code in ("submit_unconfirmed", "submit_observation_pending")):
            reply_attempt = _safe_resume_pending(res.get("resume_attempt"))
            if ack_safe and not pending and reply_attempt.get("id") == attempt_record["id"]:
                sess["resume_pending"] = reply_attempt
            first_unknown = not pending
            sess["last_checked_at"] = int(time.time())
            sess["resuming_started_at"] = 0.0
            sess["last_status"] = "submit_observation_pending"
            sess["last_error"] = "上次续接提交待确认，未重复发送"
            sess["next_poll_at"] = time.time() + _POLL_ERROR_BACKOFF_SECONDS
            _refresh_global_last_error_locked()
            if not sess.get("delegate_task_id"):
                _save_watcher_config_locked()
            if first_unknown:
                _record_event("skip", norm_url, "续接提交待确认，未重发", target_account)
                if sess.get("delegate_task_id"):
                    _emit_activity("delegate_task", str(sess["delegate_task_id"]), "续接提交待确认，未重发",
                        status="error", group_key=str(sess.get("delegate_activity_group") or "未归属 · 网页委派"))
            return {"ok": False, "reason": "submit_observation_pending", "error": "上次续接提交待确认，未重复发送"}
        sess.pop("resume_pending", None)
        # Pending removal and consumed fingerprint are persisted together
        # after the result has been applied, never an intermediate empty state.
        if confirmed_observation:
            if pending.get("kind") == "unknown" or res.get("cleared_without_resume") is True:
                reason_code = "idle"
                sess["last_checked_at"] = int(time.time())
                sess["resuming_started_at"] = 0.0
                sess["last_status"] = "watching"
                sess["last_error"] = ""
                sess["headless_turn_active"] = False
                sess["next_poll_at"] = 0.0
                sess["idle_streak"] = 0
                _clear_delegate_stall_state_locked(sess)
                _refresh_global_last_error_locked()
                if not sess.get("delegate_task_id"):
                    _save_watcher_config_locked()
                return {"ok": True, "reason": "pending_cleared", "account_id": target_account}
            reason_code = "delegate_nudged" if pending.get("kind") == "nudge" else "resumed"
        is_delegate = bool(sess and sess.get("delegate_task_id"))
        d_tid = str((sess or {}).get("delegate_task_id") or "")
        d_proj = str((sess or {}).get("project_hint") or "")
        d_group = str((sess or {}).get("delegate_activity_group") or "未归属 · 网页委派")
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
                sess["next_poll_at"] = (now_f + 35.0) if sess.get("delegate_task_id") else (now_f + _COOLDOWN_SECONDS)
                sess["idle_streak"] = 0
                # The exact attempt, not a newer visible model fingerprint,
                # determines which sentinel was consumed.
                original = pending if confirmed_observation else _safe_resume_pending(res.get("resume_attempt"))
                sess["last_fingerprint_hash"] = original["fingerprint_hash"]
                sess["last_fingerprint"] = ""
                sess["last_status"] = reason_code
                sess["last_error"] = ""
                sess["delegate_transient_error_streak"] = 0
                _clear_delegate_stall_state_locked(sess)
                if not is_delegate:
                    sess["headless_turn_active"] = True
                sess["resume_count"] = int(sess.get("resume_count") or 0) + 1
                if d_tid:
                    from task_bus import observe_delegate_followup
                    observe_delegate_followup(d_tid)
                if reason_code == "delegate_nudged":
                    sess["delegate_nudge_count"] = int(sess.get("delegate_nudge_count") or 0) + 1
                    sess["delegate_last_nudge_at"] = now_f
            _refresh_global_last_error_locked()
            if reason_code == "delegate_nudged":
                _record_event("resumed", norm_url, f"委派任务未完成，已催办续查（账号 {target_account}）", target_account)
                if d_tid:
                    delegate_activity = (
                        d_tid,
                        f"{d_tag}Gemini 网页端委派任务未完成，已催办续查（账号 {target_account}）",
                        "ok",
                        d_proj,
                        d_group,
                    )
            else:
                mode_txt = "后台主动巡检并已自动续接" if is_poll else "无头后台已自动续接"
                if is_delegate:
                    _record_event("resumed", norm_url, f"{mode_txt}（账号 {target_account}）", target_account)
                else:
                    ordinary_resume_event = f"{mode_txt}（账号 {target_account}）"
        elif res.get("ok") and reason_code == "approved_permission":
            if sess is not None:
                now_f = time.time()
                sess["last_status"] = "approved_permission"
                sess["last_error"] = ""
                sess["delegate_transient_error_streak"] = 0
                sess["idle_streak"] = 0
                sess["next_poll_at"] = now_f + (4.0 if res.get("live_tab") else 15.0)
                if sess.get("delegate_task_id"):
                    sess["last_visible_progress_at"] = now_f
                    sess.pop("visible_stall_reported", None)
            _refresh_global_last_error_locked()
            btn_lbl = str(res.get("label") or "允许")
            _record_event("resumed", norm_url, f"已自动点击权限弹窗「{btn_lbl}」（账号 {target_account}）", target_account)
            if is_delegate and d_tid:
                delegate_activity = (
                    d_tid,
                    f"{d_tag}已自动点击 Gemini 网页端权限弹窗「{btn_lbl}」（账号 {target_account}）",
                    "ok",
                    d_proj,
                    d_group,
                )
        elif reason_code == "login_in_progress":
            if sess is not None:
                sess["last_status"] = "login_in_progress"
                sess["last_error"] = ""
                sess["next_poll_at"] = time.time() + _POLL_LOGIN_BACKOFF_SECONDS
            _refresh_global_last_error_locked()
        elif reason_code in ("already_resumed", "still_generating") or (is_poll and reason_code in ("idle", "draft_present")):
            if sess is not None:
                sess["last_error"] = ""
                sess["delegate_transient_error_streak"] = 0
                if sess.get("delegate_task_id"):
                    sess["last_status"] = reason_code
                    sess["idle_streak"] = 0
                    sess["next_poll_at"] = time.time() + (5.0 if res.get("live_tab") else 20.0)
                    meter = res.get("progress_meter")
                    sig = ()
                    if reason_code == "still_generating" and isinstance(meter, dict):
                        nums = tuple(meter.get(k) for k in ("user_turns", "model_turns", "visible_chars"))
                        digest = str(meter.get("fingerprint_hash") or "")
                        if all(type(v) is int and v >= 0 for v in nums) and re.fullmatch(r"[0-9a-f]{64}", digest):
                            sig = (*nums, digest)
                    if sig:
                        observed_at = time.time()
                        turns = (sig[0], sig[1])
                        chars = sig[2]
                        seen_sigs = sess.get("visible_progress_seen")
                        if not isinstance(seen_sigs, list):
                            seen_sigs = []
                            sess["visible_progress_seen"] = seen_sigs
                        first_obs = "visible_progress_signature" not in sess
                        prev_max_turns = sess.get("visible_progress_max_turns") or (0, 0)
                        prev_max_chars = int(sess.get("visible_progress_max_chars") or 0)
                        monotonic_advance = (
                            turns > prev_max_turns
                            or (turns == prev_max_turns and chars > prev_max_chars)
                        )
                        is_unseen = sig not in seen_sigs
                        if first_obs:
                            sess["visible_progress_signature"] = sig
                            seen_sigs.append(sig)
                            sess["visible_progress_max_turns"] = turns
                            sess["visible_progress_max_chars"] = chars
                            sess["last_visible_progress_at"] = observed_at
                        elif (is_unseen and not sess.get("visible_stall_reported")) or monotonic_advance:
                            sess["visible_progress_signature"] = sig
                            if is_unseen:
                                seen_sigs.append(sig)
                                if len(seen_sigs) > 32:
                                    del seen_sigs[:-32]
                            if turns > prev_max_turns:
                                sess["visible_progress_max_turns"] = turns
                                sess["visible_progress_max_chars"] = chars
                            elif turns == prev_max_turns and chars > prev_max_chars:
                                sess["visible_progress_max_chars"] = chars
                            sess["last_visible_progress_at"] = observed_at
                            if sess.pop("visible_stall_reported", False):
                                delegate_activity = (d_tid, f"{d_tag}观察到目标会话可见进展恢复", "ok", d_proj, d_group)
                        elif observed_at - float(sess.get("last_visible_progress_at") or observed_at) >= _DELEGATE_VISIBLE_STALL_SECONDS:
                            age = int(observed_at - sess["last_visible_progress_at"])
                            sess["last_status"] = "suspected_stalled"
                            if not sess.get("visible_stall_reported"):
                                sess["visible_stall_reported"] = True
                                delegate_activity = (d_tid, f"{d_tag}疑似停滞：仍显示生成中，{age} 秒未观察到可见回复/轮次变化；不能排除后台工作，未停止或重发", "error", d_proj, d_group)
                    elif reason_code != "still_generating":
                        _clear_delegate_stall_state_locked(sess)
                elif reason_code == "still_generating":
                    sess["last_status"] = "generating"
                    sess["next_poll_at"] = 0.0
                    sess["idle_streak"] = 0
                elif reason_code == "draft_present":
                    sess["last_status"] = "draft_present"
                    sess["headless_turn_active"] = False
                    sess["next_poll_at"] = time.time() + _POLL_DRAFT_BACKOFF_SECONDS
                    sess["idle_streak"] = 0
                else:
                    streak = int(sess.get("idle_streak") or 0) + 1
                    sess["idle_streak"] = streak
                    sess["last_status"] = "already_resumed" if reason_code == "already_resumed" else "watching"
                    sess["headless_turn_active"] = False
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
                sess["headless_turn_active"] = False
                if is_poll:
                    if sess.get("delegate_task_id") and reason_code in _DELEGATE_TRANSIENT_ERROR_REASONS:
                        streak = int(sess.get("delegate_transient_error_streak") or 0)
                        sess["delegate_transient_error_streak"] = streak + 1
                        backoff = (
                            _DELEGATE_TRANSIENT_BACKOFF_SCHEDULE[streak]
                            if streak < len(_DELEGATE_TRANSIENT_BACKOFF_SCHEDULE)
                            else _POLL_ERROR_BACKOFF_SECONDS
                        )
                        sess["next_poll_at"] = time.time() + backoff
                    else:
                        sess["next_poll_at"] = time.time() + _POLL_ERROR_BACKOFF_SECONDS
            _record_event("skip", norm_url, f"未续接：{reason}", target_account)
            if is_delegate and d_tid:
                delegate_activity = (
                    d_tid,
                    f"{d_tag}Gemini 网页端巡检未续接：{reason}",
                    "error",
                    d_proj,
                    d_group,
                )

        if sess is not None and not sess.get("delegate_task_id"):
            if _save_watcher_config_locked() is False:
                # Disk still contains the reserved pending guard. Keep the
                # same restriction in memory; if the ACK includes the exact
                # attempt, it remains observable, never eligible for replay.
                guard = pending or _safe_resume_pending(res.get("resume_attempt")) or attempt_record
                sess.clear(); sess.update(prior_snapshot)
                sess.pop("resume_rpc_id", None)
                sess["resume_pending"] = guard
                sess["resuming_started_at"] = 0.0
                sess["last_status"] = "submit_observation_pending"
                sess["last_error"] = "续接结果保存失败，未重复发送"
                sess["next_poll_at"] = time.time() + _POLL_ERROR_BACKOFF_SECONDS
                _TOTAL_RESUMED = prior_total
                _refresh_global_last_error_locked()
                _record_event("error", norm_url, "续接结果保存失败，未重复发送", target_account)
                return {"ok": False, "reason": "submit_observation_pending", "error": "续接结果保存失败，未重复发送"}
            if ordinary_resume_event:
                _record_event("resumed", norm_url, ordinary_resume_event, target_account)

    if delegate_activity is not None:
        dtid, dsummary, dstatus, dhint, dgroup = delegate_activity
        _emit_activity("delegate_task", dtid, dsummary, status=dstatus, category="mutation", project_hint=dhint, group_key=dgroup)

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


_GEMINI_WEB_DISPATCH_BUSY: dict[str, int] = {}
_GEMINI_WEB_DISPATCH_LOCKS = weakref.WeakValueDictionary()


def _active_delegate_account_counts_locked() -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in _WATCHED_SESSIONS.values():
        if s.get("delegate_task_id") and _is_delegate_task_active(str(s.get("delegate_task_id") or "")):
            acct = str(s.get("account_id") or _DEFAULT_ACCOUNT_ID).strip()
            counts[acct] = counts.get(acct, 0) + 1
    return counts


from mcp_server.soft_cooldown import DEFAULT_SOFT_COOLDOWN_TTL_S as _SOFT_COOLDOWN_TTL_S, SoftCooldownStore

_SOFT_COOLDOWN_STATE_PATH = (
    None
    if (
        ("unittest" in sys.modules and _WATCHER_CONFIG_DIR == _DEFAULT_WATCHER_CONFIG_DIR)
        or os.environ.get("MCP_SOFT_COOLDOWN_PERSIST", "").strip().lower() in ("0", "false", "no", "off")
    )
    else (_WATCHER_CONFIG_DIR / "soft_cooldown.json")
)
_SOFT_COOLDOWN_STORE = SoftCooldownStore(
    default_ttl_s=_SOFT_COOLDOWN_TTL_S,
    state_path=_SOFT_COOLDOWN_STATE_PATH,
)
_SOFT_COOLDOWN: dict[tuple[str, str], dict[str, float | int]] = _SOFT_COOLDOWN_STORE.entries


def _record_soft_failure_locked(backend: str, acct: str, *, threshold: int = 2, ttl_s: float = _SOFT_COOLDOWN_TTL_S) -> None:
    _SOFT_COOLDOWN_STORE.record_failure(backend, acct, threshold=threshold, ttl_s=ttl_s)


def _clear_soft_cooldown_locked(backend: str, acct: str) -> None:
    _SOFT_COOLDOWN_STORE.clear(backend, acct)


def _is_soft_cooled_down_locked(backend: str, acct: str) -> bool:
    return _SOFT_COOLDOWN_STORE.is_cooled_down(backend, acct)


def _order_gemini_web_candidates_locked(candidates: list[str]) -> list[str]:
    """优先选择无并发投递占用、未触发软降权、无活跃委派页、无 AI Studio 占用的空闲号；同级别保持原有先后。"""
    _expire_stale_sessions_locked()
    delegate_counts = _active_delegate_account_counts_locked()
    return sorted(
        candidates,
        key=lambda a: (
            max(0, _GEMINI_WEB_DISPATCH_BUSY.get(a, 0)),
            1 if _is_soft_cooled_down_locked("gemini-web", a) else 0,
            delegate_counts.get(a, 0),
            max(0, _AISTUDIO_BUSY.get(a, 0)),
        ),
    )


def _gemini_dispatch_busy_add(acct: str, delta: int) -> None:
    if not acct:
        return
    with _LOCK:
        n = _GEMINI_WEB_DISPATCH_BUSY.get(acct, 0) + delta
        if n > 0:
            _GEMINI_WEB_DISPATCH_BUSY[acct] = n
        else:
            _GEMINI_WEB_DISPATCH_BUSY.pop(acct, None)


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
    group_key: str = "",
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
        for cand in _gemini_web_preferred_accounts():
            if cand not in excluded and cand not in candidates:
                candidates.append(cand)
        if first_acct not in excluded and first_acct not in candidates:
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
            reason in ("navigate_timeout", "dispatch_timeout", "no_concrete_chat_url")
            and str(result.get("submission_state") or "") == "not_sent"
        ):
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
    remaining_candidates = list(candidates)
    while remaining_candidates:
        with _LOCK:
            if not explicit_pinned and len(remaining_candidates) > 1:
                ordered_rem = _order_gemini_web_candidates_locked(remaining_candidates)
            else:
                ordered_rem = list(remaining_candidates)
            acct = ordered_rem[0]
            remaining_candidates.remove(acct)
            _GEMINI_WEB_DISPATCH_BUSY[acct] = _GEMINI_WEB_DISPATCH_BUSY.get(acct, 0) + 1
            acct_lock = _GEMINI_WEB_DISPATCH_LOCKS.get(acct)
            if acct_lock is None:
                acct_lock = threading.Lock()
                _GEMINI_WEB_DISPATCH_LOCKS[acct] = acct_lock
        has_next = bool(remaining_candidates)
        lock_acquired = False
        try:
            if _login_launching(acct):
                res: dict[str, Any] = {"ok": False, "reason": "account_busy", "error": "这个号正在打开登录窗口", "account_id": acct}
            else:
                lock_acquired = acct_lock.acquire(timeout=45.0)
                if not lock_acquired:
                    res = {
                        "ok": False,
                        "reason": "account_busy",
                        "submission_state": "not_sent",
                        "error": f"账号 {acct} 正在执行另一路委派投递，等待超时",
                        "account_id": acct,
                    }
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
                    except (_AccountBusy, _WorkerRestarting):
                        res = {"ok": False, "reason": "account_busy", "error": "这个号正在打开登录窗口", "account_id": acct}
                    except Exception as exc:
                        err_text = redact_secrets(str(exc))
                        with _LOCK:
                            _record_event("error", "https://gemini.google.com/app", f"委派投递失败：{err_text}", acct)
                        if not isinstance(exc, TimeoutError):
                            _drop_dead_worker(proc)
                        return {"ok": False, "reason": "worker_error", "error": err_text}
        finally:
            if lock_acquired:
                acct_lock.release()
            _gemini_dispatch_busy_add(acct, -1)

        if res.get("error"):
            res["error"] = redact_secrets(str(res["error"]))
        res["account_id"] = acct
        if res.get("ok"):
            with _LOCK:
                _clear_soft_cooldown_locked("gemini-web", acct)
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
            live_without_url = bool(not concrete and res.get("liveDelegateTab"))
            _emit_activity(
                "delegate_task",
                tid_clean,
                (
                    f"{mode_tag}CDP 已投递到 {acct}{model_desc}（会话={chat_url}，已挂接轮询）"
                    if concrete
                    else (
                        f"{mode_tag}CDP 已投递到 {acct}{model_desc}，页面仍在生成但尚未分配具体会话链接（已保留常驻标签页继续执行，url={chat_url}）"
                        if live_without_url
                        else f"{mode_tag}CDP 投递完成但未取得具体会话链接（url={chat_url}，账号={acct}）"
                    )
                ),
                status="ok" if (concrete or live_without_url) else "error",
                category="mutation",
                project_hint=project_hint,
                group_key=group_key or "未归属 · 网页委派",
            )
            _register_delegate_watch(
                chat_url,
                task_id=tid_clean,
                account_id=acct,
                lock_model=effective_lock_model,
                mode=mode,
                run_id=run_id or tid_clean[-4:],
                project_hint=project_hint,
                group_key=group_key or "未归属 · 网页委派",
            )
            if live_without_url and tid_clean:
                with _LOCK:
                    _DELEGATE_CHAT_BY_TASK[tid_clean] = {
                        "url": "",
                        "account_id": acct,
                        "mode": str(mode or "").strip(),
                        "run_id": str(run_id or tid_clean[-4:]).strip(),
                        "project_hint": str(project_hint or "").strip(),
                        "group_key": group_key or "未归属 · 网页委派",
                        "cleanup_scheduled": True,
                    }
                    while len(_DELEGATE_CHAT_BY_TASK) > 128:
                        _DELEGATE_CHAT_BY_TASK.pop(next(iter(_DELEGATE_CHAT_BY_TASK)))
            # If the delegated task already finished & reported while dispatch was still settling,
            # schedule optional chat cleanup now (idempotent via cleanup_scheduled).
            if (concrete or live_without_url) and tid_clean:
                try:
                    import task_bus

                    done_rec = task_bus.get_task(tid_clean)
                    done_state = str(done_rec.get("state") or "") if isinstance(done_rec, dict) else ""
                    if done_state in _DELEGATE_TERMINAL_STATES:
                        retire_delegate_task(tid_clean)
                    if concrete and done_state in {"passed", "failed"}:
                        schedule_delegate_chat_cleanup(task_id=tid_clean, task_state=done_state)
                except Exception:
                    pass
            return res

        last_res = res
        if (
            str(res.get("reason") or "") == "model_lock_blocked"
            and str(res.get("status") or "") == "no_picker"
            and str(res.get("submission_state") or "") == "not_sent"
        ):
            with _LOCK:
                _record_soft_failure_locked("gemini-web", acct, threshold=2)
        err_brief = str(res.get("error") or res.get("reason") or "error")[:120]
        if has_next and _is_presend_rotatable(res):
            with _LOCK:
                if not explicit_pinned and len(remaining_candidates) > 1:
                    next_acct = _order_gemini_web_candidates_locked(remaining_candidates)[0]
                else:
                    next_acct = remaining_candidates[0]
            _emit_activity(
                "delegate_task",
                tid_clean,
                f"{mode_tag}CDP 投递前受阻（账号={acct}，原因={err_brief}），自动切换账号 {next_acct} 重试",
                status="error",
                category="mutation",
                project_hint=project_hint,
                group_key=group_key or "未归属 · 网页委派",
            )
            continue

        _emit_activity(
            "delegate_task",
            tid_clean,
            f"{mode_tag}CDP 投递失败（账号={acct}，原因={err_brief}）",
            status="error",
            category="mutation",
            project_hint=project_hint,
            group_key=group_key or "未归属 · 网页委派",
        )
        return res
    return last_res


def _delegate_auto_delete_mode() -> str:
    """Return 'all', 'passed', or '' based on MCP_DELEGATE_AUTO_DELETE_CHAT."""
    raw = os.environ.get("MCP_DELEGATE_AUTO_DELETE_CHAT", "").strip().lower()
    if raw in {"1", "true", "yes", "on", "all", "reported", "done"}:
        return "all"
    if raw in {"passed", "pass", "ok"}:
        return "passed"
    return ""


def delete_delegate_chat(
    url: str,
    *,
    account_id: str = "",
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    """Delete a specific delegated Gemini Web /app/<chat_id> conversation via headless Chrome CDP."""
    try:
        norm_url = _validate_gemini_url(url)
    except ValueError as exc:
        return {"ok": False, "deleted": False, "reason": "invalid_url", "error": redact_secrets(str(exc))}
    m = _GEMINI_URL_RE.match(norm_url)
    if not m or len(m.group(1)) < 6:
        return {"ok": False, "deleted": False, "reason": "invalid_url", "error": "仅支持删除具体 /app/<chat_id> 委派会话"}

    raw_acct = str(account_id or "").strip() or _DEFAULT_ACCOUNT_ID
    try:
        acct = _validate_account_id(raw_acct)
    except ValueError as exc:
        return {"ok": False, "deleted": False, "reason": "invalid_account", "error": redact_secrets(str(exc))}

    if _POLLER_STOP.is_set():
        return {"ok": False, "deleted": False, "reason": "shutting_down", "account_id": acct}

    try:
        with _LOCK:
            if _POLLER_STOP.is_set():
                return {"ok": False, "deleted": False, "reason": "shutting_down", "account_id": acct}
            _expire_stale_sessions_locked()
            if acct in _LOGIN_LAUNCHING or _AISTUDIO_BUSY.get(acct, 0) > 0 or _GEMINI_WEB_DISPATCH_BUSY.get(acct, 0) > 0:
                return {"ok": False, "deleted": False, "reason": "account_busy", "account_id": acct}
            proc = _ensure_worker_locked()
    except Exception as exc:
        return {
            "ok": False,
            "deleted": False,
            "reason": "worker_unavailable",
            "error": redact_secrets(str(exc)),
            "account_id": acct,
        }

    cmd_payload = {
        "id": uuid.uuid4().hex[:10],
        "cmd": "delete_chat",
        "url": norm_url,
        "account_id": acct,
    }
    try:
        res = _worker_rpc(cmd_payload, max(15.0, float(timeout_seconds)), proc=proc, guard_account=acct)
    except (_AccountBusy, _WorkerRestarting):
        return {"ok": False, "deleted": False, "reason": "account_busy", "account_id": acct}
    except Exception as exc:
        err_text = redact_secrets(str(exc))
        if not isinstance(exc, TimeoutError):
            _drop_dead_worker(proc)
        return {"ok": False, "deleted": False, "reason": "worker_error", "error": err_text, "account_id": acct}

    if isinstance(res, dict):
        if res.get("error"):
            res["error"] = redact_secrets(str(res["error"]))
        res["account_id"] = acct
        return res
    return {"ok": False, "deleted": False, "reason": "invalid_response", "account_id": acct}


def schedule_delegate_chat_cleanup(
    *,
    task_id: str,
    task_state: str,
    delay_seconds: float = 6.0,
) -> bool:
    """Optionally auto-delete a finished delegated Gemini Web chat in the background (non-blocking)."""
    policy = _delegate_auto_delete_mode()
    if not policy:
        return False
    norm_state = str(task_state or "").strip().lower()
    if policy == "passed":
        if norm_state != "passed":
            return False
    elif norm_state not in {"passed", "failed"}:
        return False

    tid = str(task_id or "").strip()
    if not tid:
        return False

    with _LOCK:
        rec = _DELEGATE_CHAT_BY_TASK.get(tid)
        if not rec or rec.get("cleanup_scheduled"):
            return False
        rec["cleanup_scheduled"] = True
        info = dict(rec)
        watched = _WATCHED_SESSIONS.get(info["url"])
        if watched and str(watched.get("delegate_task_id") or "") == tid:
            _retire_delegate_locked(info["url"])

    mode_tag = format_delegate_mode_tag(info.get("mode", ""), info.get("run_id", "") or tid[-4:])
    settle = max(0.0, float(delay_seconds))
    retry_wait = 15.0 if settle > 0 else 0.0

    def _run_cleanup() -> None:
        try:
            if settle > 0 and _POLLER_STOP.wait(settle):
                return
            if _POLLER_STOP.is_set():
                return
            res = delete_delegate_chat(info["url"], account_id=info.get("account_id") or _DEFAULT_ACCOUNT_ID)
            if not res.get("ok") and res.get("reason") in ("account_busy", "sidebar_not_loaded"):
                if retry_wait > 0 and _POLLER_STOP.wait(retry_wait):
                    return
                if _POLLER_STOP.is_set():
                    return
                res = delete_delegate_chat(info["url"], account_id=info.get("account_id") or _DEFAULT_ACCOUNT_ID)
            if res.get("reason") == "shutting_down" or _POLLER_STOP.is_set():
                return

            acct = str(res.get("account_id") or info.get("account_id") or _DEFAULT_ACCOUNT_ID)
            reason = redact_secrets(str(res.get("reason") or "unknown")).strip()[:64] or "unknown"
            if res.get("deleted"):
                msg = f"{mode_tag}已自动删除已完成委派会话（账号 {acct}）"
            elif reason == "not_found":
                msg = f"{mode_tag}委派会话已不在侧边栏，无需删除（账号 {acct}）"
            else:
                diag_note = ""
                diag = res.get("sidebarDiag")
                if reason == "sidebar_not_loaded" and isinstance(diag, dict):
                    parts = [
                        f"exp:{int(bool(diag.get('expanded')))}",
                        f"w:{int(diag.get('navWidth') or 0)}",
                        f"tog:{int(bool(diag.get('hasToggle')))}",
                        f"conv:{int(diag.get('convCount') or 0)}",
                    ]
                    nav_tag = re.sub(r"[^a-z0-9_-]", "", str(diag.get("navTag") or "").lower())[:24]
                    if nav_tag:
                        parts.append(f"tag:{nav_tag}")
                    toggle_aria = redact_secrets(str(diag.get("toggleAria") or "")).replace("/", " ").strip()[:24]
                    if toggle_aria:
                        parts.append(f"aria:{toggle_aria}")
                    raw_tids = diag.get("sampleTestIds")
                    if isinstance(raw_tids, list):
                        clean_tids = [
                            re.sub(r"[^A-Za-z0-9_-]", "", str(x))[:32]
                            for x in raw_tids[:4]
                            if isinstance(x, str) and x.strip()
                        ]
                        clean_tids = [x for x in clean_tids if x]
                        if clean_tids:
                            parts.append(f"tids:{','.join(clean_tids)}")
                    shot = os.path.basename(str(diag.get("screenshot") or "").strip())
                    if shot and re.fullmatch(r"[A-Za-z0-9_.-]+\.png", shot):
                        parts.append(f"shot:{shot}")
                    diag_note = "，diag=" + "/".join(parts)
                msg = f"{mode_tag}自动删除委派会话已跳过（账号 {acct}，原因={reason}{diag_note}）"
            with _LOCK:
                _record_event("delegate_chat_cleanup", info["url"], msg, acct)
            _emit_activity(
                "delegate_task",
                tid,
                msg,
                status="ok",
                category="mutation",
                project_hint=info.get("project_hint", ""),
                group_key=info.get("group_key") or "未归属 · 网页委派",
            )
        except Exception as exc:
            err_brief = redact_secrets(str(exc)).strip()[:64] or "error"
            acct = str(info.get("account_id") or _DEFAULT_ACCOUNT_ID)
            msg = f"{mode_tag}自动删除委派会话异常跳过（账号 {acct}，原因={err_brief}）"
            try:
                with _LOCK:
                    _record_event("delegate_chat_cleanup", info["url"], msg, acct)
                _emit_activity(
                    "delegate_task",
                    tid,
                    msg,
                    status="ok",
                    category="mutation",
                    project_hint=info.get("project_hint", ""),
                    group_key=info.get("group_key") or "未归属 · 网页委派",
                )
            except Exception:
                pass

    try:
        t = threading.Thread(target=_run_cleanup, name=f"headless-delegate-cleanup-{tid[-8:]}", daemon=True)
        t.start()
    except Exception:
        with _LOCK:
            cur = _DELEGATE_CHAT_BY_TASK.get(tid)
            if cur:
                cur["cleanup_scheduled"] = False
        return False
    return True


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
        return {"ok": False, "reason": "worker_unavailable", "error": err_text, "account_id": acct, "failure_stage": "browser_connect", "submission_state": "not_sent"}

    try:
        res = _worker_rpc(cmd_payload, clamped_timeout + 25.0, proc=proc, guard_account=acct)
    except (_AccountBusy, _WorkerRestarting):
        return {"ok": False, "reason": "account_busy", "error": "这个号正在打开登录窗口", "account_id": acct}
    except Exception as exc:
        err_text = redact_secrets(str(exc))
        with _LOCK:
            _record_event("error", "https://aistudio.google.com/prompts/new_chat", f"AI Studio 网页端调用失败：{err_text}", acct)
        if not isinstance(exc, TimeoutError):
            _drop_dead_worker(proc)
        return {"ok": False, "reason": "worker_error", "error": err_text, "account_id": acct, "failure_stage": "transport", "submission_state": "unknown"}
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


# Serialize the last pre-submit cooldown check and recording the reply on
# the same account. The JS worker queue alone can start the next job before
# Python has persisted the first job's quota failure.
_AISTUDIO_TURN_LOCKS = weakref.WeakValueDictionary()


def _aistudio_guarded_turn(
    acct: str, model: str, timeout: float, send: Callable[[float], dict[str, Any]],
    *, finalize: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    with _LOCK:
        turn_lock = _AISTUDIO_TURN_LOCKS.get(acct)
        if turn_lock is None:
            turn_lock = threading.Lock()
            _AISTUDIO_TURN_LOCKS[acct] = turn_lock
    if not turn_lock.acquire(timeout=max(0.0, timeout)):
        return {"ok": False, "reason": "account_busy", "failure_stage": "transport",
                "submission_state": "not_sent", "_quota_guard_wait": True}
    try:
        hold = _aistudio_account_quota_hold(acct, model)
        if hold is not None:
            res = {"ok": False, "reason": "quota_exceeded", "failure_stage": "quota",
                   "submission_state": "not_sent", "_local_quota_skip": True,
                   "error": "AI Studio 配额冷却中，未发送请求", **hold}
        else:
            remaining = deadline - time.monotonic()
            # The worker clamps to 15s. Don't restart a full minimum turn
            # after waiting away the caller's budget (allow lock overhead).
            if remaining < 14.95:
                return {"ok": False, "reason": "timeout", "failure_stage": "transport",
                        "submission_state": "not_sent", "_quota_guard_wait": True}
            res = send(remaining)
            if res.get("reason") == "quota_exceeded":
                entry = _mark_aistudio_account_exhausted_today(
                    acct, quota_kind=_classify_aistudio_quota_notice(res), model=model, result=res)
                res.update(_aistudio_quota_diagnostics(entry))
        if finalize is not None:
            finalize(res)
        return res
    finally:
        turn_lock.release()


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


def _active_delegate_accounts_locked() -> set[str]:
    """Accounts currently holding an active Gemini Web delegate watch session."""
    return {
        str(s.get("account_id") or _DEFAULT_ACCOUNT_ID).strip()
        for s in _WATCHED_SESSIONS.values()
        if s.get("delegate_task_id") and _is_delegate_task_active(str(s.get("delegate_task_id") or ""))
    }


def _order_by_idle(candidates: list[str]) -> list[str]:
    """完全空着的号排前面，其次是仅挂着隔离委派页的号，最后是 AI Studio 在用号；原有先后不变。"""
    with _LOCK:
        _expire_stale_sessions_locked()
        ai_busy = {a for a, n in _AISTUDIO_BUSY.items() if n > 0}
        delegate_busy = _active_delegate_accounts_locked()
    return (
        [a for a in candidates if a not in ai_busy and a not in delegate_busy]
        + [a for a in candidates if a not in ai_busy and a in delegate_busy]
        + [a for a in candidates if a in ai_busy]
    )


def _reserve_next_account(candidates: list[str]) -> str:
    """在锁里优先挑既无 AI Studio 占用又无活跃委派页的号（其次任意非 AI Studio 忙号），并立刻记为在用。"""
    with _LOCK:
        _expire_stale_sessions_locked()
        delegate_busy = _active_delegate_accounts_locked()
        pick = next(
            (a for a in candidates if _AISTUDIO_BUSY.get(a, 0) <= 0 and a not in delegate_busy),
            None,
        )
        if pick is None:
            pick = next((a for a in candidates if _AISTUDIO_BUSY.get(a, 0) <= 0), candidates[0])
        _AISTUDIO_BUSY[pick] = _AISTUDIO_BUSY.get(pick, 0) + 1
    return pick


def _wait_for_idle_account(candidates: list[str], deadline: float, max_wait: float = 300.0, *, model: str = "") -> None:
    """全部号都在忙时最多等 max_wait 秒，等出一个未耗尽配额的空号再开始，免得排在忙号后面干等。"""
    def _ready_or_none_usable() -> bool:
        usable = [a for a in candidates if not _is_aistudio_account_exhausted_today(a, model)]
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

    Transient not-sent failures get one more full rotation while time remains (unless fail_fast_if_busy=True).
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
    # 额度用完的号不算：剩下的号均为可重试的未发出故障时再整轮试一次
    tried = [a for a in attempts if a.get("status") == "failed" and a.get("reason") != "quota_exceeded"]
    remaining = deadline - time.monotonic()
    if (
        not fail_fast_if_busy
        and not res.get("ok")
        and not res.get("needs_human")
        and tried
        and all(str(a.get("reason") or "") in _AISTUDIO_TRANSIENT_FAILURES and
                _aistudio_failure_meta(a)["submission_state"] == "not_sent" for a in tried)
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

    # Bounded single auto-retry when every account hit quota_exceeded and at least one
    # reported an explicit short_rate countdown within budget (e.g. 429 retry in 30s).
    short_delays = [
        int(a["retry_after_seconds"])
        for a in attempts
        if a.get("status") == "failed"
        and a.get("reason") == "quota_exceeded"
        and a.get("quota_kind") == "short_rate"
        and a.get("submission_state") in ("not_sent", "rejected")
        and type(a.get("retry_after_seconds")) is int
        and 1 <= a["retry_after_seconds"] <= 120
    ]
    if (
        not fail_fast_if_busy
        and not res.get("ok")
        and not res.get("needs_human")
        and res.get("reason") == "quota_exceeded"
        and short_delays
    ):
        wait_s = min(short_delays) + 2.0
        remaining = deadline - time.monotonic()
        if remaining >= wait_s + 45.0:
            wait_msg = f"AI Studio 触发短时限流，等待 {int(round(wait_s))}s 解锁后自动重试一次"
            with _LOCK:
                _record_event("account_rotate", "https://aistudio.google.com/prompts/new_chat", wait_msg, "")
            _emit_activity(
                "delegate_aistudio_web",
                f"{model}/{thinking}",
                f"{mode_tag}{wait_msg}",
                status="ok",
                project_hint=project_hint,
                group_key=group_key,
            )
            time.sleep(wait_s)
            retry_rem = deadline - time.monotonic()
            if retry_rem >= 30.0:
                retry = _run_aistudio_web_rotation(
                    prompt_text=prompt_text,
                    attachments=attachments,
                    account_id=account_id,
                    model=model,
                    thinking=thinking,
                    timeout_seconds=retry_rem,
                    keep_session=keep_session,
                    project_hint=project_hint,
                    group_key=group_key,
                    mode=mode,
                    run_id=run_id,
                    fail_fast_if_busy=fail_fast_if_busy,
                )
                retry["attempts"] = attempts + list(retry.get("attempts") or [])
                retry["short_rate_waited_seconds"] = int(round(wait_s))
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
    def send(remaining: float) -> dict[str, Any]:
        with _LOCK:
            if _AISTUDIO_SESSIONS.get(sid) is not sess:
                return {"ok": False, "reason": "session_gone", "submission_state": "not_sent",
                        "error": "这个追问对话已关闭，不发送新的请求"}
        try:
            res = _worker_rpc(
                {
                    "cmd": "aistudio_followup",
                    "session_id": sid,
                    "prompt_text": clean_prompt,
                    "timeout_ms": int(remaining * 1000),
                    "attachments": [str(p) for p in (attachments or []) if str(p or "").strip()][:6],
                },
                remaining + 25.0,
                proc=owner,
            )
        except _WorkerRestarting:
            return {"ok":False,"reason":"runtime_restarting","submission_state":"not_sent"}
        except TimeoutError as exc:
            res = {"ok": False, "reason": "timeout", "error": redact_secrets(str(exc)), "failure_stage": "transport", "submission_state": "unknown"}
        except Exception as exc:
            res = {"ok": False, "reason": "worker_error", "error": redact_secrets(str(exc)), "failure_stage": "transport", "submission_state": "unknown"}
            _drop_dead_worker(owner)
        return res

    def finalize(res: dict[str, Any]) -> None:
        # Invalidate a failed/unknown session before releasing the turn lock,
        # so a waiter with a stale session reference cannot re-submit.
        if res.get("reason") == "runtime_restarting":
            return
        with _LOCK:
            if _AISTUDIO_SESSIONS.get(sid) is not sess:
                return
            if res.get("ok") or (
                res.get("keep_session")
                and (res.get("reason") == "media_terms_required" or res.get("resumable"))
            ):
                sess["last_used"] = time.monotonic()
                return
        aistudio_close_session(session_id=sid)

    res = _aistudio_guarded_turn(acct, str(sess.get("model") or ""), clamped, send, finalize=finalize)
    res.pop("_quota_guard_wait", None)
    res.pop("_local_quota_skip", None)
    if res.get("error"):
        res["error"] = redact_secrets(str(res["error"]))
    if res.get("text"):
        res["text"] = redact_secrets(str(res["text"]))
    if res.get("partial_reply"):
        res["partial_reply"] = redact_secrets(str(res["partial_reply"]))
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
        _wait_for_idle_account(candidates, total_deadline, model=model)

    attempts: list[dict[str, str]] = []
    any_needs_human = False
    auth_required_accounts: list[str] = []
    all_quota = True
    last_res: dict[str, Any] = {}
    multi_account = len(candidates) > 1
    if multi_account:
        with _LOCK:
            remaining_accts = sorted(
                candidates,
                key=lambda a: 1 if _is_soft_cooled_down_locked("aistudio-web", a) else 0,
            )
    else:
        remaining_accts = list(candidates)

    while remaining_accts:
        if fail_fast_if_busy:
            with _LOCK:
                _expire_stale_sessions_locked()
                delegate_busy = _active_delegate_accounts_locked()
                idle_pick = next(
                    (a for a in remaining_accts if _AISTUDIO_BUSY.get(a, 0) <= 0 and a not in delegate_busy),
                    None,
                )
                if idle_pick is None:
                    idle_pick = next((a for a in remaining_accts if _AISTUDIO_BUSY.get(a, 0) <= 0), None)
                if idle_pick is not None:
                    _AISTUDIO_BUSY[idle_pick] = _AISTUDIO_BUSY.get(idle_pick, 0) + 1
            if idle_pick is None:
                acct = remaining_accts.pop(0)
                quota_hold = _aistudio_account_quota_hold(acct, model)
                if quota_hold is not None:
                    attempts.append({"account_id": acct, "status": "skipped", "reason": "quota_exhausted_today"})
                    continue
                all_quota = False
                last_res = {
                    "ok": False,
                    "reason": "account_busy",
                    "failure_stage": "transport",
                    "submission_state": "not_sent",
                    "account_id": acct,
                    "error": f"账号 {acct} 正忙，跳过阻塞等待",
                }
                attempts.append({
                    "account_id": acct,
                    "status": "failed",
                    "reason": "account_busy",
                    "failure_stage": "transport",
                    "submission_state": "not_sent",
                })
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
        def record_skip(meta: dict[str, Any]) -> None:
            # Keep the legacy response reason for existing clients.
            attempts.append({"account_id": acct, "status": "skipped", "reason": "quota_exhausted_today"})
            _emit_activity(
                "delegate_aistudio_web", f"{acct} · {model}/{thinking}",
                f"{mode_tag}AI Studio 账号 {acct} 处于配额冷却中，跳过（{_aistudio_quota_activity_text(meta)}）",
                status="ok", project_hint=project_hint, group_key=group_key,
            )

        quota_hold = _aistudio_account_quota_hold(acct, model)
        if quota_hold is not None:
            if reserved:
                _aistudio_busy_add(acct, -1)
            record_skip(quota_hold)
            continue

        remaining = total_deadline - time.monotonic()
        if attempts and remaining < 15.0:
            if reserved:
                _aistudio_busy_add(acct, -1)
            attempts.append({"account_id": acct, "status": "skipped", "reason": "budget_exhausted"})
            all_quota = False
            break

        has_usable_next = False
        if has_next:
            with _LOCK:
                rem_snapshot = list(remaining_accts)
                busy_snapshot = dict(_AISTUDIO_BUSY)
            for cand in rem_snapshot:
                if _aistudio_account_quota_hold(cand, model) is not None:
                    continue
                if fail_fast_if_busy and busy_snapshot.get(cand, 0) > 0:
                    continue
                has_usable_next = True
                break
        slice_floor = 95.0 if fail_fast_if_busy else 45.0
        if not multi_account:
            per_attempt_timeout = clamped_timeout
        elif has_usable_next and remaining >= slice_floor:
            # Reserve at least 15s (up to 25% of remaining) so a hanging account can still rotate on timeout
            per_attempt_timeout = min(clamped_timeout, max(30.0, remaining * 0.75))
        else:
            per_attempt_timeout = min(clamped_timeout, max(15.0, remaining))
        if not reserved:
            _aistudio_busy_add(acct, 1)
        def send(available: float) -> dict[str, Any]:
            _emit_activity(
                "delegate_aistudio_web",
                f"{acct} · {model}/{thinking}",
                f"{mode_tag}AI Studio 网页端开始尝试账号 {acct}（附件={len(clean_attachments)}，超时={int(per_attempt_timeout)}s）",
                status="ok",
                project_hint=project_hint,
                group_key=group_key,
            )
            return _run_aistudio_web_single(
                acct=acct,
                clean_prompt=clean_prompt,
                attachments=clean_attachments,
                model=model,
                thinking=thinking,
                timeout_seconds=available,
                keep_session=keep_session,
            )
        kept = False
        with _LOCK:
            epoch_before = _LOGIN_EPOCH.get(acct, 0)
        try:
            res = _aistudio_guarded_turn(acct, model, per_attempt_timeout, send)
            owner = res.pop("_proc", None)
            if res.get("partial_reply"):
                res["partial_reply"] = redact_secrets(str(res["partial_reply"]))
            keep_resumable = bool(res.get("keep_session") and res.get("resumable") and res.get("partial_reply"))
            sid = str(res.get("session_id") or "") if (res.get("ok") or keep_resumable) else ""
            if sid and owner is not None and owner.poll() is None:
                # 留着的对话继续占着这个号，关掉或过期时再放开；这期间号被拿去开登录窗口，对话已被关掉，不再记
                with _LOCK:
                    if acct not in _LOGIN_LAUNCHING and _LOGIN_EPOCH.get(acct, 0) == epoch_before:
                        _AISTUDIO_SESSIONS[sid] = {"account_id": acct, "last_used": time.monotonic(), "proc": owner, "model": model}
                        kept = True
                if not kept:
                    res.pop("session_id", None)
                    res.pop("resumable", None)
            elif sid:
                res.pop("session_id", None)  # 跑它的工作进程已经没了，这个对话不能再追问
                res.pop("resumable", None)
        finally:
            if not kept:
                _aistudio_busy_add(acct, -1)
        res.pop("_quota_guard_wait", None)
        if res.pop("_local_quota_skip", False):
            record_skip(res)
            continue
        if res.get("ok"):
            with _LOCK:
                _clear_soft_cooldown_locked("aistudio-web", acct)
            attempts.append({"account_id": acct, "status": "ok"})
            res["account_id"] = acct
            res["attempts"] = attempts
            return res

        reason = str(res.get("reason") or "error")
        if reason == "permission_denied":
            with _LOCK:
                _record_soft_failure_locked("aistudio-web", acct, threshold=1)
        elif reason in ("model_not_set", "auth_required", "media_terms_required"):
            with _LOCK:
                _record_soft_failure_locked("aistudio-web", acct, threshold=2)
        failure_meta = _aistudio_failure_meta(res)
        res.update(failure_meta)
        observed = res.get("failure_observed_after_ms")
        retry_reason = res.get("retried_after")
        diagnostics = ({"failure_observed_after_ms": observed} if type(observed) is int and 0 <= observed <= 1200000 else {})
        if isinstance(retry_reason,str) and retry_reason in ("permission_denied","ui_not_ready","composer_lost","worker_unavailable"):
            diagnostics["retried_after"] = retry_reason
        if reason == "quota_exceeded":
            q_kind = _safe_aistudio_quota_kind(res.get("quota_kind"))
            if q_kind != "unknown":
                diagnostics["quota_kind"] = q_kind
            r_after = res.get("retry_after_seconds")
            if type(r_after) is int and 1 <= r_after <= 300:
                diagnostics["retry_after_seconds"] = r_after
        attempts.append({"account_id": acct, "status": "failed", "reason": reason, **failure_meta, **diagnostics})
        last_res = res

        if reason == "quota_exceeded":
            quota_text = _aistudio_quota_activity_text(res)
            if failure_meta["submission_state"] == "unknown":
                all_quota = False
                _emit_activity("delegate_aistudio_web", f"{acct} · {model}/{thinking}",
                               f"{mode_tag}AI Studio 配额信号已记录，但本轮提交结果未确认，停止自动重投（{quota_text}）",
                               status="error", project_hint=project_hint, group_key=group_key)
                break
            short_cd = res.get("retry_after_seconds")
            cd_desc = (
                f"冷却 {max(short_cd + 2, 10)} 秒"
                if (type(short_cd) is int and 1 <= short_cd <= 300 and not res.get("quota_provider_reset_at"))
                else f"冷却 {int(_aistudio_quota_cooldown_seconds() // 60)} 分钟"
            )
            _emit_activity(
                "delegate_aistudio_web",
                f"{acct} · {model}/{thinking}",
                (
                    f"{mode_tag}AI Studio 账号 {acct} 触发配额上限（{cd_desc}，{quota_text}），"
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

        if failure_meta["submission_state"] not in ("not_sent", "rejected"):
            status_msg = (
                f"{mode_tag}AI Studio 检测到模型静默降级（期望={model}，实际={res.get('observed_model') or '未知'}），已拦截结果"
                if reason == "model_downgraded"
                else f"{mode_tag}AI Studio 执行状态未确认（{reason}，阶段={failure_meta['failure_stage']}），停止自动重投"
            )
            _emit_activity("delegate_aistudio_web", f"{acct} · {model}/{thinking}",
                           status_msg,
                           status="error", project_hint=project_hint, group_key=group_key)
            break
        if not multi_account or reason not in _AISTUDIO_ROTATABLE_FAILURES:
            break

        next_desc = "自动切换下一账号" if has_next else "本轮已无其他可切账号"
        _emit_activity(
            "delegate_aistudio_web",
            f"{acct} · {model}/{thinking}",
            f"{mode_tag}AI Studio 账号 {acct} 失败（{reason}，阶段={failure_meta['failure_stage']}，提交={failure_meta['submission_state']}），{next_desc}",
            status="error",
            project_hint=project_hint,
            group_key=group_key,
        )
        with _LOCK:
            _record_event(
                "account_rotate",
                "https://aistudio.google.com/prompts/new_chat",
                f"AI Studio 账号 {acct} 失败（{reason}，阶段={failure_meta['failure_stage']}），{next_desc}",
                acct,
            )

    if attempts and all_quota:
        quota_out: dict[str, Any] = {
            "ok": False,
            "reason": "quota_exceeded",
            "submission_state": "rejected",
            "failure_stage": "quota",
            "account_id": attempts[-1]["account_id"],
            "error": f"所有 AI Studio 账号（{', '.join(candidates)}）当前均在配额冷却中",
            "attempts": attempts,
        }
        if last_res.get("partial_reply"):
            quota_out["partial_reply"] = last_res["partial_reply"]
            if last_res.get("partial_reply_chars"):
                quota_out["partial_reply_chars"] = last_res["partial_reply_chars"]
        return quota_out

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
