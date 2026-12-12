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
import shlex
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
_SHELL_CMDS = {"sh", "bash", "zsh", "dash", "ksh"}
_DIRECT_TEST_BINS = {"pytest", "jest", "vitest", "mocha", "ctest"}
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_SUBSHELL_SUBST_RE = re.compile(r"\$\(([^()]+)\)")
_BACKTICK_SUBST_RE = re.compile(r"`([^`]+)`")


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


def _normalize_sid(session_id: str) -> str:
    return (session_id or "default").strip() or "default"


def _get_state_locked(session_id: str) -> SessionGuardState:
    sid = _normalize_sid(session_id)
    st = _SESSIONS.get(sid)
    if st is None:
        st = SessionGuardState()
        _SESSIONS[sid] = st
        while len(_SESSIONS) > _MAX_SESSIONS:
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
            reset_action_rule_reminders(sid)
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
    reset_action_rule_reminders(sid)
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


def _split_command_segments_with_ops(command: str) -> list[tuple[str, list[str]]]:
    """引号感知地按 shell 控制分隔符（&&, ||, ;, |, &, 换行）切分命令，保留紧邻分隔符。"""
    raw = str(command or "").strip()
    if not raw:
        return []
    try:
        lexer = shlex.shlex(raw, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = False
        tokens = list(lexer)
    except ValueError:
        tokens = raw.split()

    segments: list[tuple[str, list[str]]] = []
    cur: list[str] = []
    prev_op = ""
    for tok in tokens:
        if tok in {"(", ")"}:
            if cur:
                segments.append((prev_op, cur))
                cur = []
                prev_op = ""
            continue
        if tok in {";", "&&", "||", "|", "&", "\n"} or (tok and all(c in ";&|" for c in tok)):
            if cur:
                segments.append((prev_op, cur))
                cur = []
            prev_op = tok
        else:
            cur.append(tok)
    if cur:
        segments.append((prev_op, cur))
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
    """检测 sh -c '...' / bash -lc '...' 形式，提取内层命令字符串。"""
    if len(tokens) < 3:
        return None
    head = Path(tokens[0]).name.lower()
    if head not in _SHELL_CMDS:
        return None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return None
        if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
            return tokens[i + 1] if i + 1 < len(tokens) else None
        if tok.startswith("-"):
            i += 1
            continue
        return None
    return None


def _tokens_contain_git_commit(tokens: list[str]) -> bool:
    unwrapped = _unwrap_command_tokens(tokens)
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


def _is_git_commit_command(command: str, _depth: int = 0) -> bool:
    """精确检测命令中是否包含实际的 git commit（穿透包装器、子 shell、$() 与 sh -c，排除 --dry-run / --help）。"""
    if _depth > 3:
        return False
    raw = str(command or "").strip()
    if not raw:
        return False

    for _op, tokens in _split_command_segments_with_ops(raw):
        if _tokens_contain_git_commit(tokens):
            return True
        unwrapped = _unwrap_command_tokens(tokens)
        inner = _extract_shell_c_payload(unwrapped)
        if inner and _is_git_commit_command(inner, _depth + 1):
            return True

    # 检查命令替换 $(...) 和反引号 `...`
    for sub in _SUBSHELL_SUBST_RE.findall(raw):
        if _is_git_commit_command(sub, _depth + 1):
            return True
    for sub in _BACKTICK_SUBST_RE.findall(raw):
        if _is_git_commit_command(sub, _depth + 1):
            return True
    return False


def _segment_is_test_runner(tokens: list[str]) -> bool:
    unwrapped = _unwrap_command_tokens(tokens)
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

    can_mark_passed 为 False 的典型情况：`pytest || true`、`pytest; true`、`pytest | cat`，
    这些写法可能掩盖测试真实非零退出码，因此退出码 0 时不允许标记 tests_status='passed'。
    """
    segments = _split_command_segments_with_ops(command)
    if not segments:
        return False, False
    test_indices: list[int] = []
    for idx, (_op, tokens) in enumerate(segments):
        if _segment_is_test_runner(tokens):
            test_indices.append(idx)
    if not test_indices:
        return False, False

    for idx in test_indices:
        prev_op = segments[idx][0]
        if prev_op in {"||", "|", "&"}:
            return True, False
        if idx + 1 < len(segments):
            next_op = segments[idx + 1][0]
            if next_op in {"||", ";", "|", "&", "\n"}:
                return True, False
    return True, True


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


def record_command_result(session_id: str, command: str, returncode: int) -> str:
    """根据命令执行结果更新测试通过态、防死磕计数，以及 git commit 成功后的会话重置。"""
    mode = get_orchestrator_mode()
    thrash_limit = _env_int("MCP_ANTI_THRASH_LIMIT", 2, min_val=1, max_val=20)
    notice = ""
    reset_reminders = False

    is_test, can_mark_passed = _analyze_test_command(command)
    is_commit = _is_git_commit_command(command)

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
        reset_action_rule_reminders(session_id)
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
    with _GUARD_LOCK:
        st = _SESSIONS.get(_normalize_sid(session_id))
        if st is None:
            return ""
        if not st.modified_code_files and st.phase != "BLOCKED_NEED_USER":
            return ""
        test_label = {"not_run": "未跑", "passed": "通过", "failed": "失败"}.get(st.tests_status, "未跑")
        rev_label = {"not_run": "未过", "passed": "通过", "failed": "未过"}.get(st.review_status, "未过")
        return (
            f"\n[Gate: {st.phase} | 已改 {len(st.modified_code_files)} 代码文件 | "
            f"单测: {test_label} | 独立审查: {rev_label}]"
        )


def get_session_snapshot(session_id: str = "default") -> dict[str, Any]:
    with _GUARD_LOCK:
        st = _get_state_locked(session_id)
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
    snap = get_session_snapshot(session_id)
    lines = [
        f"监工状态（模式：{snap['mode']}）",
        f"- 当前阶段：{snap['phase']}",
        f"- 本轮已读文件：{snap['read_files_count']} 个 | 同源搜索：{snap['searched_queries_count']} 次",
        f"- 未提交改动：{snap['modified_files_count']} 个文件（其中代码文件 {snap['modified_code_files_count']} 个）",
        f"- 单测状态：{snap['tests_status']} | 独立审查：{snap['review_status']}",
    ]
    if snap["blocked_reason"]:
        lines.append(f"- 暂停原因：{snap['blocked_reason']}")
    if snap["thrash_triggered"]:
        lines.append("- 防死磕状态：已触发，需重新提交方案解锁")
    return "\n".join(lines)
