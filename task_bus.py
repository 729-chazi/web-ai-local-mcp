"""Local Delegate Task Bus for 0-token-wait external agent -> Gemini Web workflows.

Clean-room implementation for `web-ai-local-mcp` v2.2.0:
- External local agents (e.g. Claude Code, Antigravity, Cursor) submit a structured
  verification / code-review / visual-acceptance task to the localhost-only control plane.
- The local CLI blocks cheaply (via long-poll on a per-task threading.Event) while
  Gemini Web executes tests, inspects diffs/screenshots, runs its own independent
  subagent review, and calls `report_task_done(...)`.
- Findings are preserved in a private structured report, with explicit incomplete status at the resource boundary.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from safety import HOME_DIR, get_default_workspace
from secrets_guard import is_protected_secret_file, redact_secrets

from delegate_records import MAX_REPORT_BYTES, bound_report, persist_report, read_json_record, write_json_record
from activity_scope import registered_delegate_group
from mcp_server.auth_utils import constant_time_equal, sanitize_log_line
MAX_PROMPT_BYTES = 32 * 1024
MAX_TASKS = 50
MAX_ATTACHMENTS = 6
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 256 * 1024
_SNAPSHOT_DIR_NAME = "task-bus-snapshot"
_SNAPSHOT_FILE_NAME = "snapshot.json"
_SNAPSHOT_SCHEMA_VERSION = 1

_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

VALID_MODES = (
    "verify",
    "review",
    "verify-and-review",
    "visual-acceptance",
    "custom",
)
VALID_REPORT_STATUSES = ("passed", "failed", "needs_human")
TERMINAL_TASK_STATES = frozenset({"passed", "failed", "needs_human", "cancelled"})
CLAIMABLE_TASK_STATES = frozenset({"pending", "dispatching"})
_VALID_SNAPSHOT_STATES = TERMINAL_TASK_STATES | CLAIMABLE_TASK_STATES | frozenset({"running"})

ALLOWED_ATTACHMENT_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".heic",
        ".heif",
        ".pdf",
        ".txt",
        ".md",
        ".json",
        ".csv",
        ".log",
    }
)

_SENSITIVE_HOME_DIRS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".config",
    ".claude",
    ".gemini-local-mcp",
    ".docker",
    ".gcloud",
    ".azure",
    ".gemini",
    ".cursor",
    "Library/Keychains",
    "Library/Application Support",
)

_SENSITIVE_NAME_TOKENS = (
    "secret",
    "credential",
    "token",
    "private_key",
    "keystore",
    "apikey",
    "api_key",
)
_SENSITIVE_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})

_LOCK = threading.Lock()
_TASKS: dict[str, _TaskRecord] = {}
_TASK_ORDER: list[str] = []
_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_GEN = 0
_LAST_WRITTEN_SNAPSHOT_GEN = 0


def _norm_path_str(p: Path) -> str:
    """Normalize path string for boundary/sensitive comparisons (case-insensitive on macOS/Windows)."""
    s = os.path.normcase(str(p))
    if sys.platform == "darwin":
        s = s.lower()
    return s.rstrip(os.sep) or os.sep


def _is_within_dir(child: Path, parent: Path) -> bool:
    c = _norm_path_str(child)
    p = _norm_path_str(parent)
    if c == p:
        return True
    prefix = p if p == os.sep else p + os.sep
    return c.startswith(prefix)


def _allowed_attachment_roots(base_cwd: Path) -> list[Path]:
    roots: list[Path] = [base_cwd.resolve()]
    tmp_candidates = [Path(tempfile.gettempdir())]
    if sys.platform == "darwin":
        tmp_candidates.extend([Path("/tmp"), Path("/private/tmp"), Path("/var/folders"), Path("/private/var/folders")])
    for cand in tmp_candidates:
        try:
            resolved = cand.resolve()
            if resolved not in roots:
                roots.append(resolved)
        except OSError:
            pass
    return roots


@dataclass(frozen=True)
class TaskGateContext:
    """Private directory and project identity captured when a task is created."""

    cwd: Path
    cwd_identity: tuple[int, int]
    scope: Path
    scope_identity: tuple[int, int]


@dataclass
class _TaskRecord:
    task_id: str
    mode: str
    cwd: str
    prompt: str
    test_cmd: str
    attachments: list[str]
    account_id: str
    mention: str
    state: str = "pending"  # dispatching | pending | running | passed | failed | needs_human | cancelled
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    created_ts: float = field(default_factory=time.time)
    created_mono: float = field(default_factory=time.monotonic)
    dispatched_mono: float = 0.0
    claimed_mono: float = 0.0
    last_poll_mono: float = 0.0
    active_waiters: int = 0
    lease_enabled: bool = False
    schedule_timeout_warned: bool = False
    run_id: str = ""
    claimed_at: str = ""
    finished_at: str = ""
    wait_ended_at: str = ""
    wait_ended_reason: str = ""
    report: dict[str, Any] | None = None
    report_bytes: int = 0
    delegate_followups: int | None = None
    cancel_reason: str = ""
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    gate_context: TaskGateContext | None = field(default=None, repr=False)
    activity_group_key: str = field(default="未归属 · 网页委派", repr=False)
    control_request_token: str = field(default="", repr=False)
    finalizing: bool = field(default=False, repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "mode": self.mode,
            "cwd": self.cwd,
            "prompt": self.prompt,
            "test_cmd": self.test_cmd,
            "attachments": list(self.attachments),
            "account_id": self.account_id,
            "mention": self.mention,
            "state": self.state,
            "is_terminal": self.state in TERMINAL_TASK_STATES,
            "created_at": self.created_at,
            "claimed_at": self.claimed_at,
            "finished_at": self.finished_at,
            "wait_ended_at": self.wait_ended_at,
            "wait_ended_reason": self.wait_ended_reason,
            "report": self.report,
            "report_bytes": self.report_bytes,
            "delegate_followups": self.delegate_followups,
            "cancel_reason": self.cancel_reason,
        }

    def to_snapshot_dict(self) -> dict[str, Any]:
        """Zero-PII metadata snapshot only; excludes prompt, cwd, test_cmd, attachments, report, and tokens."""
        return {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "mode": self.mode,
            "state": self.state,
            "is_terminal": self.state in TERMINAL_TASK_STATES,
            "created_at": self.created_at,
            "claimed_at": self.claimed_at,
            "finished_at": self.finished_at,
            "wait_ended_at": self.wait_ended_at,
            "wait_ended_reason": sanitize_log_line(redact_secrets(self.wait_ended_reason), max_len=120, default="")
            if self.wait_ended_reason
            else "",
            "cancel_reason": sanitize_log_line(redact_secrets(self.cancel_reason), max_len=200, default="")
            if self.cancel_reason
            else "",
            "report_bytes": max(0, int(self.report_bytes or 0)),
            "read_only_snapshot": True,
        }


def _prepare_snapshot_locked() -> tuple[int, dict[str, Any]]:
    """Capture a zero-PII snapshot payload and monotonic generation under _LOCK (zero disk I/O)."""
    global _SNAPSHOT_GEN
    _SNAPSHOT_GEN += 1
    gen = _SNAPSHOT_GEN
    tasks_payload = [
        _TASKS[tid].to_snapshot_dict()
        for tid in _TASK_ORDER
        if tid in _TASKS
    ]
    return gen, {
        "schema_version": _SNAPSHOT_SCHEMA_VERSION,
        "generation": gen,
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": tasks_payload,
    }


def _write_snapshot_best_effort(snap: tuple[int, dict[str, Any]] | None) -> bool:
    """Atomically write the latest task-bus snapshot outside _LOCK using a monotonic generation guard."""
    global _LAST_WRITTEN_SNAPSHOT_GEN
    if snap is None:
        return False
    if os.environ.get("MCP_TASK_BUS_SNAPSHOT", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    gen, payload = snap
    with _SNAPSHOT_LOCK:
        if gen <= _LAST_WRITTEN_SNAPSHOT_GEN:
            return False
        try:
            write_json_record(_SNAPSHOT_DIR_NAME, _SNAPSHOT_FILE_NAME, payload, MAX_SNAPSHOT_BYTES)
            _LAST_WRITTEN_SNAPSHOT_GEN = gen
            return True
        except (OSError, ValueError, RuntimeError):
            return False


def _opt_str(entry: dict[str, Any], key: str, max_len: int) -> str:
    val = entry.get(key)
    if not isinstance(val, str):
        return ""
    return val.strip()[:max_len]


def load_persisted_task_snapshots(limit: int = MAX_TASKS) -> list[dict[str, Any]]:
    """Load historical zero-PII task metadata snapshots strictly read-only.

    Never re-enqueues tasks into `_TASKS` or `_TASK_ORDER`, never makes them claimable,
    and never restores prompts, reports, cwds, attachments, or control tokens.
    """
    try:
        raw_lim = MAX_TASKS if isinstance(limit, bool) or limit is None else int(limit)
    except (ValueError, TypeError):
        raw_lim = MAX_TASKS
    cap = max(1, min(raw_lim if raw_lim > 0 else MAX_TASKS, MAX_TASKS))
    try:
        data = read_json_record(_SNAPSHOT_DIR_NAME, _SNAPSHOT_FILE_NAME, MAX_SNAPSHOT_BYTES)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != _SNAPSHOT_SCHEMA_VERSION:
        return []
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list):
        return []
    sanitized: list[dict[str, Any]] = []
    for entry in reversed(raw_tasks):
        if not isinstance(entry, dict):
            continue
        tid = _opt_str(entry, "task_id", 64)
        state = _opt_str(entry, "state", 32)
        mode = _opt_str(entry, "mode", 32)
        if not tid or state not in _VALID_SNAPSHOT_STATES or mode not in VALID_MODES:
            continue
        raw_rb = entry.get("report_bytes", 0)
        if not isinstance(raw_rb, bool) and isinstance(raw_rb, int):
            report_bytes = max(0, raw_rb)
        else:
            report_bytes = 0
        raw_wait_reason = _opt_str(entry, "wait_ended_reason", 120)
        raw_cancel_reason = _opt_str(entry, "cancel_reason", 200)
        sanitized.append(
            {
                "task_id": tid,
                "run_id": _opt_str(entry, "run_id", 32),
                "mode": mode,
                "state": state,
                "is_terminal": state in TERMINAL_TASK_STATES,
                "created_at": _opt_str(entry, "created_at", 32),
                "claimed_at": _opt_str(entry, "claimed_at", 32),
                "finished_at": _opt_str(entry, "finished_at", 32),
                "wait_ended_at": _opt_str(entry, "wait_ended_at", 32),
                "wait_ended_reason": sanitize_log_line(redact_secrets(raw_wait_reason), max_len=120, default="")
                if raw_wait_reason
                else "",
                "cancel_reason": sanitize_log_line(redact_secrets(raw_cancel_reason), max_len=200, default="")
                if raw_cancel_reason
                else "",
                "report_bytes": report_bytes,
                "read_only_snapshot": True,
            }
        )
        if len(sanitized) >= cap:
            break
    return sanitized


_DESIGN_TOKEN_PARENTS = frozenset({"designsystem", "design", "theme", "themes", "style", "styles"})
_DESIGN_TOKEN_STEMS = frozenset({
    "token", "tokens", "themetoken", "themetokens",
    "colortoken", "colortokens", "uitoken", "uitokens",
})
_DESIGN_TOKEN_SUFFIXES = frozenset({
    ".swift", ".ts", ".tsx", ".js", ".jsx", ".css", ".scss", ".less",
    ".json", ".kt", ".dart", ".xml",
})


def _is_design_token_source_file(resolved: Path) -> bool:
    name_low = resolved.name.lower()
    if re.fullmatch(r"design[-_]?tokens?\.[^.]+", name_low):
        return True
    stem_norm = re.sub(r"[-_]", "", resolved.stem.lower())
    if stem_norm not in _DESIGN_TOKEN_STEMS:
        return False
    if resolved.suffix.lower() not in _DESIGN_TOKEN_SUFFIXES:
        return False
    return any(re.sub(r"[-_]", "", part.lower()) in _DESIGN_TOKEN_PARENTS for part in resolved.parts[:-1])


def _is_sensitive_attachment_path(resolved: Path) -> bool:
    if is_protected_secret_file(resolved):
        return True
    for rel in _SENSITIVE_HOME_DIRS:
        sec_dir = (HOME_DIR / rel).resolve()
        if _is_within_dir(resolved, sec_dir):
            return True
    name_low = resolved.name.lower()
    if (
        name_low == ".env"
        or name_low.startswith(".env.")
        or name_low in {".mcp_secret", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}
        or name_low.startswith(("id_rsa.", "id_ed25519."))
        or resolved.suffix.lower() in _SENSITIVE_EXTS
    ):
        return True
    # 设计令牌文件（如 DesignTokens.swift、DesignSystem/Tokens.swift）是 UI 样式表，不是凭据
    if _is_design_token_source_file(resolved):
        scrubbed = re.sub(r"(?:design[-_]?)?tokens?", "", name_low)
    else:
        scrubbed = name_low
    if any(tok in scrubbed for tok in _SENSITIVE_NAME_TOKENS):
        return True
    return False


def validate_attachment_paths(raw_paths: list[str] | None, base_cwd: Path) -> list[str]:
    """Validate and resolve local attachment paths (images/PDF/text) safely within allowed roots."""
    if not raw_paths:
        return []
    if not isinstance(raw_paths, list):
        raise ValueError("attachments 必须是文件路径列表。")
    if len(raw_paths) > MAX_ATTACHMENTS:
        raise ValueError(f"单次任务最多附加 {MAX_ATTACHMENTS} 个文件（当前 {len(raw_paths)} 个）。")

    allowed_roots = _allowed_attachment_roots(base_cwd)
    resolved_list: list[str] = []
    seen: set[str] = set()
    for item in raw_paths:
        raw = str(item or "").strip()
        if not raw:
            continue
        if any(ch in raw for ch in ("\x00", "\r", "\n")):
            raise ValueError("附件路径包含非法控制字符。")
        p = Path(os.path.expanduser(raw))
        if not p.is_absolute():
            p = base_cwd / p
        try:
            resolved = p.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"附件文件不存在或无法访问：{raw} ({exc})") from exc
        if _is_sensitive_attachment_path(resolved):
            raise ValueError(f"安全拦截：禁止附加敏感密钥或凭据文件：{resolved}")
        if not any(_is_within_dir(resolved, root) for root in allowed_roots):
            raise ValueError(f"安全拦截：附件必须位于目标项目目录或系统临时目录内：{resolved}")
        try:
            st = resolved.stat()
        except OSError as exc:
            raise ValueError(f"无法读取附件元信息：{resolved} ({exc})") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"附件必须是常规文件：{resolved}")
        if st.st_size > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"附件超出 20 MiB 上限：{resolved.name} ({st.st_size / (1024 * 1024):.1f} MiB)"
            )
        ext = resolved.suffix.lower()
        if ext not in ALLOWED_ATTACHMENT_EXTS:
            raise ValueError(
                f"不支持的附件扩展名 {ext or '(无)'}，仅允许图片/PDF/纯文本文件。"
            )
        key = _norm_path_str(resolved)
        if key not in seen:
            seen.add(key)
            resolved_list.append(str(resolved))
    return resolved_list


def _prune_terminal_locked() -> bool:
    """Evict oldest terminal tasks until len(_TASK_ORDER) < MAX_TASKS. Returns False if full of active tasks."""
    while len(_TASK_ORDER) >= MAX_TASKS:
        evict_idx = -1
        for i, tid in enumerate(_TASK_ORDER):
            rec = _TASKS.get(tid)
            if rec is None or (rec.state in TERMINAL_TASK_STATES and not rec.finalizing):
                evict_idx = i
                break
        if evict_idx < 0:
            return False
        old_tid = _TASK_ORDER.pop(evict_idx)
        old_rec = _TASKS.pop(old_tid, None)
        if old_rec is not None:
            old_rec.done_event.set()
    return True


def create_task(
    *,
    mode: str = "verify-and-review",
    prompt: str = "",
    cwd: str = "",
    test_cmd: str = "",
    attachments: list[str] | None = None,
    account_id: str = "",
    mention: str = "Web AI Local MCP",
    initial_state: str = "pending",
    gate_context_factory: Callable[[Path], TaskGateContext | None] | None = None,
    control_request_token: str = "",
    run_id: str = "",
) -> dict[str, Any]:
    """Create and enqueue a new delegated task on the local task bus."""
    norm_mode = str(mode or "verify-and-review").strip().lower()
    if norm_mode not in VALID_MODES:
        raise ValueError(f"不支持的任务模式 {norm_mode!r}，可选：{', '.join(VALID_MODES)}。")

    norm_initial = str(initial_state or "pending").strip().lower()
    if norm_initial not in CLAIMABLE_TASK_STATES:
        raise ValueError(f"无效的初始状态：{norm_initial!r}")

    clean_account = str(account_id or "").strip()
    if clean_account and not _ACCOUNT_ID_RE.match(clean_account):
        raise ValueError(f"无效的账号 ID：{clean_account!r}（仅允许 1-32 位字母、数字、下划线或连字符）。")

    if not isinstance(control_request_token, str) or (control_request_token and not re.fullmatch(r"[0-9a-f]{32}", control_request_token)):
        raise ValueError("Invalid delegate control request token.")

    clean_prompt = redact_secrets(str(prompt or "").strip())
    if len(clean_prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise ValueError(f"任务说明超出 {MAX_PROMPT_BYTES // 1024} KiB 上限，请精简描述。")

    clean_test_cmd = redact_secrets(str(test_cmd or "").strip())
    if any(ch in clean_test_cmd for ch in ("\x00", "\r")):
        raise ValueError("test_cmd 包含非法控制字符。")

    raw_cwd = str(cwd or "").strip()
    if raw_cwd:
        if any(ch in raw_cwd for ch in ("\x00", "\r", "\n")):
            raise ValueError("cwd 包含非法控制字符。")
        cwd_path = Path(os.path.expanduser(raw_cwd))
        if not cwd_path.is_absolute():
            cwd_path = get_default_workspace() / cwd_path
        try:
            cwd_resolved = cwd_path.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"目标项目目录不存在或无法访问：{raw_cwd} ({exc})") from exc
        if not cwd_resolved.is_dir():
            raise ValueError(f"目标项目路径不是目录：{cwd_resolved}")
    else:
        cwd_resolved = get_default_workspace()

    validated_attachments = validate_attachment_paths(attachments, cwd_resolved)

    if not clean_prompt and not clean_test_cmd and not validated_attachments:
        raise ValueError("请至少提供 prompt、test_cmd 或 attachments 中的一项。")

    clean_mention = str(mention or "Web AI Local MCP").strip()[:64] or "Web AI Local MCP"

    # Internal caller only: record scope identity with the task, never through
    # its public dictionary. Failure to establish an optional Gate does not
    # reject an otherwise valid delegated task.
    gate_context = None
    if gate_context_factory is not None:
        try:
            gate_context = gate_context_factory(cwd_resolved)
        except (OSError, RuntimeError, ValueError):
            pass

    task_id = f"dt-{uuid.uuid4().hex[:8]}"
    clean_run_id = re.sub(r"[^A-Za-z0-9_-]", "", str(run_id or "").strip())[:32]
    now_mono = time.monotonic()
    rec = _TaskRecord(
        task_id=task_id,
        mode=norm_mode,
        cwd=str(cwd_resolved),
        prompt=clean_prompt,
        test_cmd=clean_test_cmd,
        attachments=validated_attachments,
        account_id=clean_account,
        mention=clean_mention,
        state=norm_initial,
        created_mono=now_mono,
        dispatched_mono=now_mono if norm_initial == "pending" else 0.0,
        last_poll_mono=now_mono,
        run_id=clean_run_id,
        gate_context=gate_context,
        control_request_token=control_request_token,
        lease_enabled=bool(control_request_token),
        activity_group_key=registered_delegate_group(get_default_workspace(), cwd_resolved, "未归属 · 网页委派"),
    )
    with _LOCK:
        if not _prune_terminal_locked():
            raise ValueError(
                f"委派任务队列已满（已有 {MAX_TASKS} 个进行中任务），请等待部分任务完成或取消后再派发。"
            )
        _TASKS[task_id] = rec
        _TASK_ORDER.append(task_id)
        out = rec.to_public_dict()
        snap = _prepare_snapshot_locked()
    _write_snapshot_best_effort(snap)
    return out


def mark_task_dispatched(task_id: str) -> dict[str, Any] | None:
    """Transition a 'dispatching' task to 'pending' once CDP dispatch completes (no-op if already claimed/terminal)."""
    tid = str(task_id or "").strip()
    snap: tuple[int, dict[str, Any]] | None = None
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None:
            return None
        if rec.state == "dispatching":
            rec.state = "pending"
            if rec.dispatched_mono <= 0.0:
                rec.dispatched_mono = time.monotonic()
            snap = _prepare_snapshot_locked()
        out = rec.to_public_dict()
    _write_snapshot_best_effort(snap)
    return out


def abort_undispatched_task(task_id: str, *, state: str, reason: str) -> dict[str, Any] | None:
    """Mark a failed CDP dispatch as cancelled/needs_human ONLY if not yet claimed/running/terminal."""
    tid = str(task_id or "").strip()
    target_state = str(state or "cancelled").strip().lower()
    if target_state not in ("cancelled", "needs_human"):
        target_state = "cancelled"
    clean_reason = redact_secrets(str(reason or "CDP 投递失败").strip())[:400]
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None:
            return None
        if rec.state not in CLAIMABLE_TASK_STATES:
            # Already claimed (running) or finished (terminal) — do NOT clobber!
            return rec.to_public_dict()
        if target_state == "needs_human":
            report_obj = {
                "task_id": tid,
                "status": "needs_human",
                "summary": clean_reason,
                "tests_passed": None,
                "blockers": [clean_reason],
                "mediums": [],
                "minors": [],
                "next_actions": ["请在桌面浏览器完成登录/验证后重新派发任务。"],
                "artifacts": [],
            }
            encoded = json.dumps(report_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            rec.state = "needs_human"
            rec.cancel_reason = clean_reason
            rec.report = report_obj
            rec.report_bytes = len(encoded)
        else:
            rec.state = "cancelled"
            rec.cancel_reason = clean_reason[:200]
        rec.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rec.done_event.set()
        out = rec.to_public_dict()
        snap = _prepare_snapshot_locked()
    _write_snapshot_best_effort(snap)
    return out


def claim_pending_task(task_id: str = "") -> dict[str, Any] | None:
    """Claim the next pending task (or a specific task_id) for execution by Gemini Web."""
    target_id = str(task_id or "").strip()
    with _LOCK:
        rec: _TaskRecord | None = None
        if target_id:
            rec = _TASKS.get(target_id)
            if rec is None:
                return None
            if rec.state not in CLAIMABLE_TASK_STATES:
                raise ValueError(f"任务 {target_id} 当前状态为 {rec.state}，不可重复领取。")
        else:
            for tid in _TASK_ORDER:
                cand = _TASKS.get(tid)
                if cand is not None and cand.state == "pending":
                    rec = cand
                    break
            if rec is None:
                return None

        rec.state = "running"
        rec.claimed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if rec.claimed_mono <= 0.0:
            rec.claimed_mono = time.monotonic()
        out = rec.to_public_dict()
        snap = _prepare_snapshot_locked()
    _write_snapshot_best_effort(snap)
    return out


def _normalize_string_list(items: Any, *, field_name: str) -> list[str]:
    if items is None:
        return []
    if isinstance(items, str):
        items = [items] if items.strip() else []
    if not isinstance(items, list):
        raise ValueError(f"{field_name} 必须是字符串数组。")
    out: list[str] = []
    for raw in items:
        s = redact_secrets(str(raw or "").strip())
        if s:
            out.append(s)
    return out


def observe_delegate_followup(task_id: str, *, initial: bool = False) -> None:
    """Count only confirmed headless follow-up sends; unknown for untracked callers."""
    with _LOCK:
        rec = _TASKS.get(task_id)
        if rec is None:
            return
        if initial:
            if rec.delegate_followups is None:
                rec.delegate_followups = 0
        else:
            rec.delegate_followups = (rec.delegate_followups or 0) + 1


def report_task_done(
    *,
    task_id: str,
    status: str,
    summary: str,
    tests_passed: bool | None = None,
    blockers: list[str] | None = None,
    mediums: list[str] | None = None,
    minors: list[str] | None = None,
    next_actions: list[str] | None = None,
    artifacts: list[str] | None = None,
    unchecked: list[str] | None = None,
    review_complete: bool | None = None,
) -> dict[str, Any]:
    """Validate, preserve, and record structured evidence, waking the local waiter."""
    tid = str(task_id or "").strip()
    if not tid:
        raise ValueError("task_id 不能为空。")

    norm_status = str(status or "").strip().lower()
    if norm_status not in VALID_REPORT_STATUSES:
        raise ValueError(
            f"无效的 status {norm_status!r}，必须为：{', '.join(VALID_REPORT_STATUSES)}。"
        )

    clean_summary = redact_secrets(str(summary or "").strip())
    if not clean_summary:
        raise ValueError("summary 不能为空。")

    if tests_passed is not None and not isinstance(tests_passed, bool):
        raise ValueError("tests_passed 必须为布尔值或省略。")

    if review_complete is not None and not isinstance(review_complete, bool):
        raise ValueError("review_complete 必须为布尔值或省略。")

    report_obj: dict[str, Any] = {
        "task_id": tid,
        "status": norm_status,
        "summary": clean_summary,
        "tests_passed": tests_passed,
        "blockers": _normalize_string_list(blockers, field_name="blockers"),
        "mediums": _normalize_string_list(mediums, field_name="mediums"),
        "minors": _normalize_string_list(minors, field_name="minors"),
        "next_actions": _normalize_string_list(next_actions, field_name="next_actions"),
        "artifacts": _normalize_string_list(artifacts, field_name="artifacts"),
        "unchecked": _normalize_string_list(unchecked, field_name="unchecked"),
    }

    if report_obj["unchecked"] or review_complete is False:
        report_obj["review_complete"] = False
    if norm_status == "passed" and (report_obj["blockers"] or tests_passed is False or report_obj.get("review_complete") is False):
        report_obj["status"] = "failed"
    report_obj = bound_report(report_obj)

    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None:
            raise KeyError(f"未找到任务：{tid}")
        if rec.state in TERMINAL_TASK_STATES:
            raise ValueError(f"任务 {tid} 已处于终态（{rec.state}），不可重复回传或覆写报告。")
        if rec.finalizing:
            raise ValueError(f"任务 {tid} 正在落盘终态报告，不可重复回传。")
        if rec.test_cmd and tests_passed is not True:
            report_obj["review_complete"] = False
            if report_obj["status"] == "passed":
                report_obj["status"] = "failed"
            report_obj.setdefault("unchecked", []).append("Requested test outcome was not verified as passed.")
            report_obj = bound_report(report_obj)
        rec.finalizing = True
        orig_rec = rec

    try:
        persisted_obj = persist_report(report_obj)
    except Exception:
        with _LOCK:
            rec = _TASKS.get(tid)
            if rec is orig_rec:
                rec.finalizing = False
        raise

    report_bytes = len(json.dumps(persisted_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    snap: tuple[int, dict[str, Any]] | None = None
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is not orig_rec:
            orig_rec.finalizing = False
            return orig_rec.to_public_dict()
        rec.finalizing = False
        if rec.state in TERMINAL_TASK_STATES:
            return rec.to_public_dict()
        rec.state = persisted_obj["status"]
        rec.report = persisted_obj
        rec.report_bytes = report_bytes
        rec.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rec.done_event.set()
        out = rec.to_public_dict()
        snap = _prepare_snapshot_locked()
    _write_snapshot_best_effort(snap)
    return out


def cancel_task(task_id: str, reason: str = "cancelled by caller") -> dict[str, Any] | None:
    """Cancel a pending/dispatching/running task and wake up waiters."""
    tid = str(task_id or "").strip()
    clean_reason = redact_secrets(str(reason or "cancelled by caller").strip())[:200]
    snap: tuple[int, dict[str, Any]] | None = None
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None:
            return None
        if rec.state not in TERMINAL_TASK_STATES:
            rec.state = "cancelled"
            rec.cancel_reason = clean_reason
            rec.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            rec.done_event.set()
            snap = _prepare_snapshot_locked()
        out = rec.to_public_dict()
    _write_snapshot_best_effort(snap)
    return out


def mark_task_needs_human(task_id: str, reason: str) -> dict[str, Any] | None:
    """Mark a task as needs_human (e.g. login/CAPTCHA gate during CDP dispatch)."""
    tid = str(task_id or "").strip()
    clean_reason = redact_secrets(str(reason or "需要人工介入").strip())[:400]
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None:
            return None
        if rec.state not in TERMINAL_TASK_STATES:
            report_obj = {
                "task_id": tid,
                "status": "needs_human",
                "summary": clean_reason,
                "tests_passed": None,
                "blockers": [clean_reason],
                "mediums": [],
                "minors": [],
                "next_actions": ["请在桌面浏览器完成登录/验证后重新派发任务。"],
                "artifacts": [],
            }
            encoded = json.dumps(report_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            rec.state = "needs_human"
            rec.cancel_reason = clean_reason
            rec.report = report_obj
            rec.report_bytes = len(encoded)
            rec.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            rec.done_event.set()
            snap = _prepare_snapshot_locked()
        else:
            snap = None
        out = rec.to_public_dict()
    _write_snapshot_best_effort(snap)
    return out


def get_task_activity_group(task_id: str) -> str:
    """Frozen at registration; never infer an old task under a changed workspace."""
    tid = str(task_id or "").strip()
    with _LOCK:
        rec = _TASKS.get(tid)
        return rec.activity_group_key if rec is not None else "未归属 · 网页委派"


def get_task_gate_context(task_id: str) -> TaskGateContext | None:
    """Internal-only immutable metadata, under the task registry's own lock."""
    tid = str(task_id or "").strip()
    with _LOCK:
        rec = _TASKS.get(tid)
        return rec.gate_context if rec is not None else None


def get_task(task_id: str) -> dict[str, Any] | None:
    tid = str(task_id or "").strip()
    with _LOCK:
        rec = _TASKS.get(tid)
        return rec.to_public_dict() if rec is not None else None


def list_tasks(limit: int = 20) -> list[dict[str, Any]]:
    cap = max(1, min(int(limit or 20), MAX_TASKS))
    with _LOCK:
        ids = list(reversed(_TASK_ORDER))[:cap]
        return [_TASKS[tid].to_public_dict() for tid in ids if tid in _TASKS]


def wait_for_task(task_id: str, timeout: float = 25.0) -> dict[str, Any] | None:
    """Block until task reaches a terminal state or timeout expires (0 CPU busy-wait)."""
    tid = str(task_id or "").strip()
    wait_sec = max(0.0, min(float(timeout), 60.0))
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None:
            return None
        rec.last_poll_mono = time.monotonic()
        if rec.state in TERMINAL_TASK_STATES or wait_sec == 0.0:
            return rec.to_public_dict()
        rec.active_waiters += 1
        ev = rec.done_event

    try:
        ev.wait(timeout=wait_sec)
    finally:
        with _LOCK:
            rec = _TASKS.get(tid)
            if rec is not None:
                rec.active_waiters = max(0, rec.active_waiters - 1)
                rec.last_poll_mono = time.monotonic()
    with _LOCK:
        rec = _TASKS.get(tid)
        return rec.to_public_dict() if rec is not None else None


def get_control_task(task_id: str, timeout: float = 0.0, *, expected_token: str) -> dict[str, Any] | None:
    """Authenticated control-plane snapshot only; never expose a token in the public task.

    Compare the supplied opaque token and capture the task under the same registry
    lock, including after a long wait. A reused short ID is not the same request.
    Old control callers continue using get_task/wait_for_task and see no token.
    """
    if not isinstance(expected_token, str) or not re.fullmatch(r"[0-9a-f]{32}", expected_token):
        return None
    tid = str(task_id or "").strip()
    wait_sec = max(0.0, min(float(timeout), 60.0))
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None or not constant_time_equal(rec.control_request_token, expected_token):
            return None
        rec.last_poll_mono = time.monotonic()
        if rec.state in TERMINAL_TASK_STATES or wait_sec == 0.0:
            return {"task": rec.to_public_dict(), "control_request_token": rec.control_request_token}
        rec.active_waiters += 1
        ev = rec.done_event
    try:
        ev.wait(timeout=wait_sec)
    finally:
        with _LOCK:
            rec = _TASKS.get(tid)
            if rec is not None and constant_time_equal(rec.control_request_token, expected_token):
                rec.active_waiters = max(0, rec.active_waiters - 1)
                rec.last_poll_mono = time.monotonic()
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None or not constant_time_equal(rec.control_request_token, expected_token):
            return None
        return {"task": rec.to_public_dict(), "control_request_token": rec.control_request_token}


def record_wait_ended(
    task_id: str,
    *,
    expected_token: str,
    reason: str = "timeout",
) -> tuple[dict[str, Any] | None, bool]:
    """Record that the originating caller stopped waiting (e.g. timeout/interrupted).

    Requires the exact 32-hex control_request_token so a caller can never annotate
    a reused short ID or restarted bus. Non-destructive: keeps rec.state intact so
    a late report_task_done from the browser can still land cleanly.
    Returns (public_task_dict | None, newly_recorded).
    """
    if not isinstance(expected_token, str) or not re.fullmatch(r"[0-9a-f]{32}", expected_token):
        return None, False
    tid = str(task_id or "").strip()
    clean_reason = sanitize_log_line(reason, max_len=120, default="timeout")
    with _LOCK:
        rec = _TASKS.get(tid)
        if rec is None or not constant_time_equal(rec.control_request_token, expected_token):
            return None, False
        if rec.state in TERMINAL_TASK_STATES:
            return rec.to_public_dict(), False
        if rec.wait_ended_at:
            return rec.to_public_dict(), False
        rec.wait_ended_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rec.wait_ended_reason = clean_reason
        out = rec.to_public_dict()
        snap = _prepare_snapshot_locked()
    _write_snapshot_best_effort(snap)
    return out, True


def summarize_tasks(stale_after_sec: float = 1800.0) -> dict[str, int]:
    """Return zero-PII aggregate task counts for health checks and patrol monitors."""
    now = time.time()
    threshold = max(60.0, float(stale_after_sec))
    counts = {
        "total": 0,
        "active": 0,
        "unclaimed_active": 0,
        "running_active": 0,
        "wait_ended": 0,
        "stale_active": 0,
        "terminal": 0,
    }
    with _LOCK:
        counts["total"] = len(_TASKS)
        for rec in _TASKS.values():
            if rec.state in TERMINAL_TASK_STATES:
                counts["terminal"] += 1
            elif rec.wait_ended_at:
                counts["wait_ended"] += 1
            else:
                counts["active"] += 1
                if rec.state == "running":
                    counts["running_active"] += 1
                else:
                    counts["unclaimed_active"] += 1
                if (now - rec.created_ts) >= threshold:
                    counts["stale_active"] += 1
    return counts


def sweep_timed_out_tasks(
    *,
    schedule_to_start_s: float = 240.0,
    start_to_close_s: float = 2700.0,
) -> list[dict[str, Any]]:
    """Layered Temporal-style timeout sweep using monotonic clocks.

    - Never touches 'dispatching' (bounded by CDP dispatch RPC timeout) or terminal tasks.
    - Schedule-To-Start ('pending' unclaimed >= schedule_to_start_s): emits a one-shot
      'schedule_to_start_stalled' alert without clobbering an active waiter.
    - Start-To-Close ('pending'/'running' elapsed >= start_to_close_s): transitions
      to 'cancelled' (cancel_reason='start_to_close_timeout') and wakes waiters.
    """
    now_mono = time.monotonic()
    s2s = max(10.0, float(schedule_to_start_s))
    s2c = max(60.0, float(start_to_close_s))
    events: list[dict[str, Any]] = []
    with _LOCK:
        for rec in _TASKS.values():
            if rec.state in TERMINAL_TASK_STATES or rec.state == "dispatching" or rec.finalizing:
                continue
            if rec.state == "pending":
                base_mono = rec.dispatched_mono if rec.dispatched_mono > 0.0 else rec.created_mono
                elapsed = max(0.0, now_mono - base_mono)
                if elapsed >= s2c:
                    rec.state = "cancelled"
                    rec.cancel_reason = "start_to_close_timeout"
                    rec.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    rec.done_event.set()
                    events.append(
                        {
                            "kind": "start_to_close_timeout",
                            "elapsed_sec": round(elapsed, 1),
                            "task": rec.to_public_dict(),
                            "activity_group_key": rec.activity_group_key,
                        }
                    )
                elif elapsed >= s2s and not rec.schedule_timeout_warned:
                    rec.schedule_timeout_warned = True
                    events.append(
                        {
                            "kind": "schedule_to_start_stalled",
                            "elapsed_sec": round(elapsed, 1),
                            "task": rec.to_public_dict(),
                            "activity_group_key": rec.activity_group_key,
                        }
                    )
            elif rec.state == "running":
                base_mono = rec.claimed_mono if rec.claimed_mono > 0.0 else rec.created_mono
                elapsed = max(0.0, now_mono - base_mono)
                if elapsed >= s2c:
                    rec.state = "cancelled"
                    rec.cancel_reason = "start_to_close_timeout"
                    rec.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    rec.done_event.set()
                    events.append(
                        {
                            "kind": "start_to_close_timeout",
                            "elapsed_sec": round(elapsed, 1),
                            "task": rec.to_public_dict(),
                            "activity_group_key": rec.activity_group_key,
                        }
                    )
        snap = _prepare_snapshot_locked() if any(e["kind"] == "start_to_close_timeout" for e in events) else None
    _write_snapshot_best_effort(snap)
    return events


def reconcile_orphaned_tasks(*, lease_grace_s: float = 240.0) -> list[dict[str, Any]]:
    """Reconcile token-bound tasks whose caller stopped polling (e.g. kill -9 or post-wait-ended).

    Guardrails:
    - active_waiters > 0 is an absolute veto (caller is live inside wait_for_task/get_control_task).
    - Legacy callers without control_request_token (lease_enabled=False) are never touched.
    - 'dispatching' and terminal states are never touched.
    - Uses monotonic time so macOS sleep jumps never cause false lease expiry.
    """
    now_mono = time.monotonic()
    grace = max(30.0, float(lease_grace_s))
    reconciled: list[dict[str, Any]] = []
    with _LOCK:
        for rec in _TASKS.values():
            if rec.state in TERMINAL_TASK_STATES or rec.state == "dispatching" or rec.finalizing:
                continue
            if not rec.lease_enabled or rec.active_waiters > 0:
                continue
            base_mono = rec.last_poll_mono if rec.last_poll_mono > 0.0 else rec.created_mono
            idle_s = max(0.0, now_mono - base_mono)
            if idle_s < grace:
                continue
            already_wait_ended = bool(rec.wait_ended_at)
            rec.state = "cancelled"
            rec.cancel_reason = "wait_ended_reconciled" if already_wait_ended else "caller_lease_expired"
            rec.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            rec.done_event.set()
            reconciled.append(
                {
                    "kind": "caller_lease_expired",
                    "idle_sec": round(idle_s, 1),
                    "already_reported_wait_ended": already_wait_ended,
                    "task": rec.to_public_dict(),
                    "activity_group_key": rec.activity_group_key,
                }
            )
        snap = _prepare_snapshot_locked() if reconciled else None
    _write_snapshot_best_effort(snap)
    return reconciled


def clear_all_tasks_for_testing() -> None:
    """Reset in-memory task bus state (for unit tests only); snapshot generation remains monotonic."""
    with _LOCK:
        for rec in _TASKS.values():
            rec.done_event.set()
        _TASKS.clear()
        _TASK_ORDER.clear()


def format_task_for_agent(task: dict[str, Any]) -> str:
    """Render a claimed task as concise, actionable instructions for Gemini Web."""
    mode = task["mode"]
    lines = [
        f"# 委派任务 `{task['task_id']}`（模式：{mode}）",
        f"- 项目目录：`{task['cwd']}`",
        f"- 当前状态：`{task['state']}`",
    ]
    if task.get("test_cmd"):
        lines.append(f"- 测试/验证命令：`{task['test_cmd']}`")
    if task.get("attachments"):
        lines.append(
            f"- 已随对话附带视觉/文档附件（{len(task['attachments'])} 个，若需用本机工具或脚本抽检，请直接读取下方精确路径，无需搜索文件位置）："
        )
        for p in task["attachments"]:
            lines.append(f"  - `{Path(p).name}` -> `{p}`")
    if task.get("prompt"):
        lines.append("")
        lines.append("## 任务说明")
        lines.append(task["prompt"])

    lines.append("")
    lines.append("## 执行要求")
    if mode == "verify":
        lines.append("1. 在项目目录下运行测试/验证命令并核对结果；若失败，精准定位根因。")
    elif mode == "review":
        lines.append("1. 读取当前 `git diff` / 变更文件并结合本机工具做严格只读审查，按 Blocker / Medium / Minor 归类问题。")
    elif mode == "verify-and-review":
        if task.get("test_cmd"):
            lines.append("1. 在项目目录下运行测试/验证命令确认是否全部通过。")
        else:
            lines.append("1. 本地测试已在派发前执行完毕（详见任务说明中的退出码与日志路径/尾部），无需重跑全量测试，直接核对测试结果。")
        lines.append("2. 获取当前 `git diff` / 变更文件并结合本机工具做严格只读代码审查，汇总 Blocker / Medium / Minor 清单。")
    elif mode == "visual-acceptance":
        lines.append("1. 直接审视本轮对话附带的截图/PDF 视觉效果（布局、对比度、截断、报错或交互缺陷），并按需对照源码定位问题。")
    else:
        lines.append("1. 严格按上方任务说明完成检查或操作。")

    next_idx = 3 if mode == "verify-and-review" else 2
    lines.append(
        f"{next_idx}. 完成后**必须**调用 `report_task_done(task_id={task['task_id']!r}, status='passed'|'failed'|'needs_human', "
        "summary='...', tests_passed=True/False/None, blockers=[...], mediums=[...], minors=[...], next_actions=[...], unchecked=[...], review_complete=True/False)`。"
    )
    lines.append(
        f"{next_idx + 1}. 请报告所有已发现的问题和未查项（unchecked），直指文件路径与行号；本机 UTF-8 JSON 安全边界为 {MAX_REPORT_BYTES} 字节，超过时明确标记未完成，绝不因精简而省略问题。报告会保存在本机，调用方可以按 report_id 读取。"
    )
    lines.append(
        f"{next_idx + 2}. 若本轮因对话工具调用次数上限或上下文过长尚未完成全部核查，请**不要**提前调用 `report_task_done` 放行，可在回复末尾单独一行输出 `[NEED_MCP_RESUME]`，本机守护会自动发送下一轮续接直到你核查完毕并回传报告。"
    )
    return "\n".join(lines)
