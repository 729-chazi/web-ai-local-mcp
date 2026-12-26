"""按需高密度上下文打包模块（build_context_pack）。

面向网页 AI 减少多轮摸底与上下文膨胀：
一次调用自动串联代码图谱探索、上下游调用方查询与 AST/大纲符号体截取，
按字节预算去重打包，并回传已读文件行区列表供 Read-Before-Edit 直接放行。
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from code_graph import (
    find_git_root,
    has_codegraph_index,
    query_codegraph_callers,
    run_codegraph_explore,
)
from code_outline import extract_outline, format_outline_lines
from secrets_guard import is_protected_secret_file, redact_secrets

_DEFAULT_MAX_BYTES = 28 * 1024
_MIN_MAX_BYTES = 4 * 1024
_MAX_MAX_BYTES = 48 * 1024
_MAX_SINGLE_FILE_BYTES = 2 * 1024 * 1024
_SKIP_DIR_PARTS = {
    ".git",
    ".build",
    ".codegraph",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "dist",
    "build",
    "DerivedData",
    ".pytest_cache",
}
_CALLER_HIT_RE = re.compile(r"^(?P<file>.+?):(?P<line>\d+)\s+\((?P<meta>.+)\)$")


def _is_binary_sample(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            sample = f.read(2048)
        return b"\x00" in sample
    except OSError:
        return True


def _safe_read_lines(path: Path) -> list[str] | None:
    if not path.is_file() or is_protected_secret_file(path):
        return None
    try:
        if path.stat().st_size > _MAX_SINGLE_FILE_BYTES:
            return None
    except OSError:
        return None
    if _is_binary_sample(path):
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _rel_display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return path.name


def _safe_extract_outline(path: Path, text: str) -> tuple[str, list[Any]]:
    try:
        lang, symbols, _ = extract_outline(path, text, max_symbols=200)
        return lang, symbols
    except (SyntaxError, ValueError, RecursionError):
        return "", []


def _find_enclosing_symbol(path: Path, text: str, line_1based: int) -> tuple[str, int, int] | None:
    _, symbols = _safe_extract_outline(path, text)
    if not symbols:
        return None
    matches = [s for s in symbols if s.start_line <= line_1based <= s.end_line]
    if not matches:
        return None
    # 优先选最内层（跨度最小）的符号，避免误把整个 1000 行大类都打进来
    matches.sort(key=lambda s: (s.end_line - s.start_line, -s.depth))
    best = matches[0]
    span = best.end_line - best.start_line + 1
    if span > 140:
        s = max(best.start_line, line_1based - 25)
        e = min(best.end_line, line_1based + 35)
        return best.name, s, e
    return best.name, best.start_line, best.end_line


def _find_named_symbol_slices(path: Path, text: str, symbol_names: list[str]) -> list[tuple[str, int, int]]:
    _, symbols = _safe_extract_outline(path, text)
    if not symbols:
        return []
    wanted = [s.strip().lower() for s in symbol_names if s and s.strip()]
    if not wanted:
        return []
    out: list[tuple[str, int, int]] = []
    for sym in symbols:
        low = sym.name.lower()
        if any(low == w or low.endswith("." + w) or w in low for w in wanted):
            end_ln = min(sym.end_line, sym.start_line + 140)
            out.append((sym.name, sym.start_line, end_ln))
    return out[:6]


def _search_files_for_token(project_root: Path, token: str, max_hits: int = 5) -> list[tuple[Path, int]]:
    clean = str(token or "").strip()
    if not clean:
        return []
    rg = shutil.which("rg")
    hits: list[tuple[Path, int]] = []
    seen: set[tuple[str, int]] = set()
    if rg:
        try:
            proc = subprocess.run(
                [
                    rg,
                    "-n",
                    "-F",
                    "--max-count",
                    "2",
                    "--glob",
                    "!.git/**",
                    "--glob",
                    "!node_modules/**",
                    "--glob",
                    "!.build/**",
                    "--glob",
                    "!.venv/**",
                    "--glob",
                    "!.codegraph/**",
                    "--",
                    clean,
                    str(project_root),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                check=False,
            )
            if proc.returncode == 0:
                for ln in proc.stdout.splitlines():
                    parts = ln.split(":", 2)
                    if len(parts) < 2:
                        continue
                    fp = Path(parts[0])
                    try:
                        line_no = int(parts[1])
                    except ValueError:
                        continue
                    if is_protected_secret_file(fp) or not fp.is_file():
                        continue
                    key = (str(fp.resolve()), line_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    hits.append((fp.resolve(), line_no))
                    if len(hits) >= max_hits:
                        return hits
                return hits
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Pure-Python fallback when ripgrep is absent
    low_tok = clean.lower()
    for root, dirs, filenames in os.walk(project_root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIR_PARTS and not d.startswith(".")]
        for fn in filenames:
            fp = Path(root) / fn
            lines = _safe_read_lines(fp)
            if lines is None:
                continue
            for idx, line in enumerate(lines, start=1):
                if low_tok in line.lower():
                    key = (str(fp.resolve()), idx)
                    if key not in seen:
                        seen.add(key)
                        hits.append((fp.resolve(), idx))
                        if len(hits) >= max_hits:
                            return hits
                    break
    return hits


def _render_numbered_slice(lines: list[str], start_line: int, end_line: int) -> str:
    s = max(1, start_line)
    e = min(len(lines), max(s, end_line))
    return "\n".join(f"{ln:5d} | {lines[ln - 1]}" for ln in range(s, e + 1))


def build_context_pack(
    target_path: Path,
    *,
    query: str = "",
    symbols: list[str] | None = None,
    entry_files: list[Path] | None = None,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    include_callers: bool = True,
    auto_init_graph: bool = True,
) -> dict[str, Any]:
    """按需构建精炼上下文包，返回文本及已打包文件行区。"""
    budget = max(_MIN_MAX_BYTES, min(int(max_bytes or _DEFAULT_MAX_BYTES), _MAX_MAX_BYTES))
    clean_query = " ".join(str(query or "").strip().split())[:400]
    clean_symbols = [
        str(s).strip()[:120]
        for s in (symbols or [])
        if isinstance(s, str) and str(s).strip()
    ][:8]

    anchor_files: list[Path] = []
    seen_anchor: set[str] = set()
    if target_path.is_file():
        rp = target_path.resolve()
        anchor_files.append(rp)
        seen_anchor.add(str(rp))
    for ef in (entry_files or [])[:6]:
        if ef.is_file() and not is_protected_secret_file(ef):
            rp = ef.resolve()
            if str(rp) not in seen_anchor:
                seen_anchor.add(str(rp))
                anchor_files.append(rp)

    base_dir = target_path if target_path.is_dir() else target_path.parent
    git_root = find_git_root(base_dir)
    project_root = (git_root if git_root is not None else base_dir).resolve()

    if not clean_query and not clean_symbols and not anchor_files:
        return {
            "ok": False,
            "error": "请至少提供 query、symbols 或 entry_files（或传入具体文件路径）之一。",
        }

    # 待打包候选项：(priority, kind, abs_path_or_empty, start_line, end_line, title, body)
    # priority 越小越优先
    candidates: list[tuple[int, str, str, int, int, str, str]] = []
    seen_ranges: set[tuple[str, int, int]] = set()
    file_cache: dict[str, tuple[list[str], str]] = {}

    def _load_file(fp: Path) -> tuple[list[str], str] | None:
        k = str(fp.resolve())
        if k in file_cache:
            return file_cache[k]
        lines = _safe_read_lines(fp)
        if lines is None:
            return None
        pair = (lines, "\n".join(lines))
        file_cache[k] = pair
        return pair

    def _add_slice(prio: int, fp: Path, start_line: int, end_line: int, label: str) -> None:
        loaded = _load_file(fp)
        if loaded is None:
            return
        lines, _ = loaded
        if not lines:
            return
        s = max(1, min(start_line, len(lines)))
        e = max(s, min(end_line, len(lines)))
        abs_k = str(fp.resolve())
        # 避免高度重叠的重复切片
        for prev_f, prev_s, prev_e in seen_ranges:
            if prev_f == abs_k and s >= prev_s and e <= prev_e:
                return
        seen_ranges.add((abs_k, s, e))
        rel = _rel_display(fp, project_root)
        snippet = redact_secrets(_render_numbered_slice(lines, s, e))
        title = f"### `{rel}` · {label}（L{s}-L{e}）"
        candidates.append((prio, "slice", abs_k, s, e, title, snippet))

    # 1. 入口文件：优先抽取指定符号体，否则小文件全读、大文件给大纲+前60行
    for fp in anchor_files:
        loaded = _load_file(fp)
        if loaded is None:
            continue
        lines, text = loaded
        if clean_symbols:
            matched = _find_named_symbol_slices(fp, text, clean_symbols)
            if matched:
                for sym_name, s, e in matched:
                    _add_slice(1, fp, s, e, f"入口符号 `{sym_name}`")
                continue
        if len(lines) <= 120:
            _add_slice(1, fp, 1, len(lines), "入口完整文件")
        else:
            lang, syms = _safe_extract_outline(fp, text)
            if syms:
                rel = _rel_display(fp, project_root)
                outline_lines = format_outline_lines(syms[:80])
                outline_header = f"文件大纲（{lang or 'text'}，共 {len(lines)} 行，{len(syms)} 个符号）："
                outline_txt = redact_secrets("\n".join([outline_header, *outline_lines]))
                candidates.append((1, "outline", str(fp.resolve()), 0, 0, f"### `{rel}` · 代码大纲", outline_txt))
            _add_slice(2, fp, 1, min(60, len(lines)), "入口头部预览")

    # 2. 代码图谱探索（存在 query 或 symbols 时）
    graph_query = clean_query or " ".join(clean_symbols[:3])
    graph_used = False
    if graph_query:
        graph_res = run_codegraph_explore(
            project_root,
            graph_query,
            max_files=4,
            auto_init=bool(auto_init_graph),
            timeout_s=10.0,
            init_timeout_s=25.0,
        )
        if graph_res.get("ok") and graph_res.get("output"):
            graph_used = True
            graph_cap = max(2048, int(budget * 0.35))
            raw_g = str(graph_res["output"])
            g_bytes = raw_g.encode("utf-8")
            if len(g_bytes) > graph_cap:
                raw_g = g_bytes[:graph_cap].decode("utf-8", errors="ignore") + "\n... (图谱片段已按预算截断)"
            candidates.append((2, "graph", "", 0, 0, "### 代码图谱总览（codegraph）", raw_g))

    # 3. 精准符号定义与上下游调用方切片
    for sym in clean_symbols:
        def_hits = _search_files_for_token(project_root, sym, max_hits=3)
        for fp, line_no in def_hits:
            loaded = _load_file(fp)
            if loaded is None:
                continue
            lines, text = loaded
            enc = _find_enclosing_symbol(fp, text, line_no)
            if enc is not None:
                ename, s, e = enc
                _add_slice(2, fp, s, e, f"符号命中 `{ename}`")
            else:
                _add_slice(3, fp, max(1, line_no - 10), min(len(lines), line_no + 20), f"命中 `{sym}`")

    if include_callers and clean_symbols and has_codegraph_index(project_root):
        anchor_ref = anchor_files[0] if anchor_files else (project_root / "__context_pack__")
        callers = query_codegraph_callers(
            project_root,
            anchor_ref,
            clean_symbols,
            max_refs=8,
            timeout_s=4.0,
        )
        if callers:
            caller_summary = "\n".join(f"- {c}" for c in callers)
            candidates.append((2, "callers", "", 0, 0, "### 上游调用点列表（codegraph）", redact_secrets(caller_summary)))
            root_resolved = project_root.resolve()
            for hit in callers[:4]:
                m = _CALLER_HIT_RE.match(hit)
                if not m:
                    continue
                cf = (project_root / m.group("file")).resolve()
                try:
                    cf.relative_to(root_resolved)
                except ValueError:
                    continue
                cline = int(m.group("line"))
                loaded = _load_file(cf)
                if loaded is None:
                    continue
                lines, text = loaded
                enc = _find_enclosing_symbol(cf, text, cline)
                if enc is not None:
                    ename, s, e = enc
                    _add_slice(3, cf, s, e, f"调用方 `{ename}`")
                else:
                    _add_slice(4, cf, max(1, cline - 8), min(len(lines), cline + 16), f"调用处 L{cline}")

    # 4. 若无图谱结果且有 query，按文本检索补齐核心相关符号体
    if clean_query and not graph_used:
        q_hits = _search_files_for_token(project_root, clean_query, max_hits=5)
        for fp, line_no in q_hits:
            loaded = _load_file(fp)
            if loaded is None:
                continue
            lines, text = loaded
            enc = _find_enclosing_symbol(fp, text, line_no)
            if enc is not None:
                ename, s, e = enc
                _add_slice(3, fp, s, e, f"相关符号 `{ename}`")
            else:
                _add_slice(4, fp, max(1, line_no - 10), min(len(lines), line_no + 20), f"关键词命中 L{line_no}")

    # 5. 按优先级与预算装包
    candidates.sort(key=lambda item: item[0])
    header_parts = [f"项目：`{project_root.name}`"]
    if clean_query:
        header_parts.append(f"意图：{redact_secrets(clean_query[:60])}")
    if clean_symbols:
        header_parts.append(f"符号：{', '.join(clean_symbols[:5])}")
    header_parts.append(f"预算：{budget // 1024} KB")
    header_line = f"# 上下文打包（{' · '.join(header_parts)}）"

    out_chunks = [header_line]
    used_bytes = len(header_line.encode("utf-8"))
    packed_ranges: list[tuple[str, int, int]] = []
    packed_files: set[str] = set()
    truncated = False
    sections_included = 0

    for _, kind, abs_k, s, e, title, body in candidates:
        block = f"\n\n{title}\n{body}"
        block_bytes = len(block.encode("utf-8"))
        if used_bytes + block_bytes > budget:
            remaining = budget - used_bytes
            if remaining > 600 and sections_included == 0:
                clipped = block.encode("utf-8")[: remaining - 40].decode("utf-8", errors="ignore")
                out_chunks.append(clipped + "\n... (已达上下文预算上限)")
                used_bytes = budget
                sections_included += 1
                if kind == "slice" and abs_k:
                    packed_ranges.append((abs_k, s, e))
                    packed_files.add(abs_k)
            truncated = True
            continue
        out_chunks.append(block)
        used_bytes += block_bytes
        sections_included += 1
        if kind == "slice" and abs_k:
            packed_ranges.append((abs_k, s, e))
            packed_files.add(abs_k)

    if sections_included == 0:
        out_chunks.append("\n\n未匹配到可直接打包的代码片段，建议换更精确的符号名或改用 search_files。")

    if truncated:
        out_chunks.append("\n\n提示：部分低优先级上下文因达到 max_bytes 预算已自动略过，可增大 max_bytes 或缩小 symbols/entry_files 范围。")

    text = redact_secrets("".join(out_chunks))
    return {
        "ok": True,
        "project_root": str(project_root),
        "sections_count": sections_included,
        "files_count": len(packed_files),
        "bytes_used": len(text.encode("utf-8")),
        "max_bytes": budget,
        "truncated": truncated,
        "packed_ranges": packed_ranges,
        "text": text,
    }
