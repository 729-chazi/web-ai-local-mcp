"""同源调用雷达与历史踩坑提醒：在符号读取或编辑后附带最多 5 条跨文件调用点与相关记忆。"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from typing import Iterable

from code_graph import query_codegraph_callers
from project_memory import discover_project_memories, resolve_project_root
from secrets_guard import redact_secrets

_MAX_CALLSITES = 5
_MAX_MEMORIES = 2
_GREP_TIMEOUT_S = 1.5
_MAX_LINE_SNIPPET = 100
_SYMBOL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{2,80}$")
_DIFF_SYMBOL_RE = re.compile(
    r"^[+-]\s*(?:(?:export\s+(?:default\s+)?|public\s+|private\s+|protected\s+|internal\s+|fileprivate\s+|open\s+|static\s+|final\s+|abstract\s+|override\s+|declare\s+|mutating\s+)*(?:async\s+def|def|class|func|struct|enum|protocol|actor|async\s+function|function|const|let|var|type|interface))\s+([A-Za-z_][A-Za-z0-9_]{2,80})\b"
)
_IGNORE_SYMBOLS = {
    "__init__",
    "__str__",
    "__repr__",
    "setUp",
    "tearDown",
    "main",
    "init",
    "body",
    "data",
    "self",
    "result",
    "value",
    "item",
    "items",
    "config",
    "options",
}
_SKIP_PATH_PARTS = {
    "node_modules",
    ".git",
    ".build",
    "dist",
    "build",
    "__pycache__",
    ".venv",
    "venv",
}


def is_sibling_radar_enabled() -> bool:
    raw = str(os.environ.get("MCP_SIBLING_RADAR", "1") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def extract_changed_symbols_from_diff(diff_lines: Iterable[str], limit: int = 3) -> list[str]:
    """从 unified diff 行中提取发生定义/签名变更的函数、类、枚举或常量名。"""
    found: list[str] = []
    seen: set[str] = set()
    for ln in diff_lines:
        if ln.startswith("+++") or ln.startswith("---"):
            continue
        m = _DIFF_SYMBOL_RE.match(ln)
        if not m:
            continue
        sym = m.group(1)
        if sym in _IGNORE_SYMBOLS or sym in seen:
            continue
        seen.add(sym)
        found.append(sym)
        if len(found) >= limit:
            break
    return found


def _find_git_root(target: Path) -> Path | None:
    cur = target if target.is_dir() else target.parent
    try:
        cur = cur.resolve()
    except OSError:
        pass
    for _ in range(15):
        if (cur / ".git").exists():
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _normalize_symbol_token(raw: str) -> str:
    """将 MyClass.method 归一化为可检索的最具区分度标识符。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "." in s:
        s = s.rsplit(".", 1)[-1].strip()
    if s in _IGNORE_SYMBOLS:
        return ""
    if not _SYMBOL_IDENT_RE.match(s):
        return ""
    return s


def _git_grep_callsites(repo_root: Path, target: Path, symbols: list[str], max_refs: int) -> list[str]:
    try:
        target_rel = target.resolve().relative_to(repo_root.resolve()).as_posix()
    except (ValueError, OSError):
        target_rel = target.name

    hits: list[str] = []
    seen_keys: set[str] = set()
    for sym in symbols:
        if len(hits) >= max_refs:
            break
        try:
            proc = subprocess.run(
                ["git", "grep", "-n", "-w", "-F", "--", sym],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_GREP_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode not in (0, 1):
            continue
        for raw_line in proc.stdout.splitlines():
            if len(hits) >= max_refs:
                break
            parts = raw_line.split(":", 2)
            if len(parts) < 3:
                continue
            rel_file, line_no, snippet = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if not rel_file or os.path.normcase(rel_file) == os.path.normcase(target_rel):
                continue
            if any(part in _SKIP_PATH_PARTS for part in Path(rel_file).parts):
                continue
            dedup_key = f"{rel_file}:{line_no}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            clean_snip = redact_secrets(" ".join(snippet.split()))
            if len(clean_snip) > _MAX_LINE_SNIPPET:
                clean_snip = clean_snip[: _MAX_LINE_SNIPPET - 3] + "..."
            hits.append(f"{rel_file}:{line_no} ({sym}) {clean_snip}")
    return hits


def _match_project_pitfalls(target: Path, symbols: list[str], max_items: int = _MAX_MEMORIES) -> list[str]:
    proj_root = resolve_project_root(target)
    if proj_root is None:
        return []
    try:
        _, entries = discover_project_memories(proj_root, include_antigravity=False)
    except Exception:
        return []
    if not entries:
        return []

    keywords = {target.stem.lower()}
    for sym in symbols:
        keywords.add(sym.lower())
    keywords = {k for k in keywords if len(k) >= 3}
    if not keywords:
        return []

    matched: list[str] = []
    for entry in entries:
        haystack = f"{entry.title} {entry.summary} {' '.join(entry.tags)}".lower()
        if any(kw in haystack for kw in keywords):
            title = redact_secrets(entry.title)[:80]
            matched.append(f"{entry.memory_id}: {title}")
            if len(matched) >= max_items:
                break
    return matched


def build_sibling_radar_hint(
    target: Path,
    symbols: list[str],
    max_refs: int = _MAX_CALLSITES,
) -> str:
    """生成紧凑的同源调用点 + 踩坑记忆提示；无命中时返回空串（0 噪音）。"""
    if not is_sibling_radar_enabled():
        return ""
    clean_syms: list[str] = []
    for raw in symbols:
        tok = _normalize_symbol_token(raw)
        if tok and tok not in clean_syms:
            clean_syms.append(tok)
    if not clean_syms:
        return ""

    blocks: list[str] = []
    repo_root = _find_git_root(target)
    if repo_root is not None:
        ref_limit = max(1, min(max_refs, _MAX_CALLSITES))
        cg_refs = query_codegraph_callers(repo_root, target, clean_syms[:3], max_refs=ref_limit)
        if cg_refs is not None:
            if cg_refs:
                blocks.append("[同源雷达 · 代码图谱调用点]\n" + "\n".join(f"  - {r}" for r in cg_refs))
        else:
            refs = _git_grep_callsites(repo_root, target, clean_syms[:3], ref_limit)
            if refs:
                blocks.append("[同源雷达 · 跨文件调用点]\n" + "\n".join(f"  - {r}" for r in refs))

    pitfalls = _match_project_pitfalls(target, clean_syms[:3])
    if pitfalls:
        blocks.append(
            "[踩坑记忆匹配] " + " | ".join(pitfalls) + "（可用 read_project_memory 查看详情）"
        )

    if not blocks:
        return ""
    return "\n\n" + "\n".join(blocks)
