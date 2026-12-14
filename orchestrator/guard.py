"""v2.3.0 自动监工状态机与门禁引擎。

核心能力：
1. 先读后改（Read-Before-Edit）：追踪会话内已读文件与行区，未读过的已有文件或未读行区拦截修改。
2. 全自动 PLAN -> EXECUTE 状态机：单文件极小改动走快车道；常规任务自动双检 + 免费红队质询后自动切入 EXECUTE；仅硬伤/分歧/超高危文件数时停下等用户拍板。
3. 防死磕自动回退（Anti-Thrash）：同文件连续返工 >= 阈值或测试连挂 >= 阈值时自动退回 PLAN 态。
4. 防遗忘心跳条 & git commit 硬门禁：有未验证代码改动时末尾附一行极短状态条；单测或独立审查未通过时拦截 git commit（支持显式应急放行）。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from hooks_engine import reset_action_rule_reminders
from orchestrator.redteam import run_plan_redteam
from secrets_guard import redact_secrets

_MAX_SESSIONS = 100
_VALID_MODES = {"auto", "warn", "off"}

_NON_CODE_SUFFIXES = {
    ".md",
    ".markdown",
    ".txt",
    ".rst",
    ".adoc",
    ".gitignore",
    ".dockerignore",
    ".editorconfig",
    ".example",
    ".log",
    ".csv",
    ".tsv",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".pdf",
}

_GIT_GLOBAL_VALUE_FLAGS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--exec-path",
    "--config-env",
}

_GIT_COMMIT_VALUE_FLAGS = {
    "-m",
    "--message",
    "-F",
    "--file",
    "-C",
    "--reuse-message",
    "-c",
    "--reedit-message",
    "--fixup",
    "--squash",
    "-t",
    "--template",
    "--author",
    "--date",
    "--cleanup",
    "--untracked-files",
    "-u",
    "-S",
    "--gpg-sign",
    "--trailer",
    "--pathspec-from-file",
}

_WRAPPER_CMDS = {"env", "command", "exec", "nohup", "time", "sudo", "timeout", "nice"}
_SHELL_CONTROL_PREFIXES = {"if", "then", "else", "elif", "do", "while", "until", "{", "!"}
_NEGATING_OR_COND_PREFIXES = {"!", "if", "elif", "while", "until"}
_SHELL_CMDS = {"sh", "bash", "zsh", "dash", "ksh"}
_DIRECT_TEST_BINS = {"pytest", "jest", "vitest", "mocha", "ctest"}
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int, min_val: int = 1, max_val: int = 1000) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        return default
    return max(min_val, min(val, max_val))


def get_orchestrator_mode() -> str:
    raw = str(os.environ.get("MCP_ORCHESTRATOR_MODE", "auto") or "auto").strip().lower()
    return raw if raw in _VALID_MODES else "auto"


def _canon_path(raw: str | Path) -> str:
    p = Path(raw)
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    return os.path.normcase(str(resolved))


def _is_code_file(target: Path) -> bool:
    name_lower = target.name.lower()
    if name_lower in {"license", "readme", "changelog", ".gitignore", ".env.example"}:
        return False
    return target.suffix.lower() not in _NON_CODE_SUFFIXES


@dataclass
class SessionGuardState:
    phase: str = "PLAN"  # PLAN | EXECUTE | BLOCKED_NEED_USER
    read_files: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    searched_queries: list[str] = field(default_factory=list)
    active_plan: dict[str, Any] | None = None
    blocked_reason: str = ""
    modified_files: set[str] = field(default_factory=set)
    modified_code_files: set[str] = field(default_factory=set)
    consecutive_file_edits: dict[str, int] = field(default_factory=dict)
    consecutive_test_failures: int = 0
    thrash_triggered: bool = False
    tests_status: str = "not_run"  # not_run | passed | failed
    review_status: str = "not_run"  # not_run | passed | failed
    review_summary: str = ""
    commit_bypass_reason: str = ""
    state_epoch: int = 0
    updated_at: float = field(default_factory=time.time)


_GUARD_LOCK = threading.RLock()
_SESSIONS: OrderedDict[str, SessionGuardState] = OrderedDict()


_PROJECT_SCOPE_SEP = "::proj:"


def _normalize_sid(session_id: str) -> str:
    return (session_id or "default").strip() or "default"


def base_session_id(session_id: str) -> str:
    """剥离项目作用域后缀，还原底层 MCP 客户端会话 ID（用于权限、后台任务通知与动作规则）。"""
    raw = _normalize_sid(session_id)
    idx = raw.find(_PROJECT_SCOPE_SEP)
    return raw[:idx] if idx > 0 else raw


def parse_project_scope(session_id: str) -> str:
    """提取会话 ID 中的项目作用域路径；未绑定项目作用域时返回空字符串。"""
    raw = _normalize_sid(session_id)
    idx = raw.find(_PROJECT_SCOPE_SEP)
    return raw[idx + len(_PROJECT_SCOPE_SEP) :] if idx > 0 else ""


def make_project_session_id(base_sid: str, scope_root: str | Path) -> str:
    """将客户端基础会话 ID 与规范化项目根目录组合为隔离的门禁状态键。"""
    base = base_session_id(base_sid)
    scope = _canon_path(scope_root)
    return f"{base}{_PROJECT_SCOPE_SEP}{scope}"


def _get_state_locked(session_id: str) -> SessionGuardState:
    sid = _normalize_sid(session_id)
    st = _SESSIONS.get(sid)
    if st is None:
        st = SessionGuardState()
        _SESSIONS[sid] = st
        while len(_SESSIONS) > _MAX_SESSIONS:
            evict_key = None
            for cand_key, cand_st in _SESSIONS.items():
                if cand_key == sid:
                    continue
                if not cand_st.modified_code_files and cand_st.phase == "PLAN":
                    evict_key = cand_key
                    break
            if evict_key is not None:
                _SESSIONS.pop(evict_key, None)
            else:
                _SESSIONS.popitem(last=False)
    else:
        _SESSIONS.move_to_end(sid)
    st.updated_at = time.time()
    return st


def reset_session(session_id: str = "default", *, preserve_dirty_gate: bool = False) -> dict[str, Any]:
    """重置会话状态机。当 preserve_dirty_gate=True 且存在未提交代码改动时，保留提交门禁状态防绕过。"""
    sid = _normalize_sid(session_id)
    preserved_dirty = False
    with _GUARD_LOCK:
        st = _SESSIONS.get(sid)
        if st is None:
            reset_action_rule_reminders(base_session_id(sid))
            return {"ok": True, "preserved_dirty": False}
        if preserve_dirty_gate and st.modified_code_files:
            preserved_dirty = True
            st.phase = "PLAN"
            st.read_files.clear()
            st.searched_queries.clear()
            st.active_plan = None
            st.blocked_reason = ""
            st.consecutive_file_edits.clear()
            st.consecutive_test_failures = 0
            st.thrash_triggered = False
            st.state_epoch += 1
        else:
            _SESSIONS.pop(sid, None)
    reset_action_rule_reminders(base_session_id(sid))
    return {"ok": True, "preserved_dirty": preserved_dirty}


def reset_all_sessions() -> None:
    with _GUARD_LOCK:
        _SESSIONS.clear()
    reset_action_rule_reminders(None)


def snapshot_mutation_state(session_id: str) -> dict[str, Any]:
    """捕获当前会话的代码修改/测试/防死磕状态，用于自动回滚时精准还原。"""
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        return {
            "phase": st.phase,
            "modified_files": set(st.modified_files),
            "modified_code_files": set(st.modified_code_files),
            "consecutive_file_edits": dict(st.consecutive_file_edits),
            "thrash_triggered": st.thrash_triggered,
            "tests_status": st.tests_status,
            "review_status": st.review_status,
            "review_summary": st.review_summary,
        }


def restore_mutation_state(session_id: str, snap: dict[str, Any]) -> None:
    """在 batch_edit_and_verify 回滚成功后恢复修改前状态，避免已回滚文件残留于门禁。"""
    if not isinstance(snap, dict):
        return
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        st.phase = str(snap.get("phase") or st.phase)
        st.modified_files = set(snap.get("modified_files") or set())
        st.modified_code_files = set(snap.get("modified_code_files") or set())
        st.consecutive_file_edits = dict(snap.get("consecutive_file_edits") or {})
        st.thrash_triggered = bool(snap.get("thrash_triggered", False))
        st.tests_status = str(snap.get("tests_status") or "not_run")
        st.review_status = str(snap.get("review_status") or "not_run")
        st.review_summary = str(snap.get("review_summary") or "")
        st.state_epoch += 1


def record_file_read(
    session_id: str,
    path: str | Path,
    start_line: int = 1,
    end_line: int = 0,
) -> None:
    """记录会话内已读文件及行区（end_line=0 表示已读至文件末尾）；重新阅读会重置该文件的连续返工计数。"""
    canon = _canon_path(path)
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        ranges = st.read_files.setdefault(canon, [])
        entry = (max(1, int(start_line or 1)), max(0, int(end_line or 0)))
        if entry not in ranges:
            ranges.append(entry)
            if len(ranges) > 32:
                del ranges[:-32]
        st.consecutive_file_edits.pop(canon, None)


def record_search(session_id: str, query: str) -> None:
    """记录会话内执行的 search_files 同源排查；重新搜索会清空连续返工计数。"""
    q = str(query or "").strip()[:120]
    if not q:
        return
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        st.searched_queries.append(q)
        if len(st.searched_queries) > 50:
            del st.searched_queries[:-50]
        st.consecutive_file_edits.clear()


def _line_range_covered(
    read_ranges: list[tuple[int, int]],
    edit_start: int | None,
    edit_end: int | None,
    buffer_lines: int = 20,
) -> bool:
    if not read_ranges:
        return False
    if edit_start is None or edit_end is None or edit_start <= 0 or edit_end <= 0:
        return True
    for r_start, r_end in read_ranges:
        if r_end == 0:
            if edit_end >= max(1, r_start - buffer_lines):
                return True
        else:
            if edit_start <= r_end + buffer_lines and edit_end >= max(1, r_start - buffer_lines):
                return True
    return False


def check_before_write(
    session_id: str,
    targets: list[dict[str, Any]],
) -> tuple[bool, str]:
    """在 write_file / edit_file 落盘前执行门禁校验。

    targets 项结构：{"path": Path | str, "existed": bool, "changed_lines": int,
                     "edit_start_line"?: int, "edit_end_line"?: int}
    返回 (allowed, message)。
    """
    mode = get_orchestrator_mode()
    if mode == "off" or not targets:
        return True, ""

    read_before_edit = _env_flag("MCP_READ_BEFORE_EDIT", True)
    fast_max_lines = _env_int("MCP_FAST_TRACK_MAX_LINES", 15, min_val=1, max_val=200)

    with _GUARD_LOCK:
        st = _get_state_locked(session_id)

        # 1. 先读后改检查（仅针对已存在文件，同时校验已读行区覆盖）
        if read_before_edit:
            unread: list[str] = []
            unread_ranges: list[str] = []
            for item in targets:
                if not item.get("existed", True):
                    continue
                p = Path(item["path"])
                canon = _canon_path(p)
                if canon not in st.read_files:
                    unread.append(str(p))
                    continue
                e_start = item.get("edit_start_line")
                e_end = item.get("edit_end_line")
                if not _line_range_covered(st.read_files[canon], e_start, e_end):
                    unread_ranges.append(f"{p.name}:{e_start}-{e_end}")
            if unread:
                files_str = ", ".join(unread[:5])
                msg = (
                    f"[监工拦截 · 先读后改] 以下已有文件本会话尚未阅读：{files_str}。"
                    f"请先调用 read_file 阅读目标文件后再修改。"
                )
                if mode == "warn":
                    return True, "\n" + msg.replace("监工拦截", "监工提醒")
                return False, msg
            if unread_ranges:
                rng_str = ", ".join(unread_ranges[:5])
                msg = (
                    f"[监工拦截 · 先读后改] 以下修改行区尚未阅读：{rng_str}。"
                    f"请先用 read_file 阅读目标行区后再修改。"
                )
                if mode == "warn":
                    return True, "\n" + msg.replace("监工拦截", "监工提醒")
                return False, msg

        # 2. 若因红队 Blocker 或高危阈值暂停，等待用户拍板
        if st.phase == "BLOCKED_NEED_USER":
            msg = (
                f"[监工暂停 · 等待用户拍板] 当前方案存在待确认事项：{st.blocked_reason or '存在 Blocker 或高危改动'}。"
                f"请先向用户说明分歧并获确认，确认后调用 work_gate(action='approve_plan') 解锁执行。"
            )
            if mode == "warn":
                return True, "\n" + msg
            return False, msg

        # 3. EXECUTE 态直接放行
        if st.phase == "EXECUTE":
            return True, ""

        # 4. PLAN 态：判断是否命中单文件极小改动快车道
        unique_paths = {_canon_path(item["path"]) for item in targets}
        total_changed = sum(max(0, int(item.get("changed_lines") or 0)) for item in targets)
        is_fast_track = (
            not st.thrash_triggered
            and len(unique_paths) == 1
            and total_changed <= fast_max_lines
        )
        if is_fast_track:
            return True, ""

        reason_hint = (
            "本轮因连续返工或测试连挂已自动退回 PLAN 态，请重新排查根因并提交修正方案"
            if st.thrash_triggered
            else f"本次改动涉及 {len(unique_paths)} 个文件、约 {total_changed} 行变更，超出单文件 {fast_max_lines} 行快车道"
        )
        msg = (
            f"[监工拦截 · 请先提交方案] {reason_hint}。"
            f"请先完成 read_file 与 search_files 同源排查，再调用 "
            f"work_gate(action='submit_plan', goal=..., current_state=..., alternatives=..., sibling_scan=..., planned_files=[...], verify_plan=...) "
            f"通过自动双检后即可自动进入执行态。"
        )
        if mode == "warn":
            return True, "\n" + msg.replace("监工拦截", "监工提醒")
        return False, msg


def submit_plan(
    session_id: str,
    *,
    goal: str,
    current_state: str,
    alternatives: str,
    sibling_scan: str,
    planned_files: list[str],
    verify_plan: str,
    resolve_path_fn: Any = None,
) -> dict[str, Any]:
    """提交结构化方案，执行机械双检 + 免费红队质询，自动裁决进入 EXECUTE 或暂停交用户拍板。"""
    clean_goal = str(goal or "").strip()
    clean_state = str(current_state or "").strip()
    clean_alt = str(alternatives or "").strip()
    clean_sib = str(sibling_scan or "").strip()
    clean_verify = str(verify_plan or "").strip()
    clean_files = [str(f).strip() for f in (planned_files or []) if str(f).strip()]

    missing_fields: list[str] = []
    if not clean_goal:
        missing_fields.append("goal")
    if not clean_state:
        missing_fields.append("current_state")
    if not clean_alt:
        missing_fields.append("alternatives")
    if not clean_sib:
        missing_fields.append("sibling_scan")
    if not clean_files:
        missing_fields.append("planned_files")
    if not clean_verify:
        missing_fields.append("verify_plan")
    if missing_fields:
        return {
            "ok": False,
            "phase": "PLAN",
            "reason": "missing_plan_fields",
            "message": f"方案缺少必填字段：{', '.join(missing_fields)}。请补全后重新提交。",
        }

    resolved_files: list[Path] = []
    for raw_f in clean_files:
        p = resolve_path_fn(raw_f) if callable(resolve_path_fn) else Path(raw_f)
        resolved_files.append(Path(p))

    with _GUARD_LOCK:
        st = _get_state_locked(session_id)

        if _env_flag("MCP_READ_BEFORE_EDIT", True):
            unread_planned = [
                str(p) for p in resolved_files if p.is_file() and _canon_path(p) not in st.read_files
            ]
            if unread_planned:
                return {
                    "ok": False,
                    "phase": "PLAN",
                    "reason": "unread_planned_files",
                    "unread_files": unread_planned,
                    "message": (
                        "机械检查未通过：以下计划修改的已有文件尚未阅读："
                        + ", ".join(unread_planned[:6])
                        + "。请先调用 read_file 阅读后再提交方案。"
                    ),
                }

        has_na_exempt = clean_sib.upper().startswith("N/A:") and len(clean_sib) > 6
        if not st.searched_queries and not has_na_exempt:
            return {
                "ok": False,
                "phase": "PLAN",
                "reason": "missing_sibling_search",
                "message": (
                    "机械检查未通过：本轮尚未调用 search_files 进行同源/同类代码排查。"
                    "请先用 search_files 扫描相关调用点或同类实现（若确无同源关联，可在 sibling_scan 填写 'N/A: <原因>'）。"
                ),
            }

        st.state_epoch += 1
        expected_epoch = st.state_epoch

    plan_payload = {
        "goal": clean_goal,
        "current_state": clean_state,
        "alternatives": clean_alt,
        "sibling_scan": clean_sib,
        "planned_files": [str(p) for p in resolved_files],
        "verify_plan": clean_verify,
    }

    # 独立高思考红队质询（锁外执行，避免阻塞同进程其他工具调用）
    redteam_res = run_plan_redteam(plan_payload)
    max_auto_files = _env_int("MCP_ORCHESTRATOR_MAX_AUTO_FILES", 8, min_val=1, max_val=100)
    over_file_threshold = len(resolved_files) > max_auto_files

    block_reasons: list[str] = []
    if redteam_res.get("verdict") == "block" or redteam_res.get("blockers"):
        block_reasons.extend(redteam_res.get("blockers") or ["红队判定存在架构级阻断项"])
    if over_file_threshold:
        block_reasons.append(
            f"计划修改 {len(resolved_files)} 个文件，超过自动放行阈值 {max_auto_files} 个文件"
        )

    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        if st.state_epoch != expected_epoch:
            return {
                "ok": False,
                "phase": st.phase,
                "reason": "stale_plan_epoch",
                "message": "红队质询期间会话状态已变更，本次方案结果已作废，请重新提交方案。",
            }
        st.active_plan = {"plan": plan_payload, "redteam": redteam_res}
        if block_reasons:
            st.phase = "BLOCKED_NEED_USER"
            st.blocked_reason = "；".join(block_reasons)
            return {
                "ok": False,
                "phase": "BLOCKED_NEED_USER",
                "reason": "needs_user_approval",
                "blockers": block_reasons,
                "redteam": redteam_res,
                "message": (
                    "方案触发停手门禁，需用户拍板后才可进入执行："
                    + "；".join(block_reasons)
                    + "。请向用户说明情况，获批后调用 work_gate(action='approve_plan')。"
                ),
            }

        st.phase = "EXECUTE"
        st.blocked_reason = ""
        st.thrash_triggered = False
        st.consecutive_file_edits.clear()
        st.consecutive_test_failures = 0

    return {
        "ok": True,
        "phase": "EXECUTE",
        "redteam": redteam_res,
        "message": "自动双检通过，已自动解锁 EXECUTE 执行态。",
    }


def approve_plan(session_id: str, note: str = "") -> dict[str, Any]:
    """用户拍板确认后解锁 BLOCKED_NEED_USER 进入 EXECUTE（禁止绕过 submit_plan 直接自批）。"""
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        prev = st.phase
        if prev != "BLOCKED_NEED_USER":
            return {
                "ok": False,
                "previous_phase": prev,
                "phase": prev,
                "message": (
                    f"错误：当前阶段为 {prev}，仅当方案触发停手门禁（BLOCKED_NEED_USER）并获用户确认后，"
                    f"才可调用 approve_plan。请先调用 work_gate(action='submit_plan', ...) 提交方案。"
                ),
            }
        st.phase = "EXECUTE"
        st.blocked_reason = ""
        st.thrash_triggered = False
        st.consecutive_file_edits.clear()
        st.consecutive_test_failures = 0
        st.state_epoch += 1
    return {
        "ok": True,
        "previous_phase": prev,
        "phase": "EXECUTE",
        "note": redact_secrets(str(note or "").strip())[:200],
        "message": "已按用户确认解锁 EXECUTE 执行态。",
    }


def record_file_mutated(
    session_id: str,
    paths: list[Path | str],
    *,
    mark_as_read: bool = False,
) -> str:
    """记录落盘修改，重置旧测试/审查状态，并检测同文件连续返工（Anti-Thrash）。"""
    if not paths:
        return ""
    mode = get_orchestrator_mode()
    thrash_limit = _env_int("MCP_ANTI_THRASH_LIMIT", 2, min_val=1, max_val=20)
    triggered_files: list[str] = []

    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        any_code = False
        for raw_p in paths:
            p = Path(raw_p)
            canon = _canon_path(p)
            st.modified_files.add(canon)
            if mark_as_read and canon not in st.read_files:
                st.read_files[canon] = [(1, 0)]
            if _is_code_file(p):
                st.modified_code_files.add(canon)
                any_code = True
            count = st.consecutive_file_edits.get(canon, 0) + 1
            st.consecutive_file_edits[canon] = count
            if mode != "off" and (count - 1) >= thrash_limit:
                triggered_files.append(p.name)

        if any_code:
            st.tests_status = "not_run"
            st.review_status = "not_run"
            st.review_summary = ""

        if triggered_files and mode == "auto":
            st.phase = "PLAN"
            st.thrash_triggered = True
            st.blocked_reason = ""

        st.state_epoch += 1

    if not triggered_files:
        return ""
    names = ", ".join(dict.fromkeys(triggered_files))
    if mode == "auto":
        return (
            f"\n[防死磕触发 · 已自动退回 PLAN 态] 文件 {names} 已连续返工达到 {thrash_limit} 次（期间未重新排查）。"
            f"请停下打补丁，重新用 read_file / search_files 定位根因与同源问题后，通过 work_gate(action='submit_plan') 重新提交方案。"
        )
    return f"\n[防死磕提醒] 文件 {names} 已连续返工达到 {thrash_limit} 次，建议停下重新排查根因。"


def _lex_shell_tokens(
    raw: str,
    *,
    _heredoc_mode: bool = False,
) -> list[tuple[str, bool, list[str], bool, bool]]:
    """引号、续行、here-document 与嵌套状态栈感知的轻量 shell 词法切分器。

    返回列表元素为 (token, is_operator, substs, is_unquoted_redir, redir_needs_target)：
    1. 单遍词法内按 POSIX 2.2.1 实时跳过单引号与注释之外的未转义 '\\<换行>' 续行符，
       杜绝预扫描状态机与主词法器失步，同时完整识别跨行操作符、关键字与 '$('；
    2. 未加引号的 '(' / ')' 始终作为独立单字符操作符发出，绝不与相邻 ';&|' 或 '((' / '))' 粘连；
    3. 仅当紧邻前一个 '>' / '<' 为未加引号重定向字符时，才将 '&' / '|' 视为重定向（如 2>&1 / >&2 / <&0 / >|）；
       '&>' / '&>>' 亦标记为未加引号重定向词元，防止吞掉引号/转义后的后台符 '&'；
    4. 支持 POSIX here-document（<< / <<- 与带引号/不带引号分隔符）：在换行后消费文档体直至分隔符行，
       未加引号文档体内的 $(...) / `...` 仍会被提取为真实命令替换，而文档体内的单双引号不会污染后续命令；
    5. 直接在状态栈进入真实激活的 $(...) 或反引号时采集顶层命令替换载荷（单引号或转义 \\$ 绝不采集），
       并在 subst 内区分命令位（subst_cmd_pos）与词首注释位（subst_word_start），精确匹配
       case <subj> in pat) ... ;; esac，防止普通参数中的 case/esac 或未配对 ')' 破坏状态栈。
    """
    out: list[tuple[str, bool, list[str], bool, bool]] = []
    buf: list[str] = []
    word_substs: list[str] = []
    subst_buf: list[str] = []
    has_word = False
    is_redir_word = False
    redir_needs_target = False
    word_is_unquoted_digits = True
    last_was_unquoted_redir = False
    subst_word_start = True
    subst_cmd_pos = True
    expect_heredoc_delim = False
    expect_heredoc_strip_tabs = False
    heredoc_delim_quoted = False
    expect_heredoc_orig_idx = -1
    pending_heredocs: list[tuple[str, bool, bool, int]] = []
    subst_expect_hd_delim = False
    subst_hd_strip_tabs = False
    subst_hd_delim_started = False
    subst_hd_quote = ""
    subst_hd_was_quoted = False
    subst_hd_delim_buf: list[str] = []
    subst_pending_heredocs: list[tuple[str, bool]] = []
    subst_func_name_stage = 0
    # 帧类型: 'single' | 'double' | 'subst' | 'subst_paren' | 'subst_paren_empty' | 'backtick'
    #       | 'subst_case_subj_wait' | 'subst_case_subj_word' | 'subst_case_in' | 'subst_case_pat' | 'subst_case_body'
    stack: list[str] = []
    n = len(raw)
    i = 0

    _SUBST_CODE_FRAMES = {
        "subst",
        "subst_paren",
        "subst_paren_empty",
        "subst_case_subj_wait",
        "subst_case_subj_word",
        "subst_case_in",
        "subst_case_pat",
        "subst_case_body",
    }
    _SUBST_FRAMES = _SUBST_CODE_FRAMES | {"backtick"}
    _SUBST_CMD_INTRO_KWS = ("if", "then", "else", "elif", "do", "while", "until", "{", "!")

    def _skip_line_cont(pos: int) -> int:
        while pos + 1 < n and raw[pos] == "\\" and raw[pos + 1] == "\n":
            pos += 2
        return pos

    def _peek_char(pos: int) -> tuple[str, int]:
        p = _skip_line_cont(pos)
        if p >= n:
            return "", n
        return raw[p], p

    def _match_kw_cont(pos: int, kw: str) -> int:
        p = pos
        for expected in kw:
            c, p = _peek_char(p)
            if c != expected:
                return -1
            p += 1
        nxt_c, _ = _peek_char(p)
        if not nxt_c or nxt_c in {" ", "\t", "\r", "\n", ";", "&", "|", "(", ")", "<", ">"}:
            return p
        return -1

    def _flush() -> None:
        nonlocal has_word, is_redir_word, redir_needs_target, word_is_unquoted_digits, last_was_unquoted_redir
        nonlocal expect_heredoc_delim, expect_heredoc_strip_tabs, heredoc_delim_quoted, expect_heredoc_orig_idx
        if has_word:
            tok_text = "".join(buf)
            if expect_heredoc_delim:
                pending_heredocs.append((tok_text, expect_heredoc_strip_tabs, heredoc_delim_quoted, expect_heredoc_orig_idx))
                expect_heredoc_delim = False
                expect_heredoc_strip_tabs = False
                heredoc_delim_quoted = False
                expect_heredoc_orig_idx = -1
            out.append((tok_text, False, list(word_substs), is_redir_word, is_redir_word and redir_needs_target))
            buf.clear()
            word_substs.clear()
            has_word = False
            is_redir_word = False
            redir_needs_target = False
            word_is_unquoted_digits = True
        last_was_unquoted_redir = False

    def _finish_subst_if_exited(was_in_subst: bool) -> None:
        nonlocal subst_expect_hd_delim, subst_hd_strip_tabs, subst_hd_delim_started, subst_hd_quote, subst_hd_was_quoted, subst_func_name_stage
        if was_in_subst and not any(f in _SUBST_FRAMES for f in stack):
            payload = "".join(subst_buf).strip()
            subst_buf.clear()
            subst_expect_hd_delim = False
            subst_hd_strip_tabs = False
            subst_hd_delim_started = False
            subst_hd_quote = ""
            subst_hd_was_quoted = False
            subst_hd_delim_buf.clear()
            subst_pending_heredocs.clear()
            subst_func_name_stage = 0
            if payload and payload not in word_substs:
                word_substs.append(payload)

    while i < n:
        ch = raw[i]
        top = stack[-1] if stack else ""
        in_subst = any(f in _SUBST_FRAMES for f in stack)

        if top == "single":
            if ch == "'":
                stack.pop()
                if in_subst:
                    buf.append(ch)
                    subst_buf.append(ch)
            else:
                buf.append(ch)
                if in_subst:
                    subst_buf.append(ch)
            last_was_unquoted_redir = False
            i += 1
            continue

        # 单引号之外的未转义 \<换行> 按 POSIX 2.2.1 实时移除（注释内及 $(...) 单引号 here-doc 分隔符内不经过此处）
        if (
            ch == "\\"
            and i + 1 < n
            and raw[i + 1] == "\n"
            and not (top in _SUBST_CODE_FRAMES and subst_expect_hd_delim and subst_hd_quote == "'")
        ):
            i += 2
            continue

        if top == "double":
            last_was_unquoted_redir = False
            if ch == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                if in_subst:
                    buf.append(ch)
                    buf.append(nxt)
                    subst_buf.append(ch)
                    subst_buf.append(nxt)
                elif nxt in {'"', "\\", "$", "`"}:
                    buf.append(nxt)
                else:
                    buf.append(ch)
                    buf.append(nxt)
                i += 2
                continue
            if ch == "$":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "(":
                    stack.append("subst")
                    buf.append("$(")
                    if in_subst:
                        subst_buf.append("$(")
                    else:
                        subst_buf.clear()
                    subst_word_start = True
                    subst_cmd_pos = True
                    has_word = True
                    i = nxt_pos + 1
                    continue
            if ch == "`":
                stack.append("backtick")
                buf.append(ch)
                if in_subst:
                    subst_buf.append(ch)
                else:
                    subst_buf.clear()
                has_word = True
                i += 1
                continue
            if ch == '"':
                stack.pop()
                if in_subst:
                    buf.append(ch)
                    subst_buf.append(ch)
            else:
                buf.append(ch)
                if in_subst:
                    subst_buf.append(ch)
            i += 1
            continue

        if top == "backtick":
            last_was_unquoted_redir = False
            buf.append(ch)
            has_word = True
            if ch == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                buf.append(nxt)
                outer_in_subst = any(f in _SUBST_FRAMES for f in stack[:-1])
                if outer_in_subst:
                    subst_buf.append(ch)
                    subst_buf.append(nxt)
                else:
                    in_double_parent = len(stack) >= 2 and stack[-2] == "double"
                    unescape_chars = {"`", "\\", "$", '"'} if in_double_parent else {"`", "\\", "$"}
                    if nxt in unescape_chars:
                        subst_buf.append(nxt)
                    else:
                        subst_buf.append(ch)
                        subst_buf.append(nxt)
                i += 2
                continue
            if ch == "`":
                stack.pop()
                if any(f in _SUBST_FRAMES for f in stack):
                    subst_buf.append(ch)
                else:
                    _finish_subst_if_exited(True)
            else:
                subst_buf.append(ch)
            i += 1
            continue

        if top in _SUBST_CODE_FRAMES:
            last_was_unquoted_redir = False
            # 处理 $(...) 内部已登记的 << / <<- here-document 分隔符采集，支持带引号/含元字符分隔符，防止文档体内 ')' 或引号提前闭合 $(...)
            if subst_expect_hd_delim:
                if subst_hd_quote:
                    has_word = True
                    if subst_hd_quote == '"' and ch == "\\" and i + 1 < n:
                        nxt = raw[i + 1]
                        buf.append(ch)
                        buf.append(nxt)
                        subst_buf.append(ch)
                        subst_buf.append(nxt)
                        if nxt in {'"', "\\", "$", "`"}:
                            subst_hd_delim_buf.append(nxt)
                        else:
                            subst_hd_delim_buf.append(ch)
                            subst_hd_delim_buf.append(nxt)
                        i += 2
                        continue
                    if ch == subst_hd_quote:
                        buf.append(ch)
                        subst_buf.append(ch)
                        subst_hd_quote = ""
                        i += 1
                        continue
                    buf.append(ch)
                    subst_buf.append(ch)
                    subst_hd_delim_buf.append(ch)
                    i += 1
                    continue
                if not subst_hd_delim_started and ch in {" ", "\t", "\r"}:
                    buf.append(ch)
                    subst_buf.append(ch)
                    has_word = True
                    i += 1
                    continue
                if ch in {" ", "\t", "\r", "\n", ";", "&", "|", "(", ")", "<", ">"}:
                    if subst_hd_delim_started:
                        delim_str = "".join(subst_hd_delim_buf)
                        if delim_str or subst_hd_was_quoted:
                            subst_pending_heredocs.append((delim_str, subst_hd_strip_tabs))
                    subst_expect_hd_delim = False
                    subst_hd_strip_tabs = False
                    subst_hd_delim_started = False
                    subst_hd_quote = ""
                    subst_hd_was_quoted = False
                    subst_hd_delim_buf.clear()
                    # 当前分隔字符交由下方常规逻辑继续处理
                else:
                    subst_hd_delim_started = True
                    has_word = True
                    if ch == "\\" and i + 1 < n:
                        nxt = raw[i + 1]
                        buf.append(ch)
                        buf.append(nxt)
                        subst_buf.append(ch)
                        subst_buf.append(nxt)
                        subst_hd_delim_buf.append(nxt)
                        i += 2
                        continue
                    if ch in {"'", '"'}:
                        buf.append(ch)
                        subst_buf.append(ch)
                        subst_hd_quote = ch
                        subst_hd_was_quoted = True
                        i += 1
                        continue
                    buf.append(ch)
                    subst_buf.append(ch)
                    subst_hd_delim_buf.append(ch)
                    i += 1
                    continue
            if ch == "#" and subst_word_start:
                while i < n and raw[i] != "\n":
                    buf.append(raw[i])
                    subst_buf.append(raw[i])
                    i += 1
                has_word = True
                continue
            if top == "subst_paren_empty" and ch not in {" ", "\t", "\r", "\n", ")"}:
                stack[-1] = "subst_paren"
                top = "subst_paren"
            if subst_func_name_stage == 1:
                if ch in {" ", "\t", "\r"}:
                    pass
                elif ch in {"{", "(", ";", "&", "|", "\n", ")"}:
                    subst_func_name_stage = 0
                else:
                    subst_func_name_stage = 2
            elif subst_func_name_stage == 2:
                if ch in {" ", "\t", "\r"}:
                    subst_func_name_stage = 0
                    subst_cmd_pos = True
                elif ch in {"{", "(", ";", "&", "|", "\n", ")"}:
                    subst_func_name_stage = 0
                    if ch in {"{", "("}:
                        subst_cmd_pos = True
            if top == "subst_case_subj_word" and ch in {" ", "\t", "\r", "\n"}:
                stack[-1] = "subst_case_in"
                buf.append(ch)
                subst_buf.append(ch)
                has_word = True
                subst_word_start = True
                i += 1
                continue
            if top == "subst_case_in" and subst_word_start:
                end_in = _match_kw_cont(i, "in")
                if end_in >= 0:
                    buf.append("in")
                    subst_buf.append("in")
                    has_word = True
                    stack[-1] = "subst_case_pat"
                    subst_word_start = True
                    subst_cmd_pos = True
                    i = end_in
                    continue
            if top == "subst_case_subj_wait" and ch not in {" ", "\t", "\r", "\n"}:
                stack[-1] = "subst_case_subj_word"
                top = "subst_case_subj_word"
            # 识别 $(...) 内命令位上的 case <subj> in pat) ... ;; esac 与 function <name>
            if subst_word_start and subst_func_name_stage == 0:
                if subst_cmd_pos and top in {"subst", "subst_paren", "subst_paren_empty", "subst_case_body"}:
                    end_fn = _match_kw_cont(i, "function")
                    if end_fn >= 0:
                        buf.append("function")
                        subst_buf.append("function")
                        has_word = True
                        subst_word_start = False
                        subst_cmd_pos = True
                        subst_func_name_stage = 1
                        i = end_fn
                        continue
                    end_case = _match_kw_cont(i, "case")
                    if end_case >= 0:
                        buf.append("case")
                        subst_buf.append("case")
                        has_word = True
                        stack.append("subst_case_subj_wait")
                        subst_word_start = False
                        subst_cmd_pos = False
                        i = end_case
                        continue
                if (top == "subst_case_pat") or (top == "subst_case_body" and subst_cmd_pos):
                    end_esac = _match_kw_cont(i, "esac")
                    if end_esac >= 0:
                        buf.append("esac")
                        subst_buf.append("esac")
                        has_word = True
                        stack.pop()
                        subst_word_start = False
                        subst_cmd_pos = False
                        i = end_esac
                        continue
                if subst_cmd_pos and top in {"subst", "subst_paren", "subst_paren_empty", "subst_case_body"}:
                    matched_intro = False
                    for kw in _SUBST_CMD_INTRO_KWS:
                        end_kw = _match_kw_cont(i, kw)
                        if end_kw >= 0:
                            buf.append(kw)
                            subst_buf.append(kw)
                            has_word = True
                            subst_word_start = False
                            subst_cmd_pos = True
                            i = end_kw
                            matched_intro = True
                            break
                    if matched_intro:
                        continue
            if top == "subst_case_body" and ch == ";":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch in {";", "&"}:
                    sep = ";" + nxt_ch
                    adv_pos = nxt_pos + 1
                    if sep == ";;":
                        third_ch, third_pos = _peek_char(adv_pos)
                        if third_ch == "&":
                            sep = ";;&"
                            adv_pos = third_pos + 1
                    buf.append(sep)
                    subst_buf.append(sep)
                    has_word = True
                    stack[-1] = "subst_case_pat"
                    subst_word_start = True
                    subst_cmd_pos = True
                    i = adv_pos
                    continue
            buf.append(ch)
            has_word = True
            if ch == "\\" and i + 1 < n:
                buf.append(raw[i + 1])
                subst_buf.append(ch)
                subst_buf.append(raw[i + 1])
                subst_word_start = False
                subst_cmd_pos = False
                i += 2
                continue
            if ch == "'":
                stack.append("single")
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == '"':
                stack.append("double")
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == "`":
                stack.append("backtick")
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == "$":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "(":
                    buf.append("(")
                    subst_buf.append("$(")
                    stack.append("subst")
                    subst_word_start = True
                    subst_cmd_pos = True
                    i = nxt_pos + 1
                    continue
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch == "(":
                if top != "subst_case_pat":
                    stack.append("subst_paren_empty")
                subst_buf.append(ch)
                subst_word_start = True
                subst_cmd_pos = True
                subst_func_name_stage = 0
            elif ch == ")":
                if top == "subst_case_pat":
                    stack[-1] = "subst_case_body"
                    subst_buf.append(ch)
                    subst_word_start = True
                    subst_cmd_pos = True
                else:
                    popped = stack.pop()
                    if any(f in _SUBST_FRAMES for f in stack):
                        subst_buf.append(ch)
                    else:
                        _finish_subst_if_exited(True)
                    subst_word_start = popped in {"subst_paren", "subst_paren_empty"}
                    subst_cmd_pos = popped == "subst_paren_empty"
                subst_func_name_stage = 0
            elif ch == "<":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "<":
                    third_ch, third_pos = _peek_char(nxt_pos + 1)
                    if third_ch != "<":
                        buf.append("<")
                        subst_buf.append("<<")
                        s_strip = False
                        i = nxt_pos + 1
                        if third_ch == "-":
                            buf.append("-")
                            subst_buf.append("-")
                            s_strip = True
                            i = third_pos + 1
                        subst_expect_hd_delim = True
                        subst_hd_strip_tabs = s_strip
                        subst_hd_delim_started = False
                        subst_hd_quote = ""
                        subst_hd_was_quoted = False
                        subst_hd_delim_buf.clear()
                        subst_word_start = False
                        subst_cmd_pos = False
                        continue
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            elif ch in {";", "&", "|", "\n"}:
                subst_buf.append(ch)
                subst_word_start = True
                subst_cmd_pos = True
                if ch == "\n" and subst_pending_heredocs:
                    i += 1
                    cur_s_hds = list(subst_pending_heredocs)
                    subst_pending_heredocs.clear()
                    for sh_delim, sh_strip_tabs in cur_s_hds:
                        while i < n:
                            line_end = raw.find("\n", i)
                            if line_end < 0:
                                line = raw[i:]
                                raw_chunk = line
                                i = n
                            else:
                                line = raw[i:line_end]
                                raw_chunk = line + "\n"
                                i = line_end + 1
                            buf.append(raw_chunk)
                            subst_buf.append(raw_chunk)
                            line_check = line.rstrip("\r")
                            if sh_strip_tabs:
                                line_check = line_check.lstrip("\t")
                            if line_check == sh_delim:
                                break
                    continue
            elif ch in {" ", "\t", "\r"}:
                subst_buf.append(ch)
                subst_word_start = True
            else:
                subst_buf.append(ch)
                subst_word_start = False
                subst_cmd_pos = False
            i += 1
            continue

        # 未加引号 here-document 文档体模式：仅识别未转义的 $(...) 与 `...`，其余引号/注释/分隔符均按普通文本忽略
        if _heredoc_mode:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$":
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "(":
                    stack.append("subst")
                    subst_buf.clear()
                    subst_word_start = True
                    subst_cmd_pos = True
                    has_word = True
                    is_redir_word = True
                    i = nxt_pos + 1
                    continue
            if ch == "`":
                stack.append("backtick")
                subst_buf.clear()
                has_word = True
                is_redir_word = True
                i += 1
                continue
            i += 1
            continue

        # 顶层未加引号状态
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if expect_heredoc_delim:
                heredoc_delim_quoted = True
            buf.append(nxt)
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 2
            continue
        if ch == "'":
            if expect_heredoc_delim:
                heredoc_delim_quoted = True
            stack.append("single")
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 1
            continue
        if ch == '"':
            if expect_heredoc_delim:
                heredoc_delim_quoted = True
            stack.append("double")
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 1
            continue
        if ch == "`":
            stack.append("backtick")
            buf.append(ch)
            subst_buf.clear()
            has_word = True
            redir_needs_target = False
            word_is_unquoted_digits = False
            last_was_unquoted_redir = False
            i += 1
            continue
        if ch == "$":
            nxt_ch, nxt_pos = _peek_char(i + 1)
            if nxt_ch == "(":
                stack.append("subst")
                buf.append("$(")
                subst_buf.clear()
                subst_word_start = True
                subst_cmd_pos = True
                has_word = True
                redir_needs_target = False
                word_is_unquoted_digits = False
                last_was_unquoted_redir = False
                i = nxt_pos + 1
                continue
        if ch == "#" and not has_word:
            while i < n and raw[i] != "\n":
                i += 1
            last_was_unquoted_redir = False
            continue
        if ch in {" ", "\t", "\r"}:
            _flush()
            i += 1
            continue
        if ch in {"\n", "(", ")", ";"}:
            _flush()
            out.append((ch, True, [], False, False))
            i += 1
            if ch == "\n" and pending_heredocs:
                # 按 FIFO 顺序消费当前行登记的 POSIX here-document 文档体，并把提取到的命令替换直接挂回对应的 '<<'/'<<-' 词元
                cur_heredocs = list(pending_heredocs)
                pending_heredocs.clear()
                for hd_delim, hd_strip_tabs, hd_quoted, hd_orig_idx in cur_heredocs:
                    hd_lines: list[str] = []
                    while i < n:
                        line_end = raw.find("\n", i)
                        if line_end < 0:
                            line = raw[i:]
                            i = n
                        else:
                            line = raw[i:line_end]
                            i = line_end + 1
                        line_check = line.rstrip("\r")
                        if hd_strip_tabs:
                            line_check = line_check.lstrip("\t")
                        if line_check == hd_delim:
                            break
                        hd_lines.append(line + "\n")
                    if not hd_quoted and hd_lines:
                        hd_body = "".join(hd_lines)
                        hd_lexed = _lex_shell_tokens(hd_body, _heredoc_mode=True)
                        hd_substs: list[str] = []
                        for _t, _op, _ss, _ir, _nt in hd_lexed:
                            for s in _ss:
                                if s and s not in hd_substs:
                                    hd_substs.append(s)
                        if hd_substs:
                            if 0 <= hd_orig_idx < len(out):
                                orig_tok, orig_op, orig_ss, orig_ir, orig_nt = out[hd_orig_idx]
                                merged_ss = list(orig_ss)
                                for s in hd_substs:
                                    if s not in merged_ss:
                                        merged_ss.append(s)
                                out[hd_orig_idx] = (orig_tok, orig_op, merged_ss, orig_ir, orig_nt)
                            else:
                                out.append(("", False, hd_substs, True, False))
            continue
        if ch == "&":
            # 仅当紧邻前一个字符是未加引号的 '>' / '<'（如 2>&1 / >&2 / <&0）时才作为重定向并入
            if last_was_unquoted_redir:
                buf.append(ch)
                has_word = True
                redir_needs_target = True
                word_is_unquoted_digits = False
                last_was_unquoted_redir = False
                i += 1
                continue
            nxt_ch, nxt_pos = _peek_char(i + 1)
            # 重定向 &> / &>> 不是后台操作符
            if nxt_ch == ">":
                _flush()
                buf.append("&>")
                is_redir_word = True
                redir_needs_target = True
                word_is_unquoted_digits = False
                has_word = True
                i = nxt_pos + 1
                third_ch, third_pos = _peek_char(i)
                if third_ch == ">":
                    buf.append(">")
                    i = third_pos + 1
                continue
            _flush()
            if nxt_ch == "&":
                out.append(("&&", True, [], False, False))
                i = nxt_pos + 1
            else:
                out.append(("&", True, [], False, False))
                i += 1
            continue
        if ch == "|":
            # POSIX 覆写重定向 >| 不是管道操作符
            if last_was_unquoted_redir and buf and buf[-1] == ">":
                buf.append(ch)
                has_word = True
                redir_needs_target = True
                word_is_unquoted_digits = False
                last_was_unquoted_redir = False
                i += 1
                continue
            _flush()
            nxt_ch, nxt_pos = _peek_char(i + 1)
            if nxt_ch == "|":
                out.append(("||", True, [], False, False))
                i = nxt_pos + 1
            else:
                out.append(("|", True, [], False, False))
                i += 1
            continue
        if ch in {">", "<"}:
            # 检测 POSIX here-document '<<' / '<<-'（排除 here-string '<<<'）
            if ch == "<" and not last_was_unquoted_redir:
                nxt_ch, nxt_pos = _peek_char(i + 1)
                if nxt_ch == "<":
                    third_ch, third_pos = _peek_char(nxt_pos + 1)
                    if third_ch != "<":
                        if not has_word or (bool(buf) and word_is_unquoted_digits):
                            is_redir_word = True
                        elif not is_redir_word:
                            _flush()
                            is_redir_word = True
                        buf.append("<<")
                        strip_tabs = False
                        i = nxt_pos + 1
                        if third_ch == "-":
                            buf.append("-")
                            strip_tabs = True
                            i = third_pos + 1
                        has_word = True
                        redir_needs_target = True
                        word_is_unquoted_digits = False
                        last_was_unquoted_redir = False
                        _flush()
                        expect_heredoc_delim = True
                        expect_heredoc_strip_tabs = strip_tabs
                        heredoc_delim_quoted = False
                        expect_heredoc_orig_idx = len(out) - 1
                        continue
            if not has_word or (bool(buf) and word_is_unquoted_digits):
                is_redir_word = True
            elif not is_redir_word:
                # 紧贴在普通词元后的未加引号重定向（如 foo>/dev/null 或 "0">/dev/null）：先刷出前词元，再开启重定向词元
                _flush()
                is_redir_word = True
            buf.append(ch)
            has_word = True
            redir_needs_target = True
            word_is_unquoted_digits = False
            last_was_unquoted_redir = True
            i += 1
            continue

        buf.append(ch)
        has_word = True
        redir_needs_target = False
        if not ch.isdigit():
            word_is_unquoted_digits = False
        last_was_unquoted_redir = False
        i += 1

    if subst_buf:
        payload = "".join(subst_buf).strip()
        if payload and payload not in word_substs:
            word_substs.append(payload)
        subst_buf.clear()
    _flush()
    return out


def _split_command_segments_with_ops(command: str) -> list[tuple[str, list[str]]]:
    """引号感知地按 shell 控制分隔符（&&, ||, ;, |, &, 换行）切分命令，保留紧邻分隔符并跳过重定向。"""
    raw = str(command or "").strip()
    if not raw:
        return []
    lexed = _lex_shell_tokens(raw)

    segments: list[tuple[str, list[str]]] = []
    cur: list[str] = []
    prev_op = ""
    saw_redir = False
    skip_next_redir_target = False
    for tok, is_op, _substs, is_redir, needs_target in lexed:
        if is_op and tok in {"(", ")"}:
            skip_next_redir_target = False
            if cur:
                segments.append((prev_op, cur))
                cur = []
            elif saw_redir and prev_op:
                segments.append((prev_op, []))
            saw_redir = False
            prev_op = ""
            continue
        if is_op:
            skip_next_redir_target = False
            if cur:
                segments.append((prev_op, cur))
                cur = []
                saw_redir = False
                prev_op = tok
            elif saw_redir and prev_op:
                segments.append((prev_op, []))
                saw_redir = False
                prev_op = tok
            elif tok == "\n" and prev_op in {"&&", "||", "|", "&", ";"}:
                pass
            else:
                saw_redir = False
                prev_op = tok
        else:
            if is_redir:
                saw_redir = True
                skip_next_redir_target = needs_target
                continue
            if skip_next_redir_target:
                skip_next_redir_target = False
                continue
            cur.append(tok)
    if cur:
        segments.append((prev_op, cur))
    elif saw_redir and prev_op:
        segments.append((prev_op, []))
    return segments


def _unwrap_command_tokens(tokens: list[str]) -> list[str]:
    """剥离前导环境变量赋值与常见包装命令（env/command/exec/nohup/time/sudo/timeout/nice）。"""
    toks = list(tokens)
    for _ in range(10):
        idx = 0
        while idx < len(toks) and "=" in toks[idx] and not toks[idx].startswith("-"):
            idx += 1
        toks = toks[idx:]
        if not toks:
            return []
        head = Path(toks[0]).name.lower()
        if head not in _WRAPPER_CMDS:
            return toks
        rest = toks[1:]
        if head == "env":
            i = 0
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-C", "-S"}:
                    i += 2
                    continue
                if t.startswith("-") or ("=" in t and not t.startswith("-")):
                    i += 1
                    continue
                break
            toks = rest[i:]
        elif head == "sudo":
            i = 0
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-g", "-C", "-p", "-h", "-r", "-t"}:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            toks = rest[i:]
        elif head == "timeout":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] in {"-s", "-k"}:
                    i += 2
                else:
                    i += 1
            if i < len(rest):
                i += 1  # skip duration arg
            toks = rest[i:]
        elif head == "nice":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-n":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        elif head == "exec":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-a":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        else:
            # command / nohup / time
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "--":
                    i += 1
                    break
                i += 1
            toks = rest[i:]
    return toks


def _extract_shell_c_payload(tokens: list[str]) -> str | None:
    """检测 sh -c '...' / bash -lc '...' / bash -c -- '...' / bash -co pipefail '...' 形式，提取内层命令字符串。"""
    if len(tokens) < 3:
        return None
    head = Path(tokens[0]).name.lower()
    if head not in _SHELL_CMDS:
        return None
    i = 1
    saw_c = False
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"--", "-"}:
            if saw_c:
                return tokens[i + 1] if i + 1 < len(tokens) else None
            return None
        if tok in {"--rcfile", "--init-file"}:
            i += 2
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if len(tok) > 1 and tok[0] in {"-", "+"}:
            flags = tok[1:]
            if head in {"zsh", "ksh"}:
                opt_args = 0
                for idx, ch in enumerate(flags):
                    if ch == "o":
                        if idx == len(flags) - 1:
                            opt_args = 1
                        break
                    if tok[0] == "-" and ch == "c":
                        saw_c = True
                i += 1 + opt_args
                continue
            if tok[0] == "-" and "c" in flags:
                saw_c = True
            opt_args = sum(1 for ch in flags if ch in {"o", "O"})
            i += 1 + opt_args
            continue
        return tok if saw_c else None
    return None


def _strip_shell_prefixes(tokens: list[str]) -> tuple[list[str], bool]:
    """剥离命令段前导 shell 控制关键字/函数声明/分组/取反前缀，返回 (剩余词元, 是否含取反或条件前缀)。"""
    idx = 0
    saw_neg_or_cond = False
    while idx < len(tokens):
        tk = tokens[idx]
        if tk == "function":
            saw_neg_or_cond = True
            idx += 1
            if idx < len(tokens) and tokens[idx] not in _SHELL_CONTROL_PREFIXES:
                idx += 1
            continue
        if tk in _SHELL_CONTROL_PREFIXES:
            if tk in _NEGATING_OR_COND_PREFIXES:
                saw_neg_or_cond = True
            idx += 1
            continue
        break
    return tokens[idx:], saw_neg_or_cond


def _tokens_contain_git_commit(tokens: list[str]) -> bool:
    stripped, _ = _strip_shell_prefixes(tokens)
    unwrapped = _unwrap_command_tokens(stripped)
    if not unwrapped:
        return False
    cmd_name = Path(unwrapped[0]).name.lower()
    if cmd_name != "git":
        return False
    rest = unwrapped[1:]
    sub_idx = 0
    while sub_idx < len(rest):
        tok = rest[sub_idx]
        if tok in _GIT_GLOBAL_VALUE_FLAGS:
            sub_idx += 2
            continue
        if tok.startswith("-"):
            sub_idx += 1
            continue
        if tok != "commit":
            return False
        commit_args = rest[sub_idx + 1 :]
        arg_idx = 0
        while arg_idx < len(commit_args):
            a = commit_args[arg_idx]
            if a == "--":
                break
            if a in _GIT_COMMIT_VALUE_FLAGS:
                arg_idx += 2
                continue
            if a in {"--dry-run", "--help", "-h"}:
                return False
            arg_idx += 1
        return True
    return False


def _extract_leading_env_vars(tokens: list[str]) -> dict[str, str]:
    """提取命令前导环境变量赋值（穿透 env/sudo/timeout/nice/nohup/time/command/exec 等包装命令），用于识别 GIT_DIR / GIT_WORK_TREE。"""
    env_map: dict[str, str] = {}
    stripped, _ = _strip_shell_prefixes(tokens)
    toks = list(stripped)
    for _ in range(10):
        idx = 0
        while idx < len(toks) and "=" in toks[idx] and not toks[idx].startswith("-"):
            k, v = toks[idx].split("=", 1)
            if k:
                env_map[k] = v
            idx += 1
        toks = toks[idx:]
        if not toks:
            break
        head = Path(toks[0]).name.lower()
        if head not in _WRAPPER_CMDS:
            break
        rest = toks[1:]
        if head == "env":
            i = 0
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-C", "-S"}:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                if "=" in t:
                    k, v = t.split("=", 1)
                    if k:
                        env_map[k] = v
                    i += 1
                    continue
                break
            toks = rest[i:]
        elif head == "sudo":
            i = 0
            while i < len(rest):
                t = rest[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-g", "-C", "-p", "-h", "-r", "-t"}:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                if "=" in t:
                    k, v = t.split("=", 1)
                    if k:
                        env_map[k] = v
                    i += 1
                    continue
                break
            toks = rest[i:]
        elif head == "timeout":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] in {"-s", "-k"}:
                    i += 2
                else:
                    i += 1
            if i < len(rest):
                i += 1
            toks = rest[i:]
        elif head == "nice":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-n":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        elif head == "exec":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "-a":
                    i += 2
                else:
                    i += 1
            toks = rest[i:]
        else:
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                if rest[i] == "--":
                    i += 1
                    break
                i += 1
            toks = rest[i:]
    return env_map


def _tokenize_command_with_parens_and_substs(command: str) -> list[tuple[str, list[str], list[str]]]:
    """按 shell 操作符切分命令，保留 '(' / ')' 边界、每段真实激活的命令替换载荷并过滤未加引号重定向。"""
    raw = str(command or "").strip()
    if not raw:
        return []
    lexed = _lex_shell_tokens(raw)

    items: list[tuple[str, list[str], list[str]]] = []
    cur: list[str] = []
    seg_substs: list[str] = []
    prev_op = ""
    saw_redir = False
    skip_next_redir_target = False
    for tok, is_op, substs, is_redir, needs_target in lexed:
        if is_op and tok == "(":
            skip_next_redir_target = False
            if cur or seg_substs:
                items.append((prev_op, cur, seg_substs))
                cur = []
                seg_substs = []
                prev_op = ""
            elif saw_redir and prev_op:
                items.append((prev_op, [], []))
                prev_op = ""
            saw_redir = False
            items.append(("(", [prev_op] if prev_op else [], []))
            prev_op = ""
            continue
        if is_op and tok == ")":
            skip_next_redir_target = False
            if cur or seg_substs:
                items.append((prev_op, cur, seg_substs))
                cur = []
                seg_substs = []
            elif saw_redir and prev_op:
                items.append((prev_op, [], []))
            elif prev_op == "&":
                items.append(("&", [], []))
            saw_redir = False
            prev_op = ""
            items.append((")", [], []))
            continue
        if is_op:
            skip_next_redir_target = False
            if cur or seg_substs:
                items.append((prev_op, cur, seg_substs))
                cur = []
                seg_substs = []
                saw_redir = False
                prev_op = tok
            elif saw_redir and prev_op:
                items.append((prev_op, [], []))
                saw_redir = False
                prev_op = tok
            elif tok == "\n" and prev_op in {"&&", "||", "|", "&", ";"}:
                pass
            else:
                saw_redir = False
                prev_op = tok
        else:
            for s in substs:
                if s not in seg_substs:
                    seg_substs.append(s)
            if is_redir:
                saw_redir = True
                skip_next_redir_target = needs_target
                continue
            if skip_next_redir_target:
                skip_next_redir_target = False
                continue
            cur.append(tok)
    if cur or seg_substs:
        items.append((prev_op, cur, seg_substs))
    elif saw_redir and prev_op:
        items.append((prev_op, [], []))
    elif prev_op == "&":
        items.append(("&", [], []))
    return items


def _tokenize_command_with_parens(command: str) -> list[tuple[str, list[str]]]:
    """按 shell 操作符切分命令，同时保留 '(' / ')' 子 shell 边界标记以便准确追踪 cd 作用域。"""
    return [(op, toks) for op, toks, _substs in _tokenize_command_with_parens_and_substs(command)]


def _git_dir_to_project_dir(git_dir: Path) -> Path:
    """将 --git-dir / GIT_DIR 指向的 .git 目录（或其 worktrees 子目录）还原为所属项目根目录。"""
    if git_dir.name == ".git":
        return git_dir.parent
    parts = git_dir.parts
    if ".git" in parts:
        idx = parts.index(".git")
        if idx > 0:
            return Path(*parts[:idx])
    return git_dir


def _extract_command_scope_targets_rec(
    command: str,
    cur_cwd: Path,
    commit_dirs: list[Path],
    test_dirs: list[Path],
    focus_dirs: list[Path],
    _depth: int = 0,
    allow_initial_certain: bool = True,
) -> None:
    if _depth > 3:
        return
    raw = str(command or "").strip()
    if not raw:
        return

    def _resolve_dir(raw_dir: str, base: Path, *, require_exists: bool = False) -> Path | None:
        cleaned = str(raw_dir or "").strip()
        if not cleaned or cleaned in {"-", "--"}:
            return None
        try:
            p = Path(cleaned).expanduser()
            if not p.is_absolute():
                p = base / p
            resolved = p.resolve()
            if require_exists and not resolved.is_dir():
                return None
            return resolved
        except OSError:
            return None

    items = _tokenize_command_with_parens_and_substs(raw)
    primary_cwd = cur_cwd
    certain_cwd: Path | None = cur_cwd if allow_initial_certain else None
    subshell_uncertain = not allow_initial_certain
    commit_cwds: list[Path] = [cur_cwd]
    history_cwds: list[Path] = [cur_cwd]
    if_depth = 0
    case_depth = 0
    loop_depth = 0
    brace_stack: list[bool] = []
    pending_func_body = False
    skip_func_parens = 0
    cwd_stack: list[tuple[Path, Path | None, list[Path], list[Path], bool, int, int, int, list[bool], bool]] = []

    def _brace_group_followed_by_subshell_op(open_idx: int, open_k_idx: int) -> bool:
        """检查从 open_idx[open_k_idx] 开启的花括号组 `{ ...; }` 在闭合 `}` 后是否紧跟 `|` / `&` / `||`。"""
        def _count_leading_braces(tok_list: list[str], start_k: int) -> int:
            cnt = 0
            kk = start_k
            while kk < len(tok_list):
                tk = tok_list[kk]
                if tk == "{":
                    cnt += 1
                    kk += 1
                elif tk == "function":
                    kk += 1
                    if kk < len(tok_list) and tok_list[kk] not in _SHELL_CONTROL_PREFIXES:
                        kk += 1
                elif tk in _SHELL_CONTROL_PREFIXES:
                    kk += 1
                else:
                    break
            return cnt

        b_depth = 1 + _count_leading_braces(items[open_idx][1], open_k_idx + 1)
        for j in range(open_idx + 1, len(items)):
            jop, jtoks, _jsub = items[j]
            if jop in {"(", ")"}:
                continue
            if not jtoks:
                continue
            if jtoks[0] == "}":
                b_depth -= 1
                if b_depth == 0:
                    if j + 1 < len(items):
                        nxt_op, nxt_toks, _ = items[j + 1]
                        eff = (
                            (nxt_toks[0] if nxt_toks else "")
                            if nxt_op == "("
                            else ("" if nxt_op == ")" else nxt_op)
                        )
                        return eff in {"|", "&", "||"}
                    return False
                continue
            b_depth += _count_leading_braces(jtoks, 0)
        return False

    for idx, (op, tokens, seg_substs) in enumerate(items):
        if skip_func_parens > 0:
            skip_func_parens -= 1
            continue
        if op == "(":
            paren_op = tokens[0] if tokens else ""
            cwd_stack.append(
                (
                    primary_cwd,
                    certain_cwd,
                    list(commit_cwds),
                    list(history_cwds),
                    subshell_uncertain,
                    if_depth,
                    case_depth,
                    loop_depth,
                    list(brace_stack),
                    pending_func_body,
                )
            )
            pending_func_body = False
            if paren_op in {"||", "|", "&"}:
                subshell_uncertain = True
                certain_cwd = None
            elif paren_op in {";", "\n"} and len(_dedup_paths(commit_cwds)) > 1:
                certain_cwd = None
            continue
        if op == ")":
            if cwd_stack:
                if case_depth > cwd_stack[-1][6]:
                    # case 分支模式结尾 ')'，并非闭合外层子 shell
                    continue
                (
                    primary_cwd,
                    certain_cwd,
                    commit_cwds,
                    history_cwds,
                    subshell_uncertain,
                    if_depth,
                    case_depth,
                    loop_depth,
                    brace_stack,
                    pending_func_body,
                ) = cwd_stack.pop()
            continue

        # 更新复合控制流（if/case/for/while/until/函数体/条件或管道花括号组）深度
        opened_compound = False
        is_posix_func_header = False
        if tokens:
            t0 = tokens[0]
            if t0 == "fi":
                if_depth = max(0, if_depth - 1)
            elif t0 == "esac" or (case_depth > 0 and t0 == "in" and len(tokens) >= 2 and tokens[1] == "esac"):
                case_depth = max(0, case_depth - 1)
            elif t0 == "done":
                loop_depth = max(0, loop_depth - 1)
            elif t0 == "}":
                if brace_stack:
                    brace_stack.pop()
            else:
                k_idx = 0
                while k_idx < len(tokens):
                    tk = tokens[k_idx]
                    if tk == "function":
                        pending_func_body = True
                        opened_compound = True
                        k_idx += 1
                        if k_idx < len(tokens) and tokens[k_idx] not in _SHELL_CONTROL_PREFIXES:
                            k_idx += 1
                        if k_idx >= len(tokens):
                            if (
                                idx + 2 < len(items)
                                and items[idx + 1][0] == "("
                                and items[idx + 2][0] == ")"
                                and not (items[idx + 1][1] and items[idx + 1][1][0])
                            ):
                                skip_func_parens = 2
                            break
                        continue
                    if tk == "if":
                        if_depth += 1
                        opened_compound = True
                        pending_func_body = False
                    elif tk == "case":
                        if not (k_idx + 3 < len(tokens) and tokens[k_idx + 2] == "in" and tokens[k_idx + 3] == "esac"):
                            case_depth += 1
                        opened_compound = True
                        pending_func_body = False
                    elif tk in {"for", "while", "until", "select"}:
                        loop_depth += 1
                        opened_compound = True
                        pending_func_body = False
                    elif tk == "{":
                        is_cond_brace = (
                            pending_func_body
                            or (op in {"&&", "||", "|"})
                            or (if_depth > 0)
                            or (case_depth > 0)
                            or (loop_depth > 0)
                            or any(brace_stack)
                            or _brace_group_followed_by_subshell_op(idx, k_idx)
                        )
                        brace_stack.append(is_cond_brace)
                        opened_compound = True
                        pending_func_body = False
                    elif tk in _SHELL_CONTROL_PREFIXES:
                        pass
                    else:
                        # 识别前缀之后或独立的 POSIX 函数定义 `name() ...`
                        if (
                            k_idx == len(tokens) - 1
                            and tk not in {"fi", "esac", "done", "}", "case", "for", "select", "function"}
                            and idx + 2 < len(items)
                            and items[idx + 1][0] == "("
                            and items[idx + 2][0] == ")"
                            and not (items[idx + 1][1] and items[idx + 1][1][0])
                        ):
                            pending_func_body = True
                            opened_compound = True
                            skip_func_parens = 2
                            is_posix_func_header = True
                        break
                    k_idx += 1
        if is_posix_func_header:
            continue

        in_control_flow = (
            (if_depth > 0)
            or (case_depth > 0)
            or (loop_depth > 0)
            or any(brace_stack)
            or pending_func_body
        )

        # 若此前存在条件 cd（commit_cwds 多于一个候选目录），遇到非 && 分隔符时当前实际目录不再确定
        if op in {";", "\n", "||", "&"} and len(_dedup_paths(commit_cwds)) > 1:
            certain_cwd = None

        # 按当前段所处的目录即时扫描本段内真实激活的命令替换 $(...) / `...`，避免被后续 cd 改写 cwd
        for sub in seg_substs:
            for base_d in _dedup_paths(commit_cwds):
                sub_certain = (
                    (not subshell_uncertain)
                    and (not in_control_flow)
                    and certain_cwd is not None
                    and _canon_path(base_d) == _canon_path(certain_cwd)
                )
                _extract_command_scope_targets_rec(
                    sub,
                    base_d,
                    commit_dirs,
                    test_dirs,
                    focus_dirs,
                    _depth + 1,
                    allow_initial_certain=sub_certain,
                )

        lead_env = _extract_leading_env_vars(tokens)
        stripped_tokens, _ = _strip_shell_prefixes(tokens)
        unwrapped = _unwrap_command_tokens(stripped_tokens)
        if not unwrapped:
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue
        head = Path(unwrapped[0]).name.lower()
        rest = unwrapped[1:]

        if head == "cd":
            target_arg = ""
            i = 0
            while i < len(rest):
                tok = rest[i]
                if tok == "--":
                    if i + 1 < len(rest):
                        target_arg = rest[i + 1]
                    break
                if tok.startswith("-") and tok != "-":
                    i += 1
                    continue
                target_arg = tok
                break
            if not target_arg:
                # 裸 cd（或 cd --）会切换到 $HOME
                target_arg = "~"
            next_op = ""
            if idx + 1 < len(items):
                nxt_op, nxt_tokens, _nxt_substs = items[idx + 1]
                if nxt_op == "(":
                    next_op = nxt_tokens[0] if nxt_tokens else ""
                elif nxt_op == ")":
                    next_op = ""
                else:
                    next_op = nxt_op
            # 仅当 cd 自身被管道或后台操作符直接放进子 shell（next_op in {'|', '&'}）时，不改写外层 cwd；
            # 注意 op == '&' 是前一条后台命令结束后的前台命令，必须正常更新 cwd。
            if next_op not in {"|", "&"}:
                if target_arg == "-":
                    # cd - 切回 $OLDPWD，静态无法确定精确目录，清空 certain_cwd 并保守并入全部历史可达目录
                    certain_cwd = None
                    old_candidates = _dedup_paths([*commit_cwds, *history_cwds, cur_cwd])
                    history_cwds = list(old_candidates)
                    commit_cwds = old_candidates
                    if pending_func_body and not opened_compound:
                        pending_func_body = False
                    continue

                resolved_primary = _resolve_dir(target_arg, primary_cwd, require_exists=True)
                if resolved_primary is not None:
                    primary_cwd = resolved_primary
                    focus_dirs.append(resolved_primary)
                resolved_candidates: list[Path] = []
                all_resolved = True
                for base_d in commit_cwds:
                    r_dir = _resolve_dir(target_arg, base_d, require_exists=True)
                    if r_dir is not None:
                        resolved_candidates.append(r_dir)
                    else:
                        # 若某候选目录下子目录不存在，shell 会留在原 base_d，必须保留防止绕过提交门禁
                        all_resolved = False
                        resolved_candidates.append(base_d)
                resolved_candidates = _dedup_paths(resolved_candidates)
                history_cwds = _dedup_paths([*history_cwds, *commit_cwds])
                if in_control_flow or op in {"&&", "||", "|"} or next_op == "||":
                    # 条件控制流/函数定义/管道/|| 兜底下的 cd 可能未执行，commit_cwds 保留保守并集防止绕过提交门禁
                    commit_cwds = _dedup_paths([*commit_cwds, *resolved_candidates])
                else:
                    commit_cwds = resolved_candidates

                if subshell_uncertain or in_control_flow:
                    certain_cwd = None
                else:
                    resolved_certain: Path | None = None
                    if certain_cwd is not None:
                        resolved_certain = _resolve_dir(target_arg, certain_cwd, require_exists=True)
                    elif all_resolved and len(resolved_candidates) == 1:
                        resolved_certain = resolved_candidates[0]

                    if op in {"", ";", "\n", "&"} and next_op not in {"|", "&", "||"}:
                        certain_cwd = resolved_certain
                    elif op == "&&" and next_op == "&&" and certain_cwd is not None:
                        certain_cwd = resolved_certain
                    else:
                        certain_cwd = None
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue

        if head == "git":
            is_commit_seg = _tokens_contain_git_commit(tokens)
            base_list = _dedup_paths(commit_cwds) if is_commit_seg else [primary_cwd]
            for base_d in base_list:
                git_cwd = base_d
                work_tree_dir: Path | None = None
                git_dir_path: Path | None = None
                i = 0
                while i < len(rest):
                    tok = rest[i]
                    if tok == "-C" and i + 1 < len(rest):
                        resolved = _resolve_dir(rest[i + 1], git_cwd)
                        if resolved is not None:
                            git_cwd = resolved
                        i += 2
                        continue
                    if tok.startswith("-C") and len(tok) > 2:
                        resolved = _resolve_dir(tok[2:], git_cwd)
                        if resolved is not None:
                            git_cwd = resolved
                        i += 1
                        continue
                    if tok == "--work-tree" and i + 1 < len(rest):
                        resolved = _resolve_dir(rest[i + 1], git_cwd)
                        if resolved is not None:
                            work_tree_dir = resolved
                        i += 2
                        continue
                    if tok.startswith("--work-tree="):
                        resolved = _resolve_dir(tok.split("=", 1)[1], git_cwd)
                        if resolved is not None:
                            work_tree_dir = resolved
                        i += 1
                        continue
                    if tok == "--git-dir" and i + 1 < len(rest):
                        resolved = _resolve_dir(rest[i + 1], git_cwd)
                        if resolved is not None:
                            git_dir_path = _git_dir_to_project_dir(resolved)
                        i += 2
                        continue
                    if tok.startswith("--git-dir="):
                        resolved = _resolve_dir(tok.split("=", 1)[1], git_cwd)
                        if resolved is not None:
                            git_dir_path = _git_dir_to_project_dir(resolved)
                        i += 1
                        continue
                    if tok in _GIT_GLOBAL_VALUE_FLAGS:
                        i += 2
                        continue
                    if tok.startswith("-"):
                        i += 1
                        continue
                    break

                if work_tree_dir is None and lead_env.get("GIT_WORK_TREE"):
                    resolved = _resolve_dir(lead_env["GIT_WORK_TREE"], git_cwd)
                    if resolved is not None:
                        work_tree_dir = resolved
                if git_dir_path is None and lead_env.get("GIT_DIR"):
                    resolved = _resolve_dir(lead_env["GIT_DIR"], git_cwd)
                    if resolved is not None:
                        git_dir_path = _git_dir_to_project_dir(resolved)

                git_targets: list[Path] = []
                if work_tree_dir is not None:
                    git_targets.append(work_tree_dir)
                if git_dir_path is not None and git_dir_path not in git_targets:
                    git_targets.append(git_dir_path)
                if not git_targets:
                    git_targets.append(git_cwd)

                focus_dirs.extend(git_targets)
                if is_commit_seg:
                    commit_dirs.extend(git_targets)
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue

        inner = _extract_shell_c_payload(unwrapped)
        if inner:
            for base_d in _dedup_paths(commit_cwds):
                inner_certain = (
                    (not in_control_flow)
                    and certain_cwd is not None
                    and _canon_path(base_d) == _canon_path(certain_cwd)
                )
                _extract_command_scope_targets_rec(
                    inner,
                    base_d,
                    commit_dirs,
                    test_dirs,
                    focus_dirs,
                    _depth + 1,
                    allow_initial_certain=inner_certain,
                )
            if pending_func_body and not opened_compound:
                pending_func_body = False
            continue

        focus_dirs.append(primary_cwd)
        if _segment_is_test_runner(tokens) and (not in_control_flow) and certain_cwd is not None:
            test_dirs.append(certain_cwd)
        if pending_func_body and not opened_compound:
            pending_func_body = False


def _dedup_paths(paths: list[Path]) -> list[Path]:
    dedup: list[Path] = []
    seen: set[str] = set()
    for p in paths:
        key = _canon_path(p)
        if key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup


def extract_command_scope_targets(command: str, base_cwd: str | Path) -> dict[str, list[Path]]:
    """按命令分段归属提取作用域目录：
    - commit_dirs: 实际执行 git commit 的目标目录列表
    - test_dirs: 实际执行测试命令的目标目录列表
    - focus_dirs: 整条命令涉及的目录列表（无显式切换时回退为 [base_cwd]）
    """
    base = Path(base_cwd)
    try:
        resolved_base = base.resolve()
    except OSError:
        resolved_base = base
    commit_dirs: list[Path] = []
    test_dirs: list[Path] = []
    focus_dirs: list[Path] = []
    _extract_command_scope_targets_rec(command, resolved_base, commit_dirs, test_dirs, focus_dirs)
    dedup_focus = _dedup_paths(focus_dirs) or [resolved_base]
    dedup_commit = _dedup_paths(commit_dirs)
    if not dedup_commit and _is_git_commit_command(command):
        dedup_commit = list(dedup_focus)
    return {
        "commit_dirs": dedup_commit,
        "test_dirs": _dedup_paths(test_dirs),
        "focus_dirs": dedup_focus,
    }


def _is_git_commit_command(command: str, _depth: int = 0) -> bool:
    """精确检测命令中是否包含实际的 git commit（穿透包装器、子 shell、$() 与 sh -c，排除 --dry-run / --help）。"""
    if _depth > 3:
        return False
    raw = str(command or "").strip()
    if not raw:
        return False

    for op, tokens, seg_substs in _tokenize_command_with_parens_and_substs(raw):
        if op not in {"(", ")"}:
            if _tokens_contain_git_commit(tokens):
                return True
            stripped, _ = _strip_shell_prefixes(tokens)
            unwrapped = _unwrap_command_tokens(stripped)
            inner = _extract_shell_c_payload(unwrapped)
            if inner and _is_git_commit_command(inner, _depth + 1):
                return True
        for sub in seg_substs:
            if _is_git_commit_command(sub, _depth + 1):
                return True
    return False


def _segment_is_test_runner(tokens: list[str]) -> bool:
    stripped, _ = _strip_shell_prefixes(tokens)
    unwrapped = _unwrap_command_tokens(stripped)
    if not unwrapped:
        return False
    # 若带 --help / -h / --version / -V 则不是实际执行测试
    for arg in unwrapped[1:]:
        if arg == "--":
            break
        if arg in {"--help", "-h", "--version", "-V"}:
            return False

    head = Path(unwrapped[0]).name.lower()
    args = unwrapped[1:]

    if head in _DIRECT_TEST_BINS:
        return True
    if _PYTHON_BIN_RE.match(head):
        for i, a in enumerate(args):
            if a == "-m" and i + 1 < len(args) and args[i + 1] in {"pytest", "unittest"}:
                return True
        return False
    if head == "swift":
        return bool(args) and args[0] == "test"
    if head == "xcodebuild":
        return any(a in {"test", "test-without-building"} for a in args)
    if head in {"npm", "pnpm", "yarn", "bun"}:
        if args and args[0] == "test":
            return True
        if len(args) >= 2 and args[0] == "run" and args[1] == "test":
            return True
        return False
    if head in {"go", "cargo"}:
        return bool(args) and args[0] == "test"
    if head == "node":
        return "--test" in args
    return False


def _analyze_test_command(command: str) -> tuple[bool, bool]:
    """返回 (is_test_cmd, can_mark_passed)。

    can_mark_passed 为 False 的典型情况：`pytest || true`、`pytest; true`、`pytest | cat`、
    `pytest && true || true`、`true || (cd a && pytest)`、`(pytest && true) && echo ok || true`，
    这些写法可能掩盖测试真实非零退出码或短路跳过测试，因此退出码 0 时不允许标记 tests_status='passed'。
    """
    items = _tokenize_command_with_parens(command)
    if not items:
        return False, False

    def _has_masking_sibling_after(start_idx: int) -> bool:
        """在同一括号层级向后扫描所有剩余兄弟节点，检测可掩盖失败退出码的操作符（忽略 case 分支 ')'）。"""
        rel_depth = 0
        rel_case_depth = 0
        rel_paren_case_depths: list[int] = []
        immediate = True
        for j in range(start_idx + 1, len(items)):
            jop, jtoks = items[j]
            if jop == "(":
                if rel_depth == 0:
                    eff_op = jtoks[0] if jtoks else ""
                    if eff_op in {"||", ";", "\n", "&"} or (immediate and eff_op == "|"):
                        return True
                    immediate = False
                rel_paren_case_depths.append(rel_case_depth)
                rel_depth += 1
                continue
            if jop == ")":
                if rel_depth == 0:
                    if rel_case_depth > 0:
                        # 当前层级内 case 模式结尾 ')'，并非闭合外层子 shell
                        continue
                    break
                if rel_paren_case_depths and rel_case_depth > rel_paren_case_depths[-1]:
                    continue
                if rel_paren_case_depths:
                    rel_paren_case_depths.pop()
                rel_depth -= 1
                continue
            if jtoks:
                if jtoks[0] == "esac" or (
                    rel_case_depth > 0 and jtoks[0] == "in" and len(jtoks) >= 2 and jtoks[1] == "esac"
                ):
                    rel_case_depth = max(0, rel_case_depth - 1)
                else:
                    jk = 0
                    while jk < len(jtoks):
                        tk = jtoks[jk]
                        if tk == "function":
                            jk += 1
                            if jk < len(jtoks) and jtoks[jk] not in _SHELL_CONTROL_PREFIXES:
                                jk += 1
                            continue
                        if tk == "case":
                            if not (jk + 3 < len(jtoks) and jtoks[jk + 2] == "in" and jtoks[jk + 3] == "esac"):
                                rel_case_depth += 1
                            jk += 1
                            continue
                        if tk in _SHELL_CONTROL_PREFIXES:
                            jk += 1
                            continue
                        break
            if rel_depth == 0:
                if jop in {"||", ";", "\n", "&"} or (immediate and jop == "|"):
                    return True
                # ')' 后紧跟仅含重定向命令替换的空词段（jop == "" 且 jtoks == []）时，不破坏紧邻管道检测
                if jop or jtoks:
                    immediate = False
        return False

    # 预计算每对括号的 (open_op, close_idx, is_negated, is_func_body)，并追踪 case_depth 防止 case 模式 ')' 提前弹栈
    open_stack: list[tuple[int, str, bool, bool, int]] = []
    paren_meta: dict[int, tuple[str, int, bool, bool]] = {}
    pre_case_depth = 0
    pre_pending_func = False
    pre_skip_func_parens = 0
    for idx, (op, tokens) in enumerate(items):
        if pre_skip_func_parens > 0:
            pre_skip_func_parens -= 1
            continue
        if op == "(":
            open_op = tokens[0] if tokens else ""
            is_negated = False
            if idx > 0:
                prev_op_item, prev_toks = items[idx - 1]
                if prev_op_item not in {"(", ")"} and prev_toks and prev_toks[-1] == "!":
                    is_negated = True
            open_stack.append((idx, open_op, is_negated, pre_pending_func, pre_case_depth))
            pre_pending_func = False
            continue
        if op == ")":
            if open_stack:
                if pre_case_depth > open_stack[-1][4]:
                    continue
                open_idx, open_op, is_negated, is_func_body, _saved_cd = open_stack.pop()
                paren_meta[open_idx] = (open_op, idx, is_negated, is_func_body)
            continue
        if tokens:
            if tokens[0] == "esac" or (
                pre_case_depth > 0 and tokens[0] == "in" and len(tokens) >= 2 and tokens[1] == "esac"
            ):
                pre_case_depth = max(0, pre_case_depth - 1)
                pre_pending_func = False
            else:
                pk = 0
                saw_trailing_func = False
                while pk < len(tokens):
                    tk = tokens[pk]
                    if tk == "function":
                        pk += 1
                        if pk < len(tokens) and tokens[pk] not in _SHELL_CONTROL_PREFIXES:
                            pk += 1
                        if pk >= len(tokens):
                            saw_trailing_func = True
                            if (
                                idx + 2 < len(items)
                                and items[idx + 1][0] == "("
                                and items[idx + 2][0] == ")"
                                and not (items[idx + 1][1] and items[idx + 1][1][0])
                            ):
                                pre_skip_func_parens = 2
                            break
                        continue
                    if tk == "case":
                        if not (pk + 3 < len(tokens) and tokens[pk + 2] == "in" and tokens[pk + 3] == "esac"):
                            pre_case_depth += 1
                        pk += 1
                        continue
                    if tk in _SHELL_CONTROL_PREFIXES:
                        pk += 1
                        continue
                    if (
                        pk == len(tokens) - 1
                        and tk not in {"fi", "esac", "done", "}", "case", "for", "select", "function"}
                        and idx + 2 < len(items)
                        and items[idx + 1][0] == "("
                        and items[idx + 2][0] == ")"
                        and not (items[idx + 1][1] and items[idx + 1][1][0])
                    ):
                        saw_trailing_func = True
                        pre_skip_func_parens = 2
                    break
                pre_pending_func = saw_trailing_func

    found_test = False
    can_mark = True
    active_parens: list[tuple[str, int, bool, bool, int]] = []
    cur_case_depth = 0
    cur_if_depth = 0
    cur_loop_depth = 0
    cur_func_brace_depth = 0
    cur_pending_func = False
    cur_skip_func_parens = 0
    for idx, (op, tokens) in enumerate(items):
        if cur_skip_func_parens > 0:
            cur_skip_func_parens -= 1
            continue
        if op == "(":
            p_open_op, p_close_idx, p_neg, p_func = paren_meta.get(
                idx, (tokens[0] if tokens else "", -1, False, cur_pending_func)
            )
            active_parens.append((p_open_op, p_close_idx, p_neg, p_func or cur_pending_func, cur_case_depth))
            cur_pending_func = False
            continue
        if op == ")":
            if active_parens:
                if cur_case_depth > active_parens[-1][4]:
                    continue
                active_parens.pop()
            continue

        opened_compound = False
        is_posix_func_header = False
        if tokens:
            t0 = tokens[0]
            if t0 == "fi":
                cur_if_depth = max(0, cur_if_depth - 1)
            elif t0 == "esac" or (cur_case_depth > 0 and t0 == "in" and len(tokens) >= 2 and tokens[1] == "esac"):
                cur_case_depth = max(0, cur_case_depth - 1)
            elif t0 == "done":
                cur_loop_depth = max(0, cur_loop_depth - 1)
            elif t0 == "}":
                cur_func_brace_depth = max(0, cur_func_brace_depth - 1)
            else:
                ck = 0
                while ck < len(tokens):
                    tk = tokens[ck]
                    if tk == "function":
                        cur_pending_func = True
                        opened_compound = True
                        ck += 1
                        if ck < len(tokens) and tokens[ck] not in _SHELL_CONTROL_PREFIXES:
                            ck += 1
                        if ck >= len(tokens):
                            if (
                                idx + 2 < len(items)
                                and items[idx + 1][0] == "("
                                and items[idx + 2][0] == ")"
                                and not (items[idx + 1][1] and items[idx + 1][1][0])
                            ):
                                cur_skip_func_parens = 2
                            break
                        continue
                    if tk == "if":
                        cur_if_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk == "case":
                        if not (ck + 3 < len(tokens) and tokens[ck + 2] == "in" and tokens[ck + 3] == "esac"):
                            cur_case_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk in {"for", "while", "until", "select"}:
                        cur_loop_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk == "{":
                        if cur_pending_func or cur_func_brace_depth > 0:
                            cur_func_brace_depth += 1
                        opened_compound = True
                        cur_pending_func = False
                    elif tk in _SHELL_CONTROL_PREFIXES:
                        pass
                    else:
                        if (
                            ck == len(tokens) - 1
                            and tk not in {"fi", "esac", "done", "}", "case", "for", "select", "function"}
                            and idx + 2 < len(items)
                            and items[idx + 1][0] == "("
                            and items[idx + 2][0] == ")"
                            and not (items[idx + 1][1] and items[idx + 1][1][0])
                        ):
                            cur_pending_func = True
                            opened_compound = True
                            cur_skip_func_parens = 2
                            is_posix_func_header = True
                        break
                    ck += 1
        if is_posix_func_header:
            continue

        in_non_exec_or_cond = (
            (cur_if_depth > 0)
            or (cur_case_depth > 0)
            or (cur_loop_depth > 0)
            or (cur_func_brace_depth > 0)
            or cur_pending_func
        )
        if _segment_is_test_runner(tokens):
            found_test = True
            _, seg_neg_or_cond = _strip_shell_prefixes(tokens)
            if in_non_exec_or_cond or seg_neg_or_cond or op in {"||", "|", "&"}:
                can_mark = False
            elif _has_masking_sibling_after(idx):
                can_mark = False
            else:
                for p_open_op, p_close_idx, p_negated, p_func_body, _p_cd in active_parens:
                    if p_negated or p_func_body or p_open_op in {"||", "|", "&"}:
                        can_mark = False
                        break
                    if p_close_idx >= 0 and _has_masking_sibling_after(p_close_idx):
                        can_mark = False
                        break
        if cur_pending_func and not opened_compound:
            cur_pending_func = False

    if not found_test:
        return False, False
    return True, can_mark


def _is_test_command(command: str) -> bool:
    is_test, _ = _analyze_test_command(command)
    return is_test


def check_before_command(
    session_id: str,
    command: str,
    *,
    planned_edit_paths: list[Path | str] | None = None,
    ignore_bypass: bool = False,
) -> tuple[bool, str]:
    """在命令执行前只读校验 git commit 硬卡口（不提前消费一次性 bypass，防审批/启动失败丢失）。"""
    mode = get_orchestrator_mode()
    if mode == "off" or not _env_flag("MCP_COMMIT_GATE", True):
        return True, ""
    if not _is_git_commit_command(command):
        return True, ""

    will_mutate_code = any(_is_code_file(Path(p)) for p in (planned_edit_paths or []))

    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        if not st.modified_code_files and not will_mutate_code:
            return True, ""
        if st.commit_bypass_reason and not ignore_bypass:
            return True, f"\n[提交门禁 · 应急放行] 已记录放行理由：{st.commit_bypass_reason}"

        missing: list[str] = []
        if will_mutate_code or st.tests_status != "passed":
            missing.append("自动化测试尚未通过")
        if will_mutate_code or st.review_status != "passed":
            missing.append("独立只读审查尚未登记通过（需调用 work_gate(action='mark_review', passed=True)）")
        if not missing:
            return True, ""

        dirty_count = max(len(st.modified_code_files), 1 if will_mutate_code else 0)
        msg = (
            f"[提交门禁拦截] 本轮修改了 {dirty_count} 个代码文件，但尚不满足提交条件："
            + "；".join(missing)
            + "。若确需紧急提交，可调用 work_gate(action='bypass_commit', reason='说明原因') 单次放行。"
        )
        if mode == "warn":
            return True, "\n" + msg.replace("提交门禁拦截", "提交门禁提醒")
        return False, msg


def consume_commit_bypass(session_id: str, command: str) -> None:
    """在 git commit 子进程实际启动后消费一次性应急放行，确保审批拒绝或 spawn 失败不白白吞掉放行权。"""
    if not _is_git_commit_command(command):
        return
    with _GUARD_LOCK:
        st = _SESSIONS.get(_normalize_sid(session_id))
        if st is not None and st.commit_bypass_reason:
            st.commit_bypass_reason = ""


def record_command_result(
    session_id: str,
    command: str,
    returncode: int,
    *,
    apply_test: bool = True,
    apply_commit: bool = True,
) -> str:
    """根据命令执行结果更新测试通过态、防死磕计数，以及 git commit 成功后的会话重置。"""
    mode = get_orchestrator_mode()
    thrash_limit = _env_int("MCP_ANTI_THRASH_LIMIT", 2, min_val=1, max_val=20)
    notice = ""
    reset_reminders = False

    is_test, can_mark_passed = _analyze_test_command(command) if apply_test else (False, False)
    is_commit = _is_git_commit_command(command) if apply_commit else False
    if not is_test and not is_commit:
        return ""

    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        if is_test:
            if returncode == 0 and can_mark_passed:
                st.tests_status = "passed"
                st.consecutive_test_failures = 0
                st.consecutive_file_edits.clear()
            elif returncode != 0:
                st.tests_status = "failed"
                st.consecutive_test_failures += 1
                if mode != "off" and st.consecutive_test_failures >= thrash_limit:
                    if mode == "auto":
                        st.phase = "PLAN"
                        st.thrash_triggered = True
                        notice = (
                            f"\n[防死磕触发 · 已自动退回 PLAN 态] 测试已连续失败 {st.consecutive_test_failures} 次。"
                            f"请停下试错，重新检查根因与同源影响后，通过 work_gate(action='submit_plan') 提交修正方案。"
                        )
                    else:
                        notice = (
                            f"\n[防死磕提醒] 测试已连续失败 {st.consecutive_test_failures} 次，建议停下重新定位根因。"
                        )

        if returncode == 0 and is_commit:
            st.modified_files.clear()
            st.modified_code_files.clear()
            st.consecutive_file_edits.clear()
            st.consecutive_test_failures = 0
            st.tests_status = "not_run"
            st.review_status = "not_run"
            st.review_summary = ""
            st.commit_bypass_reason = ""
            st.thrash_triggered = False
            st.phase = "PLAN"
            st.state_epoch += 1
            reset_reminders = True

    if reset_reminders:
        reset_action_rule_reminders(base_session_id(session_id))
    return notice


def mark_review(session_id: str, passed: bool, summary: str = "") -> dict[str, Any]:
    """登记独立只读审查结论。"""
    clean_sum = redact_secrets(str(summary or "").strip())[:300]
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        st.review_status = "passed" if passed else "failed"
        st.review_summary = clean_sum
    return {
        "ok": True,
        "review_status": "passed" if passed else "failed",
        "summary": clean_sum,
        "message": "已登记独立审查通过。" if passed else "已登记独立审查未通过，请修复后复审。",
    }


def bypass_commit(session_id: str, reason: str) -> dict[str, Any]:
    """登记一次性 git commit 应急放行理由。"""
    clean_reason = redact_secrets(str(reason or "").strip())[:200]
    if not clean_reason:
        return {"ok": False, "message": "应急放行必须填写具体 reason。"}
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
        st.commit_bypass_reason = clean_reason
    return {
        "ok": True,
        "reason": clean_reason,
        "message": f"已登记单次 git commit 应急放行（理由：{clean_reason}），仅对下一次提交有效。",
    }


def format_heartbeat(session_id: str) -> str:
    """防遗忘状态心跳：仅当本轮有未提交的代码修改或处于暂停态时输出极短一行，其余 0 字节。"""
    if get_orchestrator_mode() == "off":
        return ""
    norm_sid = _normalize_sid(session_id)
    with _GUARD_LOCK:
        st = _SESSIONS.get(norm_sid)
        if st is None:
            return ""
        if not st.modified_code_files and st.phase != "BLOCKED_NEED_USER":
            return ""
        test_label = {"not_run": "未跑", "passed": "通过", "failed": "失败"}.get(st.tests_status, "未跑")
        rev_label = {"not_run": "未过", "passed": "通过", "failed": "未过"}.get(st.review_status, "未过")
        scope = parse_project_scope(norm_sid)
        scope_part = f" | {Path(scope).name or scope}" if scope else ""
        return (
            f"\n[Gate: {st.phase}{scope_part} | 已改 {len(st.modified_code_files)} 代码文件 | "
            f"单测: {test_label} | 独立审查: {rev_label}]"
        )


def get_session_snapshot(session_id: str = "default") -> dict[str, Any]:
    norm_sid = _normalize_sid(session_id)
    with _GUARD_LOCK:
        st = _SESSIONS.get(norm_sid)
        if st is None:
            return {
                "mode": get_orchestrator_mode(),
                "phase": "PLAN",
                "read_files_count": 0,
                "searched_queries_count": 0,
                "modified_files_count": 0,
                "modified_code_files_count": 0,
                "tests_status": "not_run",
                "review_status": "not_run",
                "consecutive_test_failures": 0,
                "thrash_triggered": False,
                "blocked_reason": "",
                "has_commit_bypass": False,
                "state_epoch": 0,
            }
        return {
            "mode": get_orchestrator_mode(),
            "phase": st.phase,
            "read_files_count": len(st.read_files),
            "searched_queries_count": len(st.searched_queries),
            "modified_files_count": len(st.modified_files),
            "modified_code_files_count": len(st.modified_code_files),
            "tests_status": st.tests_status,
            "review_status": st.review_status,
            "consecutive_test_failures": st.consecutive_test_failures,
            "thrash_triggered": st.thrash_triggered,
            "blocked_reason": st.blocked_reason,
            "has_commit_bypass": bool(st.commit_bypass_reason),
            "state_epoch": st.state_epoch,
        }


def get_status_report(session_id: str = "default") -> str:
    norm_sid = _normalize_sid(session_id)
    snap = get_session_snapshot(norm_sid)
    scope = parse_project_scope(norm_sid)
    lines = [
        f"监工状态（模式：{snap['mode']}）",
    ]
    if scope:
        lines.append(f"- 当前项目作用域：{scope}")
    lines.extend([
        f"- 当前阶段：{snap['phase']}",
        f"- 本轮已读文件：{snap['read_files_count']} 个 | 同源搜索：{snap['searched_queries_count']} 次",
        f"- 未提交改动：{snap['modified_files_count']} 个文件（其中代码文件 {snap['modified_code_files_count']} 个）",
        f"- 单测状态：{snap['tests_status']} | 独立审查：{snap['review_status']}",
    ])
    if snap["blocked_reason"]:
        lines.append(f"- 暂停原因：{snap['blocked_reason']}")
    if snap["thrash_triggered"]:
        lines.append("- 防死磕状态：已触发，需重新提交方案解锁")

    base = base_session_id(norm_sid)
    other_scopes: list[str] = []
    with _GUARD_LOCK:
        for k, other_st in _SESSIONS.items():
            if k == norm_sid or base_session_id(k) != base:
                continue
            if not other_st.modified_code_files and other_st.phase == "PLAN":
                continue
            o_scope = parse_project_scope(k) or "default"
            o_label = (Path(o_scope).name or o_scope) if o_scope != "default" else "default"
            other_scopes.append(
                f"{o_label}({other_st.phase}, 已改 {len(other_st.modified_code_files)} 代码文件)"
            )
    if other_scopes:
        lines.append(f"- 同客户端其他活跃项目：{', '.join(other_scopes[:6])}")
    return "\n".join(lines)
