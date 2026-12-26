"""Universal on-demand project memory discovery and persistence across local AI agents.

Discovers project-scoped memory files from:
- Project-local `.web-ai-memory/*.md` (default write target for Web AI)
- Project-local `MEMORY.md` / `memory.md`
- Project-local `.ai-memory/`, `memory-bank/` (Cline/Roo), `.cline/memory/`, `.roo/memory/`,
  `.claude/memory/`, `.cursor/memory/`, `.cursor/rules/`, `.codex/memory/`,
  `.antigravity/memory/`, `.trae/memory/`, `.trae/rules/`, `.qoder/memory/`, `.qoder/rules/`,
  `.zcode/memory/`, `.zcode/rules/`, `.windsurf/memory/`, `.windsurf/rules/`
- Claude Code external project memory (`~/.claude/projects/<encoded-path>/memory/*.md`)
- Antigravity knowledge/brain docs matching the project name (strictly bounded)
- User-configured `LOCAL_MCP_MEMORY_DIRS` (colon-separated)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from safety import HOME_DIR, get_default_workspace, is_protected_write_path

_MEMORY_WRITE_LOCK = threading.Lock()


def is_memory_write_active() -> bool:
    """Return True if a project memory write is currently holding _MEMORY_WRITE_LOCK."""
    return _MEMORY_WRITE_LOCK.locked()
_MAX_MEMORY_READ_BYTES = 32 * 1024
_MAX_ANTIGRAVITY_KNOWLEDGE_FILES = 300
_MAX_ANTIGRAVITY_BRAIN_DIRS = 40
_MAX_ANTIGRAVITY_MATCHES = 5

_CONTROL_OR_LINE_SEP_RE = re.compile(r"[\r\n\u0085\u2028\u2029\x00-\x1f]")
_WINDOWS_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
}

_PROJECT_MEMORY_SUBDIRS: tuple[tuple[str, str], ...] = (
    (".web-ai-memory", "web-ai-memory"),
    (".ai-memory", "ai-memory"),
    ("memory-bank", "memory-bank"),
    (".cline/memory", "cline"),
    (".roo/memory", "roo"),
    (".claude/memory", "project-claude"),
    (".cursor/memory", "cursor"),
    (".cursor/rules", "cursor-rules"),
    (".codex/memory", "codex"),
    (".antigravity/memory", "project-antigravity"),
    (".trae/memory", "trae"),
    (".trae/rules", "trae-rules"),
    (".qoder/memory", "qoder"),
    (".qoder/rules", "qoder-rules"),
    (".zcode/memory", "zcode"),
    (".zcode/rules", "zcode-rules"),
    (".windsurf/memory", "windsurf"),
    (".windsurf/rules", "windsurf-rules"),
)
_MEMORY_EXTENSIONS = (".md", ".mdc")


@dataclass(frozen=True)
class MemoryEntry:
    memory_id: str
    title: str
    summary: str
    source: str
    tags: tuple[str, ...]
    updated_at: str
    file_path: Path


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _unquote_yaml_scalar(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except Exception:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _parse_memory_frontmatter(text: str) -> tuple[str, str, tuple[str, ...]]:
    """Extract (title, summary, tags) from optional YAML frontmatter without external deps."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return "", "", ()

    fm_lines: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        fm_lines.append(line)
    else:
        return "", "", ()

    title = ""
    summary = ""
    tags: list[str] = []
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line or line[0].isspace():
            i += 1
            continue
        stripped = line.strip()
        lower = stripped.lower()
        if (lower.startswith("title:") or lower.startswith("name:")) and not title:
            title = _unquote_yaml_scalar(stripped.split(":", 1)[1])
        elif (lower.startswith("description:") or lower.startswith("summary:")) and not summary:
            rest = stripped.split(":", 1)[1].strip()
            if rest in {"|", ">", "|-", ">-"}:
                block: list[str] = []
                i += 1
                while i < len(fm_lines):
                    nxt = fm_lines[i]
                    if nxt and not nxt[0].isspace():
                        i -= 1
                        break
                    block.append(nxt.strip())
                    i += 1
                summary = " ".join(p for p in block if p)
            else:
                summary = _unquote_yaml_scalar(rest)
        elif lower.startswith("tags:") or lower.startswith("category:") or lower.startswith("type:"):
            rest = stripped.split(":", 1)[1].strip()
            if rest.startswith("[") and rest.endswith("]"):
                try:
                    parsed_arr = json.loads(rest)
                    if isinstance(parsed_arr, list):
                        for item in parsed_arr:
                            cleaned = str(item).strip().lower()
                            if cleaned:
                                tags.append(cleaned)
                        i += 1
                        continue
                except Exception:
                    pass
                for item in rest[1:-1].split(","):
                    cleaned = _unquote_yaml_scalar(item).strip().lower()
                    if cleaned:
                        tags.append(cleaned)
            elif rest:
                for item in rest.split(","):
                    cleaned = _unquote_yaml_scalar(item).strip().lower()
                    if cleaned:
                        tags.append(cleaned)
            else:
                i += 1
                while i < len(fm_lines):
                    nxt = fm_lines[i]
                    if nxt and not nxt[0].isspace():
                        i -= 1
                        break
                    s = nxt.strip()
                    if s.startswith("- "):
                        cleaned = _unquote_yaml_scalar(s[2:]).strip().lower()
                        if cleaned:
                            tags.append(cleaned)
                    i += 1
        i += 1

    dedup_tags = tuple(dict.fromkeys(tags))
    return title, summary, dedup_tags


def _extract_body_title_and_summary(text: str, fallback_title: str) -> tuple[str, str]:
    in_fm = False
    title = ""
    summary = ""
    for idx, raw in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
        s = raw.strip()
        if idx == 0 and s == "---":
            in_fm = True
            continue
        if in_fm:
            if s == "---":
                in_fm = False
            continue
        if not s:
            continue
        if s.startswith("#"):
            if not title:
                title = s.lstrip("#").strip()[:120]
            continue
        if not summary:
            summary = s[:160]
        if title and summary:
            break
    return title or fallback_title, summary or "(无摘要)"


def _read_memory_entry(path: Path, source: str, id_prefix: str) -> MemoryEntry | None:
    try:
        if path.is_symlink():
            return None
        st = path.stat()
        with path.open("r", encoding="utf-8", errors="replace") as f:
            head = f.read(8192)
    except OSError:
        return None

    fm_title, fm_summary, fm_tags = _parse_memory_frontmatter(head)
    body_title, body_summary = _extract_body_title_and_summary(head, path.stem)
    title = fm_title or body_title
    summary = (fm_summary or body_summary)[:160]
    updated_at = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
    mid = f"{id_prefix}:{path.stem}"
    return MemoryEntry(
        memory_id=mid,
        title=title,
        summary=summary,
        source=source,
        tags=fm_tags,
        updated_at=updated_at,
        file_path=path,
    )


def resolve_project_root(target: Path) -> Path:
    """Resolve the enclosing project root for a given directory or file path."""
    cur = target
    try:
        if cur.is_file():
            cur = cur.parent
        cur = cur.resolve()
    except OSError:
        pass

    # If inside default workspace, walk top-down preferring outermost .git
    try:
        ws = get_default_workspace().resolve()
        if cur == ws:
            return cur
        if cur.is_relative_to(ws):
            rel = cur.relative_to(ws)
            walk = ws
            rule_hit: Path | None = None
            for part in rel.parts:
                nxt = walk / part
                if nxt.is_symlink() or not nxt.is_dir():
                    break
                walk = nxt
                if (walk / ".git").exists():
                    return walk
                if rule_hit is None and any(
                    (walk / m).exists() for m in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".web-ai-memory")
                ):
                    rule_hit = walk
            if rule_hit is not None:
                return rule_hit
            if rel.parts:
                top = ws / rel.parts[0]
                if top.is_dir():
                    return top
    except OSError:
        pass

    # Outside DEFAULT_WORKSPACE: walk upward up to 6 levels for .git or secondary project anchors
    probe = cur
    secondary_hit: Path | None = None
    for _ in range(6):
        try:
            if (probe / ".git").exists():
                return probe
            if secondary_hit is None and any(
                (probe / m).exists() for m in (".web-ai-memory", "AGENTS.md", "CLAUDE.md", "GEMINI.md")
            ):
                secondary_hit = probe
        except OSError:
            break
        if probe.parent == probe:
            break
        probe = probe.parent
    return secondary_hit or cur


def _claude_project_memory_dirs(project_root: Path) -> list[Path]:
    """Locate matching Claude Code project memory directories under ~/.claude/projects/."""
    claude_projects = HOME_DIR / ".claude" / "projects"
    if not claude_projects.is_dir():
        return []

    candidates: list[str] = []
    for raw_path in {str(project_root), str(project_root.resolve())}:
        enc1 = re.sub(r"[^A-Za-z0-9]", "-", raw_path)
        enc2 = re.sub(r"[^A-Za-z0-9_-]", "-", raw_path)
        for enc in (enc1, enc2):
            if enc and enc not in candidates:
                candidates.append(enc)

    found: list[Path] = []
    for enc in candidates:
        mem_dir = claude_projects / enc / "memory"
        try:
            if mem_dir.is_dir() and not mem_dir.is_symlink() and mem_dir not in found:
                found.append(mem_dir)
        except OSError:
            continue
    return found


def _discover_antigravity_project_docs(project_root: Path, seen: set[Path]) -> list[MemoryEntry]:
    """Find Antigravity knowledge/brain docs that explicitly reference the project name."""
    proj_name = project_root.name.strip()
    if len(proj_name) < 4:
        return []
    proj_lower = proj_name.lower()
    proj_pat = re.compile(rf"(?<![a-z0-9_-]){re.escape(proj_lower)}(?![a-z0-9_-])")
    results: list[MemoryEntry] = []

    # 1. ~/.gemini/antigravity/knowledge/**/*.md (bounded to 300 files)
    knowledge_dir = HOME_DIR / ".gemini" / "antigravity" / "knowledge"
    if knowledge_dir.is_dir() and not knowledge_dir.is_symlink():
        kb_candidates: list[Path] = []
        try:
            for md in knowledge_dir.rglob("*.md"):
                if len(kb_candidates) >= _MAX_ANTIGRAVITY_KNOWLEDGE_FILES:
                    break
                if md.name.startswith("._"):
                    continue
                try:
                    if md.is_symlink() or not md.is_file():
                        continue
                except OSError:
                    continue
                kb_candidates.append(md)
        except OSError:
            pass

        kb_candidates.sort(key=_safe_mtime, reverse=True)
        for md in kb_candidates:
            if len(results) >= _MAX_ANTIGRAVITY_MATCHES:
                break
            try:
                resolved = md.resolve()
                if not resolved.is_relative_to(knowledge_dir.resolve()):
                    continue
            except OSError:
                continue
            if resolved in seen:
                continue
            try:
                with md.open("r", encoding="utf-8", errors="replace") as f:
                    sample = f.read(2048).lower()
            except OSError:
                continue
            if proj_pat.search(md.name.lower()) or proj_pat.search(sample):
                entry = _read_memory_entry(md, "antigravity-knowledge", "agy-kb")
                if entry:
                    seen.add(resolved)
                    results.append(entry)

    # 2. ~/.gemini/antigravity/brain/<uuid>/*.md (bounded to newest 40 dirs)
    brain_dir = HOME_DIR / ".gemini" / "antigravity" / "brain"
    if brain_dir.is_dir() and not brain_dir.is_symlink() and len(results) < _MAX_ANTIGRAVITY_MATCHES:
        try:
            conv_dirs = [
                d
                for d in brain_dir.iterdir()
                if not d.name.startswith(".") and not d.is_symlink() and d.is_dir()
            ]
            conv_dirs.sort(key=_safe_mtime, reverse=True)
        except OSError:
            conv_dirs = []

        for cdir in conv_dirs[:_MAX_ANTIGRAVITY_BRAIN_DIRS]:
            if len(results) >= _MAX_ANTIGRAVITY_MATCHES:
                break
            short_id = cdir.name[:8]
            try:
                md_files = sorted(cdir.glob("*.md"), key=_safe_mtime, reverse=True)
            except OSError:
                continue
            for md in md_files:
                if len(results) >= _MAX_ANTIGRAVITY_MATCHES:
                    break
                if md.name.startswith("._"):
                    continue
                try:
                    if md.is_symlink() or not md.is_file():
                        continue
                    resolved = md.resolve()
                    if not resolved.is_relative_to(cdir.resolve()):
                        continue
                except OSError:
                    continue
                if resolved in seen:
                    continue
                try:
                    with md.open("r", encoding="utf-8", errors="replace") as f:
                        sample = f.read(2048).lower()
                except OSError:
                    continue
                if proj_pat.search(sample):
                    entry = _read_memory_entry(md, "antigravity-brain", f"agy-{short_id}")
                    if entry:
                        seen.add(resolved)
                        results.append(entry)
    return results


def discover_project_memories(
    project_path: Path,
    *,
    include_antigravity: bool = True,
) -> tuple[Path, list[MemoryEntry]]:
    """Discover all memory entries for a project without loading full bodies."""
    project_root = resolve_project_root(project_path)
    try:
        resolved_project_root = project_root.resolve()
    except OSError:
        resolved_project_root = project_root

    seen: set[Path] = set()
    entries: list[MemoryEntry] = []

    def _add_file(md: Path, source: str, prefix: str, allowed_root: Path | None = None) -> None:
        if md.name.startswith("._"):
            return
        try:
            if md.is_symlink() or not md.is_file():
                return
            resolved = md.resolve()
            if allowed_root is not None and not resolved.is_relative_to(allowed_root):
                return
        except OSError:
            return
        if resolved in seen:
            return
        entry = _read_memory_entry(md, source, prefix)
        if entry:
            seen.add(resolved)
            entries.append(entry)

    def _scan_dir(d: Path, source: str, prefix: str, allowed_root: Path | None = None) -> None:
        try:
            if d.is_symlink() or not d.is_dir():
                return
            resolved_d = d.resolve()
            if allowed_root is not None and not resolved_d.is_relative_to(allowed_root):
                return
            mds = sorted(
                (p for p in d.iterdir() if p.suffix.lower() in _MEMORY_EXTENSIONS),
                key=_safe_mtime,
                reverse=True,
            )
        except OSError:
            return
        for md in mds:
            _add_file(md, source, prefix, allowed_root=resolved_d)

    # 1. Project-local standard memory subdirectories (strictly confined inside project_root)
    for rel_sub, src in _PROJECT_MEMORY_SUBDIRS:
        _scan_dir(project_root / rel_sub, src, src, allowed_root=resolved_project_root)

    # 2. Project root MEMORY.md / memory.md
    for root_mem in ("MEMORY.md", "memory.md"):
        _add_file(project_root / root_mem, "project-root", "root", allowed_root=resolved_project_root)

    # 3. Claude Code external project memory (~/.claude/projects/<encoded>/memory/*.md)
    for cdir in _claude_project_memory_dirs(project_root):
        _scan_dir(cdir, "claude", "claude")

    # 4. User-configured LOCAL_MCP_MEMORY_DIRS (colon-separated)
    custom_raw = os.environ.get("LOCAL_MCP_MEMORY_DIRS", "").strip()
    if custom_raw:
        for raw in custom_raw.split(os.pathsep):
            cleaned = raw.strip()
            if not cleaned:
                continue
            cpath = Path(os.path.expanduser(cleaned))
            try:
                if cpath.is_symlink() or not cpath.is_dir():
                    continue
                resolved_c = cpath.resolve()
            except OSError:
                continue
            sub = cpath / project_root.name
            if sub.is_dir() and not sub.is_symlink():
                _scan_dir(sub, "custom", "custom", allowed_root=resolved_c)
            else:
                _scan_dir(cpath, "custom", "custom", allowed_root=resolved_c)

    # 5. Antigravity project-matched knowledge/brain docs
    if include_antigravity:
        entries.extend(_discover_antigravity_project_docs(project_root, seen))

    # Ensure stable unique memory_id using deterministic short path hash on collision
    id_counts: dict[str, int] = {}
    for e in entries:
        id_counts[e.memory_id] = id_counts.get(e.memory_id, 0) + 1

    deduped: list[MemoryEntry] = []
    for e in entries:
        if id_counts[e.memory_id] == 1:
            deduped.append(e)
        else:
            short_h = hashlib.sha1(str(e.file_path).encode("utf-8", errors="ignore")).hexdigest()[:6]
            deduped.append(
                MemoryEntry(
                    memory_id=f"{e.memory_id}-{short_h}",
                    title=e.title,
                    summary=e.summary,
                    source=e.source,
                    tags=e.tags,
                    updated_at=e.updated_at,
                    file_path=e.file_path,
                )
            )
    return project_root, deduped


def _slugify_memory_id(raw: str) -> str:
    cleaned = raw.strip()
    if ":" in cleaned:
        cleaned = cleaned.split(":", 1)[1]
    slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "-", cleaned).strip("-_")
    slug = slug[:64]
    if not slug:
        slug = "note-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    if slug.lower() in _WINDOWS_RESERVED_NAMES:
        slug = f"note-{slug}"
    return slug


def _read_small_text(path: Path, limit: int = 4096) -> str:
    with path.open("r", encoding="utf-8", errors="replace") as f:
        return f.read(limit)


def _is_valid_git_dir(path: Path, *, require_objects: bool = False) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    head = path / "HEAD"
    if head.is_symlink() or not head.is_file():
        return False
    if require_objects:
        objects = path / "objects"
        if objects.is_symlink() or not objects.is_dir():
            return False
    return True


def _ensure_git_local_exclude(project_root: Path) -> None:
    """Ensure `.web-ai-memory/` is listed in the repo's local `.git/info/exclude` without dirtying `.gitignore`."""
    try:
        root_dev = project_root.stat().st_dev
        repo_root: Path | None = None
        dot_git: Path | None = None
        cur = project_root
        while True:
            if is_protected_write_path(cur):
                break
            try:
                if cur.stat().st_dev != root_dev:
                    break
            except OSError:
                break
            candidate = cur / ".git"
            if candidate.exists() or candidate.is_symlink():
                repo_root = cur
                dot_git = candidate
                break
            parent = cur.parent
            if parent == cur:
                break
            cur = parent

        if repo_root is None or dot_git is None or dot_git.is_symlink():
            return

        if dot_git.is_dir():
            git_common_dir = dot_git.resolve()
            if not _is_valid_git_dir(git_common_dir, require_objects=True):
                return
        elif dot_git.is_file():
            lines = _read_small_text(dot_git, 4096).splitlines()
            if not lines:
                return
            first_line = lines[0].strip()
            if not first_line.lower().startswith("gitdir:"):
                return
            raw_gitdir = first_line.split(":", 1)[1].strip()
            if not raw_gitdir or "\x00" in raw_gitdir:
                return
            raw_git_path = Path(raw_gitdir)
            if not raw_git_path.is_absolute():
                raw_git_path = repo_root / raw_git_path
            if raw_git_path.is_symlink():
                return
            git_dir = raw_git_path.resolve()
            if not _is_valid_git_dir(git_dir, require_objects=False):
                return
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file() and not commondir_file.is_symlink():
                raw_common = _read_small_text(commondir_file, 1024).strip()
                if not raw_common or "\x00" in raw_common:
                    return
                raw_common_path = Path(raw_common)
                if not raw_common_path.is_absolute():
                    raw_common_path = git_dir / raw_common_path
                if raw_common_path.is_symlink():
                    return
                git_common_dir = raw_common_path.resolve()
            else:
                git_common_dir = git_dir
            if not _is_valid_git_dir(git_common_dir, require_objects=True):
                return
        else:
            return

        if is_protected_write_path(git_common_dir):
            return
        info_dir = git_common_dir / "info"
        if info_dir.is_symlink():
            return
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude_file = info_dir / "exclude"
        if exclude_file.is_symlink() or is_protected_write_path(exclude_file):
            return
        existing = _read_small_text(exclude_file, 65536) if exclude_file.is_file() else ""
        existing_lines = {ln.strip() for ln in existing.splitlines()}
        accepted = (
            {".web-ai-memory/", ".web-ai-memory", "/.web-ai-memory/", "/.web-ai-memory"}
            if repo_root == project_root
            else {".web-ai-memory/", ".web-ai-memory"}
        )
        if existing_lines & accepted:
            return
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_file.open("a", encoding="utf-8") as f:
            f.write(f"{prefix}.web-ai-memory/\n")
    except (OSError, ValueError):
        pass


def save_memory_entry(
    project_path: Path,
    title: str,
    content: str,
    *,
    category: str = "pitfall",
    tags: list[str] | None = None,
    memory_id: str = "",
) -> tuple[Path, str]:
    """Save or update a structured Markdown memory card inside <project_root>/.web-ai-memory/."""
    clean_title = _CONTROL_OR_LINE_SEP_RE.sub(" ", title).strip()[:120]
    clean_cat = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "-", (category or "general").strip()).strip("-")[:32] or "general"
    clean_tags = [
        re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "-", t.strip().lower()).strip("-")
        for t in (tags or [])
        if t.strip()
    ]
    clean_tags = [t for t in dict.fromkeys(clean_tags) if t][:10]

    summary_line = ""
    for ln in content.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = _CONTROL_OR_LINE_SEP_RE.sub(" ", ln).strip().lstrip("#").strip()
        if s:
            summary_line = s[:140]
            break

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    tags_yaml = ", ".join(json.dumps(t, ensure_ascii=False) for t in clean_tags)
    md_text = (
        "---\n"
        f"title: {json.dumps(clean_title, ensure_ascii=False)}\n"
        f"category: {json.dumps(clean_cat, ensure_ascii=False)}\n"
        f"tags: [{tags_yaml}]\n"
        f"description: {json.dumps(summary_line, ensure_ascii=False)}\n"
        f"updated_at: {json.dumps(now_str, ensure_ascii=False)}\n"
        "---\n\n"
        f"# {clean_title}\n\n"
        f"{content.strip()}\n"
    )

    slug = _slugify_memory_id(memory_id or clean_title)

    with _MEMORY_WRITE_LOCK:
        project_root = resolve_project_root(project_path)
        resolved_root = project_root.resolve()
        if is_protected_write_path(resolved_root):
            raise PermissionError(f"安全拦截：禁止写入受保护系统目录：{resolved_root}")

        raw_mem_dir = resolved_root / ".web-ai-memory"
        if raw_mem_dir.is_symlink():
            raise PermissionError(f"安全拦截：拒绝写入符号链接目录：{raw_mem_dir}")
        raw_mem_dir.mkdir(parents=True, exist_ok=True)
        mem_dir = raw_mem_dir.resolve()
        if not mem_dir.is_relative_to(resolved_root) or is_protected_write_path(mem_dir):
            raise PermissionError(f"安全拦截：记忆目录越界或受保护：{mem_dir}")
        _ensure_git_local_exclude(resolved_root)

        raw_target = mem_dir / f"{slug}.md"
        if raw_target.is_symlink():
            raise PermissionError(f"安全拦截：拒绝覆盖符号链接文件：{raw_target}")
        target = raw_target.resolve()
        if not target.is_relative_to(mem_dir) or is_protected_write_path(target):
            raise ValueError(f"非法的 memory_id 路径：{target}")

        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(mem_dir),
                prefix=".mem_",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = tf.name
                tf.write(md_text)
            os.replace(tmp_path, target)
            tmp_path = ""
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    return target, f"web-ai-memory:{slug}"


def read_memory_content(entry: MemoryEntry) -> str:
    """Read full Markdown content of a memory entry safely without following symlinks."""
    if entry.file_path.is_symlink():
        raise PermissionError(f"安全拦截：拒绝读取符号链接记忆文件：{entry.file_path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(entry.file_path), flags)
    try:
        f = os.fdopen(fd, "rb")
        fd = -1  # ownership transferred to file object
        with f:
            raw = f.read(_MAX_MEMORY_READ_BYTES + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    truncated = len(raw) > _MAX_MEMORY_READ_BYTES
    body_bytes = raw[:_MAX_MEMORY_READ_BYTES]
    text = body_bytes.decode("utf-8", errors="ignore" if truncated else "replace")
    if truncated:
        text += "\n\n[已截断：记忆正文超过 32 KB，如需查看剩余内容请用 read_file 分段读取]"
    return text
