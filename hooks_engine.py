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
import stat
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
    syn = run_post_edit_syntax_check(target, content)
    if syn:
        parts.append(syn)
    rule_hint = match_path_scoped_rules(target, session_id)
    if rule_hint:
        parts.append(rule_hint)
    return "".join(parts)
