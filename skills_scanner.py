"""Automatic discovery and reading of Antigravity global and project skills & GEMINI.md/AGENTS.md."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from safety import HOME_DIR, get_default_workspace

SKIP_DIR_NAMES = {
    ".git",
    ".build",
    "DerivedData",
    "node_modules",
    ".tmp.driveupload",
    ".venv",
    "venv",
    "Pods",
    "__pycache__",
    ".trash",
}


@dataclass(frozen=True)
class SkillEntry:
    name: str
    description: str
    source: str
    skill_md_path: Path
    skill_dir: Path


@dataclass(frozen=True)
class GuideEntry:
    name: str
    source: str
    file_path: Path


def _parse_frontmatter(text: str) -> tuple[str, str]:
    """Extract name and description from YAML frontmatter without external YAML libs."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return "", ""

    fm_lines: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        fm_lines.append(line)
    else:
        return "", ""

    name = ""
    description = ""
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line or line[0].isspace():
            i += 1
            continue
        stripped = line.strip()
        if stripped.startswith("name:") and not name:
            name = stripped[len("name:") :].strip().strip("\"'")
        elif stripped.startswith("description:") and not description:
            rest = stripped[len("description:") :].strip()
            if rest in {"|", ">", "|-", ">-"}:
                block: list[str] = []
                i += 1
                while i < len(fm_lines):
                    next_line = fm_lines[i]
                    if next_line and not next_line[0].isspace():
                        i -= 1
                        break
                    block.append(next_line.strip())
                    i += 1
                description = " ".join(part for part in block if part)
            else:
                description = rest.strip("\"'")
        i += 1
    return name, description


def _fallback_description(text: str) -> str:
    in_fm = False
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        s = line.strip()
        if idx == 0 and s == "---":
            in_fm = True
            continue
        if in_fm:
            if s == "---":
                in_fm = False
            continue
        if not s or s.startswith("#"):
            continue
        return s[:180]
    return "(无简介)"


def _read_skill_entry(skill_md: Path, source: str) -> SkillEntry | None:
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fm_name, fm_desc = _parse_frontmatter(text)
    name = fm_name or skill_md.parent.name
    desc = fm_desc or _fallback_description(text)
    return SkillEntry(
        name=name,
        description=desc,
        source=source,
        skill_md_path=skill_md,
        skill_dir=skill_md.parent,
    )


def _global_skill_roots() -> list[tuple[Path, str]]:
    roots: list[tuple[Path, str]] = []
    # 1. User-configured custom skill directories via LOCAL_MCP_SKILL_DIRS (colon-separated)
    custom_dirs = os.environ.get("LOCAL_MCP_SKILL_DIRS", "").strip()
    if custom_dirs:
        for raw in custom_dirs.split(os.pathsep):
            cleaned = raw.strip()
            if cleaned:
                roots.append((Path(os.path.expanduser(cleaned)), "custom"))

    # 2. Universal auto-discovery across mainstream AI coding agents (silently skipped if absent)
    roots.extend(
        [
            (HOME_DIR / ".agents" / "skills", "global-agents"),
            (HOME_DIR / ".claude" / "skills", "global-claude"),
            (HOME_DIR / ".codex" / "skills", "global-codex"),
            (HOME_DIR / ".cursor" / "skills", "global-cursor"),
            (HOME_DIR / ".gemini" / "antigravity" / "skills", "global-antigravity"),
            (HOME_DIR / ".gemini" / "skills", "global-gemini"),
            (HOME_DIR / ".gemini" / "config" / "skills", "global-gemini-config"),
        ]
    )
    plugins_dir = HOME_DIR / ".gemini" / "config" / "plugins"
    if plugins_dir.is_dir():
        try:
            for plugin in sorted(plugins_dir.iterdir()):
                if plugin.is_dir() and not plugin.name.startswith("._"):
                    candidate = plugin / "skills"
                    if candidate.is_dir():
                        roots.append((candidate, f"plugin:{plugin.name}"))
        except OSError:
            pass

    bundled_skills = Path(__file__).resolve().parent / "skills"
    if bundled_skills.is_dir():
        roots.append((bundled_skills, "bundled-mcp"))
    roots.append((HOME_DIR / ".gemini" / "antigravity" / "builtin" / "skills", "builtin"))
    return roots


def _scan_skill_root(root: Path, source: str, seen_dirs: set[Path], results: list[SkillEntry]) -> None:
    if not root.is_dir():
        return
    # Support LOCAL_MCP_SKILL_DIRS pointing directly to a single skill directory
    direct_skill_md = root / "SKILL.md"
    if direct_skill_md.is_file():
        try:
            resolved = root.resolve()
        except OSError:
            resolved = root
        if resolved not in seen_dirs:
            parsed = _read_skill_entry(direct_skill_md, source)
            if parsed:
                seen_dirs.add(resolved)
                results.append(parsed)
        return
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return

    for entry in entries:
        if entry.name.startswith("._") or entry.name == ".DS_Store":
            continue
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if skill_md.is_file():
            try:
                resolved = entry.resolve()
            except OSError:
                resolved = entry
            if resolved in seen_dirs:
                continue
            parsed = _read_skill_entry(skill_md, source)
            if parsed:
                seen_dirs.add(resolved)
                results.append(parsed)


def _scan_project_tree(
    base_dir: Path,
    seen_skill_dirs: set[Path],
    skills: list[SkillEntry],
    seen_guides: set[Path],
    guides: list[GuideEntry],
    max_depth: int = 4,
) -> None:
    if not base_dir.is_dir():
        return

    base_depth = len(base_dir.parts)
    for root_str, dirnames, filenames in os.walk(base_dir):
        root_path = Path(root_str)
        depth = len(root_path.parts) - base_depth

        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIR_NAMES and not d.startswith("._")
        )

        if depth <= 3:
            for fname in sorted(filenames):
                if fname.startswith("._"):
                    continue
                if fname.upper() in {"GEMINI.MD", "AGENTS.MD", "CLAUDE.MD"}:
                    fpath = root_path / fname
                    try:
                        resolved = fpath.resolve()
                    except OSError:
                        resolved = fpath
                    if resolved not in seen_guides:
                        seen_guides.add(resolved)
                        rel = str(fpath)
                        try:
                            rel = str(fpath.relative_to(get_default_workspace()))
                        except ValueError:
                            pass
                        guides.append(GuideEntry(name=rel, source="project-guide", file_path=fpath))

        if root_path.name == "skills":
            _scan_skill_root(root_path, "project", seen_skill_dirs, skills)
            dirnames[:] = []
            continue

        if depth >= max_depth:
            dirnames[:] = []


def discover_global_rule_files() -> list[GuideEntry]:
    """Discover global rule files via LOCAL_MCP_RULE_FILES plus universal wildcard patterns in ~."""
    seen: set[Path] = set()
    guides: list[GuideEntry] = []

    def _add(p: Path, src: str) -> None:
        if not p.is_file():
            return
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        if resolved in seen:
            return
        seen.add(resolved)
        guides.append(GuideEntry(name=str(p), source=src, file_path=p))

    # 1. Explicit user-configured rule files (colon-separated)
    custom_rules = os.environ.get("LOCAL_MCP_RULE_FILES", "").strip()
    if custom_rules:
        for raw in custom_rules.split(os.pathsep):
            cleaned = raw.strip()
            if cleaned:
                _add(Path(os.path.expanduser(cleaned)), "custom-rule")

    # 2. Universal wildcard discovery in HOME (~) for CUSTOM-RULES.md, AGENTS*.md, CLAUDE*.md, GEMINI*.md
    for pattern in ("CUSTOM-RULES.md", "AGENTS*.md", "CLAUDE*.md", "GEMINI*.md"):
        try:
            for match in sorted(HOME_DIR.glob(pattern)):
                _add(match, "global-guide")
        except OSError:
            pass

    # 3. Standard agent config subdirectories
    sub_candidates = [
        HOME_DIR / ".gemini" / "GEMINI.md",
        HOME_DIR / ".gemini" / "config" / "GEMINI.md",
        HOME_DIR / ".gemini" / "antigravity" / "GEMINI.md",
        HOME_DIR / ".agents" / "AGENTS.md",
        HOME_DIR / ".claude" / "CLAUDE.md",
    ]
    for gpath in sub_candidates:
        _add(gpath, "global-guide")

    return guides


def find_project_rule_files(project_dir: Path) -> list[Path]:
    """Find rule files directly inside a project root directory."""
    if not project_dir.is_dir():
        return []
    found: list[Path] = []
    try:
        for entry in sorted(project_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file() and entry.name.upper() in {"AGENTS.MD", "CLAUDE.MD", "GEMINI.MD"}:
                found.append(entry)
    except OSError:
        pass
    return found


def discover_all(
    project_path: Path | None = None,
    include_builtin: bool = True,
) -> tuple[list[SkillEntry], list[GuideEntry]]:
    """Discover all global and project skills plus AGENTS.md / CLAUDE.md / GEMINI.md / CUSTOM-RULES.md files."""
    seen_skill_dirs: set[Path] = set()
    skills: list[SkillEntry] = []
    seen_guides: set[Path] = set()
    guides: list[GuideEntry] = []

    for g in discover_global_rule_files():
        try:
            resolved = g.file_path.resolve()
        except OSError:
            resolved = g.file_path
        if resolved not in seen_guides:
            seen_guides.add(resolved)
            guides.append(g)

    scan_root = project_path if project_path is not None else get_default_workspace()
    if scan_root.exists():
        _scan_project_tree(scan_root, seen_skill_dirs, skills, seen_guides, guides)

    for root, source in _global_skill_roots():
        if source == "builtin" and not include_builtin:
            continue
        _scan_skill_root(root, source, seen_skill_dirs, skills)

    return skills, guides
