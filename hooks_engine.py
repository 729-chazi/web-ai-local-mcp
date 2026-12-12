"""Zero-noise deterministic PostToolUse hooks and deduplicated path-scoped rules.

Strict Zero-Bloat Contract:
- Syntax checks (.py via ast.parse, .json via json.loads) run in-process in <1ms and emit
  literally "" (0 bytes, 0 tokens) when valid. Only real syntax errors produce a 1-line warning.
- Path-scoped rules (.mcp-rules.json in project root) fire AT MOST ONCE per (session_id, rule_id),
  redact secrets BEFORE truncating to <= 300 chars per rule, cap combined output at 600 chars,
  and emit "" (0 bytes) when no rule matches or already fired.
"""

from __future__ import annotations

import ast
from collections import OrderedDict
import fnmatch
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
from typing import Any

from secrets_guard import redact_secrets

_MAX_SYNTAX_CHECK_CHARS = 1 * 1024 * 1024  # 1M chars cap
_MAX_RULES_FILE_BYTES = 128 * 1024         # 128 KB cap
_MAX_RULE_NOTE_CHARS = 300
_MAX_GLOB_CHARS = 256
_MAX_COMBINED_HINT_CHARS = 600
_MAX_RULES_PER_FILE = 50
_MAX_FIRED_SESSIONS = 100
_NODE_CHECK_TIMEOUT_S = 5.0
_CUSTOM_VERIFY_TIMEOUT_S = 15.0

_UI_SUFFIXES = {".swift", ".html", ".htm", ".css", ".scss", ".tsx", ".jsx", ".vue"}
_GIT_STAGE_RE = re.compile(
    r"(?:^|\s|&&|\|\||;)git\s+(?:(?:-[Cc]\s+\S+|--(?:git-dir|work-tree|namespace|super-prefix|exec-path|config-env)(?:=\S+|\s+\S+)|--?[A-Za-z0-9-]+(?:=\S+)?)\s+)*(?:add|commit|status|diff)\b"
)
_ACTION_FIRED_LOCK = threading.Lock()
_ACTION_FIRED: OrderedDict[str, set[str]] = OrderedDict()

_RULES_CACHE_LOCK = threading.Lock()
_RULES_CACHE: dict[str, tuple[tuple[int, int, int, int], list[dict[str, str]]]] = {}

_FIRED_LOCK = threading.Lock()
_FIRED_RULES: OrderedDict[str, set[str]] = OrderedDict()


def run_post_edit_syntax_check(target: Path, content: str) -> str:
    """In-process deterministic syntax check for .py and .json files. Returns '' when valid."""
    if not content or len(content) > _MAX_SYNTAX_CHECK_CHARS:
        return ""
    suffix = target.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(content, filename=str(target))
            return ""
        except SyntaxError as exc:
            line_info = f":{exc.lineno}" if exc.lineno else ""
            msg = (exc.msg or str(exc)).strip()
            return f"\n[语法检查失败] {target.name}{line_info}: {msg}"
        except (ValueError, RecursionError, MemoryError):
            return ""
    if suffix == ".json":
        try:
            json.loads(content)
            return ""
        except json.JSONDecodeError as exc:
            return f"\n[JSON 语法错误] {target.name}:{exc.lineno}:{exc.colno}: {exc.msg}"
        except (ValueError, RecursionError, MemoryError):
            return ""
    return ""


def _find_rules_file(target: Path) -> tuple[Path, Path] | None:
    """Walk up from target.parent to find nearest .mcp-rules.json owned by current UID (stopping at .git or root)."""
    cur = target.parent
    try:
        cur = cur.resolve()
    except OSError:
        pass
    my_uid = os.getuid() if hasattr(os, "getuid") else None
    for _ in range(12):
        candidate = cur / ".mcp-rules.json"
        try:
            st = candidate.lstat()
            if stat.S_ISREG(st.st_mode) and (my_uid is None or st.st_uid == my_uid):
                return cur, candidate
        except OSError:
            pass
        if (cur / ".git").exists():
            return None
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _load_rules_cached(rules_file: Path) -> list[dict[str, str]]:
    """Load and cache .mcp-rules.json safely (no symlinks, regular file, size cap, single-close fd)."""
    key = str(rules_file)
    try:
        parent_dir = str(rules_file.parent)
        file_name = rules_file.name
        dir_fd = os.open(parent_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(file_name, open_flags, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_RULES_FILE_BYTES:
                    return []
                cache_key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
                with _RULES_CACHE_LOCK:
                    cached = _RULES_CACHE.get(key)
                    if cached and cached[0] == cache_key:
                        return cached[1]
                f = os.fdopen(fd, "rb")
                fd = -1  # ownership transferred before entering context manager
                with f:
                    raw = f.read(_MAX_RULES_FILE_BYTES + 1)
                if len(raw) > _MAX_RULES_FILE_BYTES:
                    return []
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(dir_fd)
    except OSError:
        return []

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return []

    raw_rules = parsed.get("rules") if isinstance(parsed, dict) else None
    if not isinstance(raw_rules, list):
        return []

    cleaned: list[dict[str, str]] = []
    for idx, item in enumerate(raw_rules[:_MAX_RULES_PER_FILE]):
        if not isinstance(item, dict):
            continue
        glob_pat = str(item.get("glob") or "").strip()
        raw_note = " ".join(str(item.get("note") or "").strip().split())
        if not glob_pat or len(glob_pat) > _MAX_GLOB_CHARS or not raw_note:
            continue
        rid = str(item.get("id") or f"rule-{idx + 1}").strip()[:64]
        # Redact secrets BEFORE truncating so partial tokens cannot leak
        safe_note = redact_secrets(raw_note)
        if len(safe_note) > _MAX_RULE_NOTE_CHARS:
            safe_note = safe_note[: _MAX_RULE_NOTE_CHARS - 3] + "..."
        cleaned.append({"id": rid, "glob": glob_pat, "note": safe_note})

    with _RULES_CACHE_LOCK:
        _RULES_CACHE[key] = (cache_key, cleaned)
        if len(_RULES_CACHE) > 64:
            _RULES_CACHE.pop(next(iter(_RULES_CACHE)))
    return cleaned


def match_path_scoped_rules(target: Path, session_id: str) -> str:
    """Match target against nearest .mcp-rules.json; each rule fires at most once per session."""
    found = _find_rules_file(target)
    if found is None:
        return ""
    root_dir, rules_file = found
    rules = _load_rules_cached(rules_file)
    if not rules:
        return ""

    try:
        rel_path = target.resolve().relative_to(root_dir).as_posix()
    except (ValueError, OSError):
        rel_path = target.name

    sid = (session_id or "default").strip() or "default"
    matched_notes: list[str] = []
    with _FIRED_LOCK:
        fired = _FIRED_RULES.get(sid)
        if fired is None:
            fired = set()
            _FIRED_RULES[sid] = fired
            while len(_FIRED_RULES) > _MAX_FIRED_SESSIONS:
                _FIRED_RULES.popitem(last=False)
        else:
            _FIRED_RULES.move_to_end(sid)

        for rule in rules:
            rule_key = f"{rules_file}::{rule['id']}"
            if rule_key in fired:
                continue
            pat = rule["glob"]
            if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(target.name, pat):
                fired.add(rule_key)
                matched_notes.append(f"[{rule['id']}] {rule['note']}")

    if not matched_notes:
        return ""
    joined = " | ".join(matched_notes)
    if len(joined) > _MAX_COMBINED_HINT_CHARS:
        joined = joined[: _MAX_COMBINED_HINT_CHARS - 3] + "..."
    return "\n[路径规则提示（本会话仅提醒一次）] " + joined


def run_post_edit_hooks(target: Path, content: str, session_id: str) -> str:
    """Combined zero-noise PostToolUse hook: deterministic syntax check + deduplicated path rules."""
    parts: list[str] = []
    if not is_syntax_gate_enabled():
        syn = run_post_edit_syntax_check(target, content)
        if syn:
            parts.append(syn)
    rule_hint = match_path_scoped_rules(target, session_id)
    if rule_hint:
        parts.append(rule_hint)
    action_hint = match_action_rules("edit", str(target), session_id)
    if action_hint:
        parts.append(action_hint)
    return "".join(parts)


def is_syntax_gate_enabled() -> bool:
    raw = str(os.environ.get("MCP_SYNTAX_GATE", "1") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _run_node_syntax_check(target: Path, content: str) -> str:
    node_bin = shutil.which("node")
    if not node_bin:
        return ""
    suffix = target.suffix.lower() if target.suffix.lower() in {".js", ".mjs", ".cjs"} else ".mjs"
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=suffix,
            prefix="mcp_syntax_",
            delete=False,
        ) as tf:
            tf.write(content)
            tmp_path = tf.name
        proc = subprocess.run(
            [node_bin, "--check", tmp_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NODE_CHECK_TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0:
            err_lines = [ln.strip() for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
            first_err = redact_secrets(" | ".join(err_lines[:3]))[:280]
            return f"[JS 语法校验失败 · 已拒写] {target.name}: {first_err or 'node --check 返回非零退出码'}"
        return ""
    except (OSError, subprocess.TimeoutExpired):
        return ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _run_custom_auto_verify_cmd(target: Path, content: str) -> str:
    template = str(os.environ.get("MCP_AUTO_VERIFY_CMD", "") or "").strip()
    if not template:
        return ""
    try:
        raw_argv = shlex.split(template)
    except ValueError:
        return ""
    if not raw_argv:
        return ""

    suffix = target.suffix or ".tmp"
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=suffix,
            prefix="mcp_verify_",
            delete=False,
        ) as tf:
            tf.write(content)
            tmp_path = tf.name

        argv = [arg.replace("{file}", tmp_path) for arg in raw_argv]
        if not any("{file}" in arg for arg in raw_argv):
            argv.append(tmp_path)

        cwd = str(target.parent) if target.parent.is_dir() else None
        proc = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_CUSTOM_VERIFY_TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0:
            err_lines = [ln.strip() for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
            snippet = redact_secrets(" | ".join(err_lines[:4]))[:300]
            return f"[自定义校验失败 · 已拒写] {target.name}: {snippet or f'exit {proc.returncode}'}"
        return ""
    except subprocess.TimeoutExpired:
        return f"[自定义校验失败 · 已拒写] {target.name}: 校验命令超时（>{int(_CUSTOM_VERIFY_TIMEOUT_S)}s）"
    except OSError as exc:
        return f"[自定义校验失败 · 已拒写] {target.name}: 无法执行校验命令（{redact_secrets(str(exc))[:160]}）"
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def run_pre_write_syntax_gate(target: Path, content: str) -> tuple[bool, str]:
    """落盘前毫秒级语法硬校验（.py/.json/.js/.mjs + MCP_AUTO_VERIFY_CMD）。返回 (ok, error_msg)。"""
    if not is_syntax_gate_enabled():
        return True, ""
    if len(content) > _MAX_SYNTAX_CHECK_CHARS:
        return True, ""

    suffix = target.suffix.lower()
    if suffix == ".py" and content:
        try:
            compile(content, str(target), "exec")
        except SyntaxError as exc:
            line_info = f":{exc.lineno}" if exc.lineno else ""
            msg = redact_secrets((exc.msg or str(exc)).strip())
            return False, f"[Python 语法校验失败 · 已拒写] {target.name}{line_info}: {msg}"
        except ValueError as exc:
            msg = redact_secrets(str(exc).strip())
            return False, f"[Python 语法校验失败 · 已拒写] {target.name}: {msg}"
        except (RecursionError, MemoryError):
            pass
    elif suffix == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return False, f"[JSON 语法校验失败 · 已拒写] {target.name}:{exc.lineno}:{exc.colno}: {exc.msg}"
        except (ValueError, RecursionError, MemoryError):
            pass
    elif suffix in {".js", ".mjs", ".cjs"} and content:
        js_err = _run_node_syntax_check(target, content)
        if js_err:
            return False, js_err

    custom_err = _run_custom_auto_verify_cmd(target, content)
    if custom_err:
        return False, custom_err

    return True, ""


def reset_action_rule_reminders(session_id: str | None = None) -> None:
    with _ACTION_FIRED_LOCK:
        if session_id is None:
            _ACTION_FIRED.clear()
        else:
            sid = (session_id or "default").strip() or "default"
            _ACTION_FIRED.pop(sid, None)


def match_action_rules(action_kind: str, target_or_cmd: str, session_id: str) -> str:
    """按动作即时注入最相关的 1-2 条铁律（每会话每类动作至多提醒一次，零长文噪音）。"""
    kind = str(action_kind or "").strip().lower()
    raw = str(target_or_cmd or "").strip()
    if not raw:
        return ""

    rule_id = ""
    note = ""
    if kind == "edit":
        suffix = Path(raw).suffix.lower()
        name_lower = Path(raw).name.lower()
        if suffix in _UI_SUFFIXES:
            rule_id = "action:ui-visual-check"
            note = "改完界面或样式代码后，务必通过模拟器/浏览器截图做视觉验收（含深浅色与排版截断检查）。"
        elif name_lower.startswith(".env") or name_lower in {"readme.md", "readme.zh-cn.md", "changelog.md"}:
            rule_id = "action:public-privacy"
            note = "编辑公开文档或配置模板时，确认无真实密钥、无私有工具名与私有端口。"
    elif kind == "command":
        if _GIT_STAGE_RE.search(raw):
            rule_id = "action:git-explicit-commit"
            note = "准备提交时严禁 git add -A / git add .，必须显式列出单文件路径，并确保单测通过且完成独立只读审查。"

    if not rule_id:
        return ""

    sid = (session_id or "default").strip() or "default"
    with _ACTION_FIRED_LOCK:
        fired = _ACTION_FIRED.get(sid)
        if fired is None:
            fired = set()
            _ACTION_FIRED[sid] = fired
            while len(_ACTION_FIRED) > _MAX_FIRED_SESSIONS:
                _ACTION_FIRED.popitem(last=False)
        else:
            _ACTION_FIRED.move_to_end(sid)
        if rule_id in fired:
            return ""
        fired.add(rule_id)

    return f"\n[即时规则提醒] {note}"

