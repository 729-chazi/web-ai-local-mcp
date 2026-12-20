"""独立高思考红队质询模块：复用本机免费 AI Studio Web 多账号轮换，绝不触碰付费 API。"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from secrets_guard import redact_secrets

_DEFAULT_REDTEAM_TIMEOUT = 55.0
_MIN_REDTEAM_TIMEOUT = 15.0
_MAX_REDTEAM_TIMEOUT = 120.0
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def is_redteam_enabled() -> bool:
    raw = str(os.environ.get("MCP_REDTEAM_ENABLED", "1") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_redteam_timeout() -> float:
    raw = str(os.environ.get("MCP_REDTEAM_TIMEOUT", str(int(_DEFAULT_REDTEAM_TIMEOUT))) or "").strip()
    try:
        val = float(raw)
    except ValueError:
        val = _DEFAULT_REDTEAM_TIMEOUT
    return max(_MIN_REDTEAM_TIMEOUT, min(val, _MAX_REDTEAM_TIMEOUT))


def _build_redteam_prompt(plan_payload: dict[str, Any]) -> str:
    """构造无历史包袱的反方质询提示词，强制输出严格 JSON。"""
    goal = str(plan_payload.get("goal") or "").strip()[:400]
    current_state = str(plan_payload.get("current_state") or "").strip()[:1200]
    alternatives = str(plan_payload.get("alternatives") or "").strip()[:800]
    sibling_scan = str(plan_payload.get("sibling_scan") or "").strip()[:800]
    planned_files = [str(f) for f in (plan_payload.get("planned_files") or [])][:30]
    verify_plan = str(plan_payload.get("verify_plan") or "").strip()[:400]

    body = {
        "goal": goal,
        "current_state": current_state,
        "alternatives": alternatives,
        "sibling_scan": sibling_scan,
        "planned_files": planned_files,
        "verify_plan": verify_plan,
    }
    serialized = redact_secrets(json.dumps(body, ensure_ascii=False, indent=2))
    return (
        "You are an independent, adversarial senior software architect performing a fast pre-execution red-team review.\n"
        "Challenge the proposed engineering plan below with zero sunk-cost bias:\n"
        "1. Is there a more root-cause or simpler approach than patching symptoms?\n"
        "2. Which invariants, data compatibility rules, concurrency locks, or public contracts could break?\n"
        "3. Did the sibling_scan miss obvious parallel code paths, callers, or twin modules?\n"
        "Only set verdict='block' for genuine architectural blockers, data loss/security risks, or major missed scope. "
        "Minor suggestions belong in warnings.\n"
        "Return STRICT JSON ONLY with this schema:\n"
        '{"verdict":"pass|warn|block","blockers":["..."],"warnings":["..."],"missed_siblings":["..."],"better_approach":"..."}\n\n'
        f"PLAN:\n{serialized}"
    )


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    m = _JSON_FENCE_RE.search(text)
    if m:
        try:
            parsed = json.loads(m.group(1).strip())
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        start = text.find("{", pos)
        if start < 0:
            return None
        try:
            parsed, _end = decoder.raw_decode(text, start)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        pos = start + 1


def _clean_str_list(val: Any, limit: int = 5, max_chars: int = 200) -> list[str]:
    if not isinstance(val, list):
        return []
    out: list[str] = []
    for item in val[:limit]:
        s = redact_secrets(" ".join(str(item or "").strip().split()))
        if not s:
            continue
        if len(s) > max_chars:
            s = s[: max_chars - 3] + "..."
        out.append(s)
    return out


def run_plan_redteam(
    plan_payload: dict[str, Any],
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """执行免费 AI Studio Web 高思考红队质询，异常/超时/无额度时平滑降级为 pass。"""
    if not is_redteam_enabled():
        return {
            "ok": False,
            "degraded": True,
            "verdict": "pass",
            "reason": "redteam_disabled",
            "blockers": [],
            "warnings": [],
            "missed_siblings": [],
            "better_approach": "",
        }

    eff_timeout = get_redteam_timeout() if timeout_seconds is None else max(5.0, float(timeout_seconds))
    prompt = _build_redteam_prompt(plan_payload)

    try:
        import headless_resume

        res = headless_resume.run_aistudio_web_task(
            prompt_text=prompt,
            attachments=None,
            account_id="",
            model=os.environ.get("AI_STUDIO_MODEL", "").strip() or "Pro",
            thinking="high",
            timeout_seconds=eff_timeout,
            fail_fast_if_busy=True,
        )
    except Exception as exc:
        return {
            "ok": False,
            "degraded": True,
            "verdict": "pass",
            "reason": f"redteam_exception: {redact_secrets(str(exc))[:120]}",
            "blockers": [],
            "warnings": [],
            "missed_siblings": [],
            "better_approach": "",
        }

    if not isinstance(res, dict) or not res.get("ok"):
        reason = str((res or {}).get("reason") or (res or {}).get("error") or "unavailable")
        return {
            "ok": False,
            "degraded": True,
            "verdict": "pass",
            "reason": redact_secrets(reason)[:160],
            "blockers": [],
            "warnings": [],
            "missed_siblings": [],
            "better_approach": "",
        }

    raw_reply = str(res.get("text") or res.get("response") or res.get("output") or "")
    parsed = _extract_json_object(raw_reply)
    if parsed is None:
        return {
            "ok": False,
            "degraded": True,
            "verdict": "pass",
            "reason": "non_json_redteam_reply",
            "blockers": [],
            "warnings": [],
            "missed_siblings": [],
            "better_approach": "",
        }

    verdict = str(parsed.get("verdict") or "pass").strip().lower()
    if verdict not in {"pass", "warn", "block"}:
        verdict = "pass"
    blockers = _clean_str_list(parsed.get("blockers"), limit=5)
    warnings = _clean_str_list(parsed.get("warnings"), limit=5)
    missed_siblings = _clean_str_list(parsed.get("missed_siblings"), limit=5)
    better = redact_secrets(" ".join(str(parsed.get("better_approach") or "").strip().split()))[:240]
    if blockers and verdict != "block":
        verdict = "block"
    elif (warnings or missed_siblings) and verdict == "pass":
        verdict = "warn"

    return {
        "ok": True,
        "degraded": False,
        "verdict": verdict,
        "account_id": str(res.get("account_id") or ""),
        "reason": "",
        "blockers": blockers,
        "warnings": warnings,
        "missed_siblings": missed_siblings,
        "better_approach": better,
    }
