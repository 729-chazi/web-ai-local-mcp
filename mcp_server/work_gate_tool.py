"""v2.3.0 work_gate 统一监工工具实现（从 server.py 拆出，保持主入口轻薄）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from orchestrator.guard import (
    approve_plan,
    base_session_id,
    bypass_commit,
    get_status_report,
    mark_review,
    parse_project_scope,
    reset_session,
    submit_plan,
)

_MUTATING_ACTIONS = {"submit_plan", "approve_plan", "mark_review", "bypass_commit", "reset"}


def _format_redteam_section(redteam: dict[str, Any]) -> str:
    if not isinstance(redteam, dict):
        return ""
    if redteam.get("degraded"):
        reason = str(redteam.get("reason") or "unavailable")
        return f"\n[红队质询降级] 已平滑跳过（原因：{reason}），仅凭机械双检裁决。"
    lines: list[str] = [f"\n[独立高思考红队结论：{redteam.get('verdict', 'pass')}]"]
    if redteam.get("account_id"):
        lines[0] += f"（账号：{redteam['account_id']}）"
    for blk in redteam.get("blockers") or []:
        lines.append(f"  - [Blocker] {blk}")
    for warn in redteam.get("warnings") or []:
        lines.append(f"  - [提醒] {warn}")
    for sib in redteam.get("missed_siblings") or []:
        lines.append(f"  - [疑似漏掉同源位置] {sib}")
    if redteam.get("better_approach"):
        lines.append(f"  - [更治本思路参考] {redteam['better_approach']}")
    return "\n".join(lines)


def execute_work_gate(
    *,
    action: str,
    sid: str,
    cname: str,
    base_sid: str = "",
    goal: str = "",
    current_state: str = "",
    alternatives: str = "",
    sibling_scan: str = "",
    planned_files: list[str] | None = None,
    verify_plan: str = "",
    passed: bool = True,
    summary: str = "",
    reason: str = "",
    resolve_path_fn: Callable[[str], Path],
    record_activity_fn: Callable[..., Any],
    check_permission_fn: Callable[..., str] | None = None,
    state_out: dict[str, Any] | None = None,
) -> str:
    """分发 work_gate 工具的 6 种动作：status / submit_plan / approve_plan / mark_review / bypass_commit / reset。"""
    def _mark_mutated(flag: bool) -> None:
        if state_out is not None:
            state_out["mutated"] = bool(flag)

    act = str(action or "status").strip().lower()
    eff_base_sid = base_sid or base_session_id(sid)
    scope_path = parse_project_scope(sid)
    scope_tag = f"（项目：{Path(scope_path).name or scope_path}）" if scope_path else ""

    if act == "status":
        return get_status_report(sid)

    if act not in _MUTATING_ACTIONS:
        return (
            f"错误：不支持的 action='{action}'。"
            "仅支持：'status'、'submit_plan'、'approve_plan'、'mark_review'、'bypass_commit'、'reset'。"
        )

    if callable(check_permission_fn):
        perm_err = check_permission_fn(
            "work_gate",
            act,
            required="edit",
            sid=eff_base_sid,
            cname=cname,
        )
        if perm_err:
            return perm_err

    if act == "submit_plan":
        res = submit_plan(
            sid,
            goal=goal,
            current_state=current_state,
            alternatives=alternatives,
            sibling_scan=sibling_scan,
            planned_files=planned_files or [],
            verify_plan=verify_plan,
            resolve_path_fn=resolve_path_fn,
        )
        phase = res.get("phase", "PLAN")
        _mark_mutated(bool(res.get("ok")) or res.get("reason") == "needs_user_approval")
        record_activity_fn(
            "work_gate",
            f"submit_plan -> {phase}",
            res.get("message", "")[:120],
            category="read" if res.get("ok") else "error",
            session_id=eff_base_sid,
            client_name=cname,
        )
        rt_block = _format_redteam_section(res.get("redteam") or {})
        return f"{res.get('message', '')}{scope_tag}{rt_block}"

    if act == "approve_plan":
        res = approve_plan(sid, note=reason or summary)
        _mark_mutated(bool(res.get("ok")))
        record_activity_fn(
            "work_gate",
            "approve_plan -> EXECUTE" if res.get("ok") else f"approve_plan 拒绝 ({res.get('phase', 'PLAN')})",
            res.get("message", ""),
            category="mutation" if res.get("ok") else "error",
            session_id=eff_base_sid,
            client_name=cname,
        )
        return f"{res['message']}{scope_tag}"

    if act == "mark_review":
        res = mark_review(sid, passed=bool(passed), summary=summary)
        _mark_mutated(True)
        record_activity_fn(
            "work_gate",
            f"mark_review ({res['review_status']})",
            res.get("summary") or res.get("message", ""),
            category="read",
            session_id=eff_base_sid,
            client_name=cname,
        )
        return res["message"] + scope_tag + (f"（摘要：{res['summary']}）" if res.get("summary") else "")

    if act == "bypass_commit":
        res = bypass_commit(sid, reason=reason)
        if not res.get("ok"):
            _mark_mutated(False)
            return f"错误：{res.get('message', '应急放行失败')}"
        _mark_mutated(True)
        record_activity_fn(
            "work_gate",
            "bypass_commit",
            f"单次应急放行：{res['reason']}",
            category="mutation",
            session_id=eff_base_sid,
            client_name=cname,
        )
        return f"{res['message']}{scope_tag}"

    # act == "reset"
    res = reset_session(sid, preserve_dirty_gate=True)
    _mark_mutated(True)
    preserved = bool(res.get("preserved_dirty"))
    msg = (
        "已重置本会话监工阶段（回到 PLAN 态）；因存在未提交代码改动，提交门禁记录已保留（如需紧急放行请调用 bypass_commit）。"
        if preserved
        else "已重置本会话监工状态机（回到 PLAN 态）。"
    )
    record_activity_fn(
        "work_gate",
        "reset",
        msg,
        category="mutation",
        session_id=eff_base_sid,
        client_name=cname,
    )
    return f"{msg}{scope_tag}"
