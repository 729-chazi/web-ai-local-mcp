"""长对话上下文体积追踪与自动防失忆接力快照模块（v2.7.0）。

追踪每个 MCP 会话累计返回给网页 AI 的工具输出字节数与调用次数：
- 当累计体积逼近网页端自动压缩高危阈值（默认 180 KB，可通过 MCP_HANDOFF_WARN_BYTES 配置）时，
  自动把当前活跃项目的 Git 状态、最近改过的文件清单写入 `~/.gemini-local-mcp/session_handoff.json`，
  并生成一行极简提示附在工具返回末尾，同时在 `/activity/watcher/register` 桥接应答中透出
  `handoff_recommended` 布尔标记供油猴「换新窗」胶囊亮灯提醒。
"""

from __future__ import annotations

from collections import OrderedDict
import os
from pathlib import Path
import threading
import time
from typing import Any

from interactive_handoff import save_session_handoff
from orchestrator.guard import base_session_id, get_session_snapshot, parse_project_scope

_DEFAULT_WARN_BYTES = 180_000
_MIN_WARN_BYTES = 40_000
_WARN_COOLDOWN_S = 600.0
_MAX_TRACKED_SESSIONS = 64

_LOCK = threading.Lock()
_SESSIONS: OrderedDict[str, dict[str, Any]] = OrderedDict()


def get_handoff_warn_bytes() -> int:
    raw = str(os.environ.get("MCP_HANDOFF_WARN_BYTES") or "").strip()
    if raw:
        try:
            val = int(raw)
            if val <= 0:
                return 0
            return max(_MIN_WARN_BYTES, min(val, 2_000_000))
        except ValueError:
            pass
    return _DEFAULT_WARN_BYTES


def record_session_tool_output(
    session_id: str,
    *,
    output_bytes: int,
    gate_sid: str = "",
) -> str:
    """累加会话工具输出体积；首次或间隔冷却后越过阈值时自动落盘交接快照并返回提示行。"""
    threshold = get_handoff_warn_bytes()
    if threshold <= 0 or output_bytes <= 0:
        return ""

    base_sid = base_session_id(session_id or "default")
    now = time.monotonic()
    should_snapshot = False
    total_bytes = 0
    tool_calls = 0

    with _LOCK:
        st = _SESSIONS.get(base_sid)
        if st is None:
            while len(_SESSIONS) >= _MAX_TRACKED_SESSIONS:
                _SESSIONS.popitem(last=False)
            st = {
                "bytes": 0,
                "calls": 0,
                "last_gate_sid": "",
                "last_warn_mono": 0.0,
                "handoff_recommended": False,
                "updated_at": now,
            }
            _SESSIONS[base_sid] = st
        else:
            _SESSIONS.move_to_end(base_sid)

        st["bytes"] = int(st.get("bytes") or 0) + int(output_bytes)
        st["calls"] = int(st.get("calls") or 0) + 1
        st["updated_at"] = now
        if gate_sid:
            st["last_gate_sid"] = gate_sid
        total_bytes = st["bytes"]
        tool_calls = st["calls"]

        if total_bytes >= threshold:
            st["handoff_recommended"] = True
            last_warn = float(st.get("last_warn_mono") or 0.0)
            if last_warn == 0.0 or (now - last_warn) >= _WARN_COOLDOWN_S:
                st["last_warn_mono"] = now
                should_snapshot = True
        eff_gate_sid = str(st.get("last_gate_sid") or gate_sid or base_sid)

    if not should_snapshot:
        return ""

    # 自动保存轻量交接快照（不阻塞也不覆盖用户自定义详细目标，优先用实时项目与改动文件）
    saved_proj = auto_save_compact_handoff(
        gate_sid=eff_gate_sid,
        reason=f"本会话累计工具返回约 {total_bytes // 1024} KB（{tool_calls} 次调用），已自动保存接力快照防网页压缩失忆",
    )
    proj_hint = f"（项目：{saved_proj}）" if saved_proj else ""
    return (
        f"\n[上下文防压缩提醒] 本会话工具返回累计约 {total_bytes // 1024} KB，已自动保存接力快照{proj_hint}；"
        "如需更稳更快，可建议用户点右下角「换新窗」或新开对话调用 handoff(action='load') 无缝继续。"
    )


def auto_save_compact_handoff(
    *,
    gate_sid: str = "",
    project_path: str = "",
    title_hint: str = "",
    reason: str = "",
) -> str:
    """根据当前监工状态或最近活跃项目，自动保存一份轻量接力快照，返回项目名（失败返回空串）。"""
    proj_dir = str(project_path or "").strip()
    mod_files: list[str] = []
    phase = ""
    goal = ""

    if gate_sid:
        scope_root = parse_project_scope(gate_sid)
        if not proj_dir and scope_root and Path(scope_root).is_dir():
            proj_dir = scope_root
        try:
            snap = get_session_snapshot(gate_sid)
            if isinstance(snap, dict):
                phase = str(snap.get("phase") or "")
                raw_mods = snap.get("modified_files") or []
                mod_files = [str(f) for f in raw_mods if str(f).strip()][:25]
                plan = snap.get("plan")
                if isinstance(plan, dict) and plan.get("goal"):
                    goal = str(plan.get("goal"))[:400]
        except Exception:
            pass

    if not proj_dir:
        return ""
    p = Path(proj_dir)
    if not p.is_dir():
        return ""
    proj_name = p.name or "default"
    summary_parts = [p_txt for p_txt in (reason, f"原对话：{title_hint}" if title_hint else "", f"监工阶段：{phase}" if phase else "") if p_txt]
    try:
        save_session_handoff(
            project=proj_name,
            goal=goal or (f"继续处理 {title_hint}" if title_hint else f"继续 {proj_name} 当前开发任务"),
            summary="；".join(summary_parts) or "一键换新窗自动保存接力快照",
            modified_files=mod_files,
            next_step="调用 handoff(action='load') 读取最新快照与未提交改动，核对状态后继续推进。",
            project_path=str(p.resolve()),
            write_markdown=False,
        )
        return proj_name
    except Exception:
        return ""


def get_any_handoff_recommendation() -> dict[str, Any]:
    """供油猴桥接 /activity/watcher/register 读取的无敏感路径状态摘要。"""
    now = time.monotonic()
    with _LOCK:
        for st in reversed(list(_SESSIONS.values())):
            if (now - float(st.get("updated_at") or 0.0)) <= 1800.0 and st.get("handoff_recommended"):
                return {
                    "handoff_recommended": True,
                    "session_kb": int(st.get("bytes") or 0) // 1024,
                }
    return {"handoff_recommended": False, "session_kb": 0}


def get_latest_active_gate_sid() -> str:
    with _LOCK:
        for st in reversed(list(_SESSIONS.values())):
            gs = str(st.get("last_gate_sid") or "")
            if gs:
                return gs
    return ""


def reset_session_budget(session_id: str = "") -> None:
    """重置会话累计体积（换新窗或测试清理时调用）。"""
    with _LOCK:
        if not session_id:
            _SESSIONS.clear()
        else:
            _SESSIONS.pop(base_session_id(session_id), None)
