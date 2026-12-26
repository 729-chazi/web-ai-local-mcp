"""零依赖多语言代码大纲提取器（Python AST + Swift/TS/JS/Go/Rust/Markdown 轻量解析）。"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class OutlineSymbol:
    kind: str
    name: str
    start_line: int
    end_line: int
    depth: int = 0
    signature: str = ""


SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".swift": "swift",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".md": "markdown",
    ".markdown": "markdown",
}


def detect_language(path: Path) -> str:
    return SUPPORTED_EXTENSIONS.get(path.suffix.lower(), "")


def _extract_python_outline(source: str) -> list[OutlineSymbol]:
    symbols: list[OutlineSymbol] = []
    tree = ast.parse(source)

    def _visit(nodes: list[ast.stmt], depth: int) -> None:
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                bases = [ast.unparse(b) for b in node.bases[:3]] if hasattr(ast, "unparse") else []
                sig = f"({', '.join(bases)})" if bases else ""
                symbols.append(
                    OutlineSymbol(
                        kind="class",
                        name=node.name,
                        start_line=node.lineno,
                        end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        depth=depth,
                        signature=sig,
                    )
                )
                _visit(node.body, depth + 1)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                arg_names = [a.arg for a in node.args.posonlyargs + node.args.args]
                if node.args.vararg:
                    arg_names.append(f"*{node.args.vararg.arg}")
                if node.args.kwonlyargs:
                    arg_names.extend(a.arg for a in node.args.kwonlyargs)
                if node.args.kwarg:
                    arg_names.append(f"**{node.args.kwarg.arg}")
                sig = f"({', '.join(arg_names[:6])}{', ...' if len(arg_names) > 6 else ''})"
                symbols.append(
                    OutlineSymbol(
                        kind=kind,
                        name=node.name,
                        start_line=node.lineno,
                        end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        depth=depth,
                        signature=sig,
                    )
                )
                _visit(node.body, depth + 1)

    _visit(tree.body, 0)
    return symbols


def _strip_line_comments_and_strings(
    line: str,
    *,
    lang: str = "",
    block_comment_depth: int = 0,
) -> tuple[str, int]:
    """移除字符串、行尾 // 注释与跨行/嵌套 /* ... */ 注释，返回 (清洗后文本, 更新后的块注释嵌套深度)。"""
    out: list[str] = []
    i = 0
    n = len(line)
    in_quote: str | None = None
    nestable = lang in ("rust", "swift")
    while i < n:
        ch = line[i]
        if block_comment_depth > 0:
            if nestable and ch == "/" and i + 1 < n and line[i + 1] == "*":
                block_comment_depth += 1
                i += 2
                continue
            if ch == "*" and i + 1 < n and line[i + 1] == "/":
                block_comment_depth = max(0, block_comment_depth - 1) if nestable else 0
                i += 2
                continue
            i += 1
            continue
        if in_quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = line[i + 1]
            if nxt == "/":
                break
            if nxt == "*":
                block_comment_depth += 1
                i += 2
                continue
        if ch == "'" and lang == "rust":
            # Rust 区分字符字面量 ('x' / '\n' / '\x7B' / '\u{7B}') 与生命周期标注 ('a / 'static)
            if i + 2 < n and line[i + 1] != "\\" and line[i + 2] == "'":
                i += 3
                continue
            if i + 1 < n and line[i + 1] == "\\":
                end_q = line.find("'", i + 2)
                if end_q != -1 and end_q - i <= 16:
                    i = end_q + 1
                    continue
            out.append(ch)
            i += 1
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), block_comment_depth


def _find_brace_block_end(
    lines: list[str],
    start_idx: int,
    *,
    lang: str = "",
    start_block_comment_depth: int = 0,
) -> int:
    """从 0-based start_idx 向下追踪成对花括号，返回 1-based 结束行号。"""
    depth = 0
    paren_depth = 0
    bracket_depth = 0
    saw_open = False
    bc_depth = start_block_comment_depth
    limit = min(len(lines), start_idx + 4000)
    for idx in range(start_idx, limit):
        cleaned, bc_depth = _strip_line_comments_and_strings(
            lines[idx], lang=lang, block_comment_depth=bc_depth
        )
        for ch in cleaned:
            if ch == "{":
                depth += 1
                saw_open = True
            elif ch == "}":
                depth -= 1
                if saw_open and depth <= 0:
                    return idx + 1
            elif ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
            elif ch == ";" and not saw_open and paren_depth == 0 and bracket_depth == 0:
                # 仅在圆括号/方括号均闭合且未遇到函数体 { 时，将分号视为无体声明结束
                return idx + 1
        # 向前最多看 20 行找左花括号，兼容多行参数签名；找不到则视为单行声明
        if not saw_open and idx - start_idx >= 20:
            return start_idx + 1
    return start_idx + 1


_SWIFT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^\s*(?:(?:public|private|fileprivate|internal|open|final|indirect|nonisolated|@\w+(?:\([^)]*\))?)\s+)*(class|struct|enum|protocol|actor)\s+([A-Za-z_]\w*)"), "type"),
    (re.compile(r"^\s*(?:(?:public|private|fileprivate|internal|open|@\w+(?:\([^)]*\))?)\s+)*extension\s+([A-Za-z_][\w.<>]*)"), "extension"),
    (re.compile(r"^\s*(?:(?:public|private|fileprivate|internal|open|override|static|class|mutating|nonmutating|async|nonisolated|@\w+(?:\([^)]*\))?)\s+)*func\s+([A-Za-z_`][\w`<>+\-*/=!?]*)"), "func"),
    (re.compile(r"^\s*(?:(?:public|private|fileprivate|internal|open|convenience|required|override|@\w+(?:\([^)]*\))?)\s+)*(init\??)\s*\("), "init"),
    (re.compile(r"^\s*(?:(?:public|private|fileprivate|internal|open)\s+)*typealias\s+([A-Za-z_]\w*)"), "typealias"),
]

_TS_JS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?(class|interface|enum)\s+([A-Za-z_$][\w$]*)"), "type"),
    (re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*="), "type"),
    (re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s+([A-Za-z_$][\w$]*)"), "function"),
    (re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"), "arrow"),
    (re.compile(r"^\s+(?:(?:public|private|protected|static|readonly|override|async|get|set)\s+)*([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?::\s*[^{=;]+)?\{"), "method"),
]

_GO_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(struct|interface)\b"), "go_type"),
    (re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+"), "type"),
    (re.compile(r"^\s*func\s+\(([^)]+)\)\s+([A-Za-z_]\w*)\s*\("), "go_method"),
    (re.compile(r"^\s*func\s+([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\("), "func"),
]

_RUST_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?(struct|enum|trait|mod|union)\s+([A-Za-z_]\w*)"), "type"),
    (re.compile(r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+([A-Za-z_][\w:<> ]+?)(?:\s+where\b|\s*\{)"), "impl"),
    (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+\"[^\"]+\"\s+)?fn\s+([A-Za-z_]\w*)"), "fn"),
    (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?type\s+([A-Za-z_]\w*)"), "type"),
]

_TS_METHOD_SKIP = {"if", "for", "while", "switch", "catch", "with", "return", "else", "try"}


def _extract_brace_lang_outline(source: str, lang: str) -> list[OutlineSymbol]:
    lines = source.splitlines()
    if lang == "swift":
        patterns = _SWIFT_PATTERNS
    elif lang in ("typescript", "javascript"):
        patterns = _TS_JS_PATTERNS
    elif lang == "go":
        patterns = _GO_PATTERNS
    elif lang == "rust":
        patterns = _RUST_PATTERNS
    else:
        return []

    symbols: list[OutlineSymbol] = []
    brace_depth = 0
    block_comment_depth = 0

    for idx, raw_line in enumerate(lines):
        line_start_bc = block_comment_depth
        cleaned, block_comment_depth = _strip_line_comments_and_strings(
            raw_line, lang=lang, block_comment_depth=block_comment_depth
        )
        stripped = cleaned.strip()
        if not stripped:
            continue

        cur_depth = max(0, brace_depth)
        for pat, tag in patterns:
            m = pat.match(raw_line)
            if not m:
                continue
            if tag == "type":
                if m.lastindex and m.lastindex >= 2:
                    kind, name = m.group(1), m.group(2)
                else:
                    kind, name = "type", m.group(1)
            elif tag == "go_type":
                name, kind = m.group(1), m.group(2)
            elif tag == "go_method":
                recv = m.group(1).strip()
                name = m.group(2)
                kind = f"method ({recv})"
            elif tag == "method":
                name = m.group(1)
                if name in _TS_METHOD_SKIP or cur_depth == 0:
                    continue
                kind = "method"
            elif tag == "arrow":
                kind, name = "const fn", m.group(1)
            elif tag == "impl":
                kind, name = "impl", m.group(1).strip()
            else:
                kind, name = tag, m.group(1)

            end_line = _find_brace_block_end(
                lines, idx, lang=lang, start_block_comment_depth=line_start_bc
            )
            symbols.append(
                OutlineSymbol(
                    kind=kind,
                    name=name,
                    start_line=idx + 1,
                    end_line=end_line,
                    depth=min(cur_depth, 4),
                )
            )
            break

        brace_depth += cleaned.count("{") - cleaned.count("}")
        if brace_depth < 0:
            brace_depth = 0

    return symbols


def _extract_markdown_outline(source: str) -> list[OutlineSymbol]:
    lines = source.splitlines()
    raw_headings: list[tuple[int, int, str]] = []
    in_fence = False
    fence_char = ""

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            ch = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_char = ch
            elif stripped.startswith(fence_char):
                in_fence = False
                fence_char = ""
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", stripped)
        if m:
            level = len(m.group(1))
            title = m.group(2).strip()
            raw_headings.append((level, idx + 1, title))

    total_lines = len(lines)
    symbols: list[OutlineSymbol] = []
    for i, (level, start_line, title) in enumerate(raw_headings):
        end_line = total_lines
        for next_level, next_start, _ in raw_headings[i + 1 :]:
            if next_level <= level:
                end_line = max(start_line, next_start - 1)
                break
        symbols.append(
            OutlineSymbol(
                kind=f"H{level}",
                name=title,
                start_line=start_line,
                end_line=end_line,
                depth=level - 1,
            )
        )
    return symbols


def extract_outline(path: Path, source: str, max_symbols: int = 120) -> tuple[str, list[OutlineSymbol], int]:
    """返回 (语言标识, 截断后的符号列表, 符号总数)。"""
    lang = detect_language(path)
    if not lang:
        return "", [], 0
    try:
        if lang == "python":
            symbols = _extract_python_outline(source)
        elif lang == "markdown":
            symbols = _extract_markdown_outline(source)
        else:
            symbols = _extract_brace_lang_outline(source, lang)
    except (SyntaxError, ValueError, RecursionError):
        symbols = []

    total = len(symbols)
    capped = max(1, min(max_symbols, 500))
    return lang, symbols[:capped], total


def format_outline_lines(symbols: list[OutlineSymbol]) -> list[str]:
    """将符号列表格式化为统一带完整声明起止行范围（Lstart-Lend）的大纲行。"""
    out: list[str] = []
    for sym in symbols:
        indent = "  " * sym.depth
        rng = f"L{sym.start_line}-L{sym.end_line}"
        sig = f" {sym.signature}" if sym.signature else ""
        out.append(f"{indent}- [{sym.kind}] {sym.name}{sig} ({rng})")
    return out


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MAX_DIFF_SUMMARY_BYTES = 512 * 1024


def _build_qualified_symbol_entries(symbols: list[OutlineSymbol]) -> list[tuple[str, OutlineSymbol]]:
    """为嵌套符号构建限定名（如 ClassName.method），重名符号附加 #2/#3 序号以防重载冲突。"""
    stack: list[tuple[int, str]] = []
    seen_counts: dict[str, int] = {}
    result: list[tuple[str, OutlineSymbol]] = []
    for sym in symbols:
        while stack and stack[-1][0] >= sym.depth:
            stack.pop()
        base_qname = ".".join([*(n for _, n in stack), sym.name]) if stack else sym.name
        cnt = seen_counts.get(base_qname, 0) + 1
        seen_counts[base_qname] = cnt
        qname = base_qname if cnt == 1 else f"{base_qname}#{cnt}"
        result.append((qname, sym))
        stack.append((sym.depth, sym.name))
    return result


def _find_enclosing_symbol(
    line_no: int,
    entries: list[tuple[str, OutlineSymbol]],
) -> tuple[str, OutlineSymbol] | None:
    best: tuple[str, OutlineSymbol] | None = None
    best_span: int | None = None
    for qname, sym in entries:
        if sym.start_line <= line_no <= sym.end_line:
            span = sym.end_line - sym.start_line
            if best is None or sym.depth > best[1].depth or (
                sym.depth == best[1].depth and best_span is not None and span < best_span
            ):
                best = (qname, sym)
                best_span = span
    return best


def _extract_changed_lines_from_unified_diff(diff_lines: list[str]) -> tuple[list[int], list[int]]:
    """解析 unified diff，返回 (旧文件被删行号列表, 新文件新增行号列表)。"""
    removed_lines: list[int] = []
    added_lines: list[int] = []
    old_ln = 0
    new_ln = 0
    in_hunk = False
    for raw in diff_lines:
        m = _HUNK_HEADER_RE.match(raw)
        if m:
            old_ln = int(m.group(1))
            new_ln = int(m.group(3))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if raw.startswith("-"):
            removed_lines.append(old_ln)
            old_ln += 1
        elif raw.startswith("+"):
            added_lines.append(new_ln)
            new_ln += 1
        elif raw.startswith(" "):
            old_ln += 1
            new_ln += 1
        elif raw.startswith("\\"):
            # "\ No newline at end of file"
            continue
    return removed_lines, added_lines


def summarize_diff_symbols(
    path: Path,
    old_source: str,
    new_source: str,
    diff_lines: list[str],
    *,
    min_diff_lines: int = 20,
    max_items: int = 12,
) -> str:
    """为较大 diff 生成顶部 `[SYMBOL SUMMARY]` 符号变更摘要；不支持的语言或小 diff 返回空字符串。"""
    if len(diff_lines) < min_diff_lines:
        return ""
    if not detect_language(path):
        return ""
    if (
        len(old_source.encode("utf-8", errors="ignore")) > _MAX_DIFF_SUMMARY_BYTES
        or len(new_source.encode("utf-8", errors="ignore")) > _MAX_DIFF_SUMMARY_BYTES
    ):
        return ""

    removed_lines, added_lines = _extract_changed_lines_from_unified_diff(diff_lines)
    if not removed_lines and not added_lines:
        return ""

    old_parse_failed = False
    new_parse_failed = False
    try:
        _, old_syms, _ = extract_outline(path, old_source, max_symbols=500)
    except (SyntaxError, ValueError, RecursionError):
        old_syms = []
        old_parse_failed = bool(old_source.strip())
    try:
        _, new_syms, _ = extract_outline(path, new_source, max_symbols=500)
    except (SyntaxError, ValueError, RecursionError):
        new_syms = []
        new_parse_failed = bool(new_source.strip())

    if not old_syms and not new_syms:
        return ""

    old_entries = _build_qualified_symbol_entries(old_syms)
    new_entries = _build_qualified_symbol_entries(new_syms)
    old_by_name: dict[str, OutlineSymbol] = {}
    for qn, sym in old_entries:
        old_by_name.setdefault(qn, sym)
    new_by_name: dict[str, OutlineSymbol] = {}
    for qn, sym in new_entries:
        new_by_name.setdefault(qn, sym)

    # Track per-symbol (+added, -removed) counts
    stats: dict[str, list[int]] = {}
    for ln in added_lines:
        hit = _find_enclosing_symbol(ln, new_entries)
        if hit:
            qn = hit[0]
            stats.setdefault(qn, [0, 0])[0] += 1
    for ln in removed_lines:
        hit = _find_enclosing_symbol(ln, old_entries)
        if hit:
            qn = hit[0]
            stats.setdefault(qn, [0, 0])[1] += 1

    if not stats:
        return ""

    rows: list[tuple[int, str]] = []
    for qn, (add_c, rem_c) in stats.items():
        in_old = qn in old_by_name
        in_new = qn in new_by_name
        if in_new and not in_old:
            sym = new_by_name[qn]
            status = "modified" if old_parse_failed else "added"
            sort_key = sym.start_line
            rng = f"L{sym.start_line}-L{sym.end_line}"
        elif in_old and not in_new:
            sym = old_by_name[qn]
            status = "modified" if new_parse_failed else "removed"
            sort_key = 10_000_000 + sym.start_line
            rng = f"L{sym.start_line}-L{sym.end_line}"
        else:
            sym = new_by_name[qn]
            status = "modified"
            sort_key = sym.start_line
            rng = f"L{sym.start_line}-L{sym.end_line}"
        rows.append((sort_key, f"- {status}: {qn} ({rng}) [+{add_c}/-{rem_c}]"))

    rows.sort(key=lambda x: x[0])
    cap = max(1, max_items)
    lines = ["[SYMBOL SUMMARY]"] + [text for _, text in rows[:cap]]
    if len(rows) > cap:
        lines.append(f"... (+{len(rows) - cap} more symbols)")
    return "\n".join(lines)
