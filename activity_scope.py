"""Side-effect-free project identity shared by activity and delegation receipts."""
from __future__ import annotations
import hashlib
import os
import re
import stat
from pathlib import Path
from secrets_guard import redact_secrets

def infer_project_identity(workspace: Path, *paths: str) -> tuple[str, str] | None:
    """Infer a stable project/repo group key from file paths or working directory.

    Gemini Web uses stateless per-call MCP connections, so grouping by inferred
    project/repository keeps parallel chats cleanly separated without creating a
    new tab on every tool call.
    """
    ws = workspace
    try:
        ws = ws.resolve()
    except (OSError, RuntimeError):
        return None
    workspace_hint = None
    # A project explicitly selected as the workspace is still a project. A
    # general parent of many projects remains the common workspace group.
    try:
        root_project = (ws.name, os.path.normcase(str(ws))) if (ws / ".git").exists() else None
    except OSError:
        root_project = None
    for raw in paths:
        if not raw:
            continue
        try:
            p = Path(raw)
            if not p.is_absolute():
                continue
            # Resolve aliases before testing ancestry so a symlink under one
            # project never causes another project's event to be misclassified.
            try:
                p = p.resolve()
            except (OSError, RuntimeError):
                continue
            if not p.is_relative_to(ws):
                continue

            rel = p.relative_to(ws)
            if not rel.parts or (len(rel.parts) == 1 and not p.is_dir()):
                workspace_hint = root_project or ("工作区通用", os.path.normcase(str(ws)))
                continue

            # Trim internal build/worktree subpaths (e.g. Project/.build/wt/branch -> Project)
            clean_parts: list[str] = []
            for part in rel.parts:
                if part in {".build", ".worktrees", "DerivedData", "node_modules", ".git"}:
                    break
                clean_parts.append(part)
            if not clean_parts:
                clean_parts = [rel.parts[0]]

            # Walk TOP-DOWN inside DEFAULT_WORKSPACE with strict priority:
            # 1) outermost .git (true repo boundary, avoids category-folder rule files shadowing sub-repos)
            # 2) outermost rule file (AGENTS.md / GEMINI.md / CLAUDE.md)
            # 3) outermost package/Xcode marker (package.json / pyproject.toml / *.xcodeproj)
            # Stop before descending into dependency/build dirs or symlinks.
            skip_dirs = {
                "node_modules",
                ".venv",
                "venv",
                "Pods",
                "DerivedData",
                "build",
                "dist",
                ".git",
            }
            rule_markers = ("AGENTS.md", "GEMINI.md", "CLAUDE.md")
            secondary_markers = ("package.json", "pyproject.toml")

            cur = ws
            rule_hit: Path | None = None
            secondary_hit: Path | None = None
            for part in clean_parts:
                if part in skip_dirs:
                    break
                nxt = cur / part
                try:
                    if nxt.is_symlink() or not nxt.is_dir():
                        break
                except OSError:
                    break
                cur = nxt
                try:
                    if (cur / ".git").exists():
                        return cur.name, os.path.normcase(str(cur))
                    if not rule_hit and any((cur / m).exists() for m in rule_markers):
                        rule_hit = cur
                    if not secondary_hit and (
                        any((cur / m).exists() for m in secondary_markers)
                        or any(cur.glob("*.xcodeproj"))
                    ):
                        secondary_hit = cur
                except OSError:
                    break

            if rule_hit:
                return rule_hit.name, os.path.normcase(str(rule_hit))
            if secondary_hit:
                return secondary_hit.name, os.path.normcase(str(secondary_hit))

            if root_project is not None:
                return root_project

            top = clean_parts[0]
            if top and not top.startswith("."):
                return top, os.path.normcase(str(ws / top))
        except Exception:
            continue

    return workspace_hint


def _scope_digest(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8", errors="surrogatepass")).hexdigest()


def project_activity_key(identity: tuple[str, str]) -> str:
    label, canonical = identity
    if label == "工作区通用":
        return label
    safe_label = re.sub(r"[\x00-\x1f\x7f/\\]", " ", redact_secrets(label)).strip()[:100] or "项目"
    # Deterministic canonical root, no basename collision, no secret/local path
    # in the key. Unlike in-memory counters this works across restart/hot switch.
    return f"project:{_scope_digest(canonical)}:{safe_label}"



def registered_delegate_group(workspace: Path, cwd: Path, unassigned: str) -> str:
    """For a validated delegate cwd only: freeze a canonical external Git root.

    Ordinary file/command grouping remains restricted to the configured workspace.
    No changes to workspace permissions, Gate scope, or task authorization.
    """
    try:
        if not cwd.is_absolute() or cwd.resolve(strict=True) != cwd or not cwd.is_dir():
            return unassigned
        cwd_info = cwd.stat()
        identity = infer_project_identity(workspace, str(cwd))
        if identity is not None:
            return project_activity_key(identity)
        if cwd.is_relative_to(workspace.resolve(strict=True)):
            return unassigned
        home = Path.home().resolve()
        for root in (cwd, *cwd.parents):
            if root == root.parent or root == home:
                break
            marker = root / ".git"
            if marker.is_symlink():
                continue
            # Recognize a Git directory or standard worktree gitfile. Do not
            # follow its gitdir target, read config, or execute Git commands.
            if marker.is_dir():
                if not (marker / "HEAD").is_file():
                    continue
            elif marker.is_file():
                fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                with os.fdopen(fd, "rb") as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode) or handle.read(7) != b"gitdir:":
                        continue
            else:
                continue
            root_info = root.stat()
            if root.resolve(strict=True) != root or cwd.resolve(strict=True) != cwd:
                return unassigned
            after_root, after_cwd = root.stat(), cwd.stat()
            if ((root_info.st_dev, root_info.st_ino) != (after_root.st_dev, after_root.st_ino)
                    or (cwd_info.st_dev, cwd_info.st_ino) != (after_cwd.st_dev, after_cwd.st_ino)):
                return unassigned
            return project_activity_key((root.name, os.path.normcase(str(root))))
    except (OSError, ValueError, RuntimeError):
        pass
    return unassigned
