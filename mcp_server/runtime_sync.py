"""Minimal-privilege runtime code sync from a configured local source repo to BASE_DIR.

Security invariants:
- Explicitly opt-in via LOCAL_MCP_SYNC_SOURCE_DIR (disabled when unset).
- Destination is always the live server's own BASE_DIR (never arbitrary paths).
- Only files in RUNTIME_SYNC_ALLOWLIST may be synced; secrets, .env, launcher scripts,
  rules, and runtime data are structurally excluded.
- Rejects symlinks on both source and destination sides and validates Python / JS syntax
  before atomically replacing any changed file.
"""

from __future__ import annotations

import os
import py_compile
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

RUNTIME_SYNC_ALLOWLIST: frozenset[str] = frozenset(
    {
        "activity_monitor.py",
        "activity_scope.py",
        "checkpoints.py",
        "code_graph.py",
        "code_outline.py",
        "delegate_records.py",
        "headless_resume.py",
        "hooks_engine.py",
        "interactive_handoff.py",
        "local_subagent.py",
        "mcp_server/__init__.py",
        "mcp_server/code_mode.py",
        "mcp_server/context_pack.py",
        "mcp_server/diagnostics.py",
        "mcp_server/doctor.py",
        "mcp_server/file_utils.py",
        "mcp_server/read_cache.py",
        "mcp_server/runtime_sync.py",
        "mcp_server/session_budget.py",
        "mcp_server/work_gate_tool.py",
        "orchestrator/__init__.py",
        "orchestrator/guard.py",
        "orchestrator/redteam.py",
        "orchestrator/sibling_radar.py",
        "project_memory.py",
        "remote_view.py",
        "safety.py",
        "sandbox_mac.py",
        "scripts/capture-web-page.mjs",
        "scripts/delegate-to-gemini.py",
        "scripts/delegate_explore.py",
        "scripts/gemini-mcp-auto-resume.user.js",
        "scripts/headless-resume-worker.mjs",
        "secrets_guard.py",
        "server.py",
        "skills_scanner.py",
        "static/activity.html",
        "task_bus.py",
        "web_capture.py",
    }
)

# Controlled single-level subdirectory sync rules: (dir_rel_prefix, required_suffix).
# Only plain non-hidden filenames directly inside these directories are allowed.
RUNTIME_SYNC_DIR_RULES: tuple[tuple[str, str], ...] = (
    ("mcp_server", ".py"),
    ("orchestrator", ".py"),
    ("scripts/worker", ".mjs"),
)
_SAFE_CHILD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def is_allowed_sync_relpath(rel_path: str) -> bool:
    """Return True iff rel_path matches RUNTIME_SYNC_ALLOWLIST or a controlled subdir rule."""
    rel = str(rel_path or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return False
    if rel in RUNTIME_SYNC_ALLOWLIST:
        return True
    for dir_prefix, suffix in RUNTIME_SYNC_DIR_RULES:
        prefix = f"{dir_prefix}/"
        if rel.startswith(prefix):
            child = rel[len(prefix) :]
            if "/" not in child and child.endswith(suffix) and _SAFE_CHILD_NAME_RE.match(child):
                return True
    return False


def discover_sync_files(src_root: Path | None = None) -> list[str]:
    """Return sorted allowlisted files plus any valid regular files in controlled subdirs."""
    items: set[str] = set(RUNTIME_SYNC_ALLOWLIST)
    if src_root is not None:
        for dir_prefix, suffix in RUNTIME_SYNC_DIR_RULES:
            sub = src_root / dir_prefix
            if sub.is_symlink() or not sub.is_dir():
                continue
            try:
                for child in sub.iterdir():
                    name = child.name
                    if not name.endswith(suffix) or not _SAFE_CHILD_NAME_RE.match(name):
                        continue
                    rel = f"{dir_prefix}/{name}"
                    if is_allowed_sync_relpath(rel):
                        items.add(rel)
            except OSError:
                continue
    return sorted(items)


def iter_runtime_python_files(runtime_dir: Path) -> list[Path]:
    """Return existing allowlisted Python files under runtime_dir for pre-restart syntax checks."""
    out: list[Path] = []
    for rel in discover_sync_files(runtime_dir):
        if not rel.endswith(".py"):
            continue
        p = runtime_dir / rel
        if p.is_file() and not p.is_symlink():
            out.append(p)
    return out


def resolve_sync_source_dir(
    runtime_dir: Path,
    raw_source: str | None = None,
) -> tuple[Path | None, str | None, str]:
    """Validate and resolve the configured sync source directory."""
    raw = (
        raw_source
        if raw_source is not None
        else os.environ.get("LOCAL_MCP_SYNC_SOURCE_DIR", "")
    ).strip()
    if not raw:
        return (
            None,
            "sync_source_not_configured",
            "未配置 LOCAL_MCP_SYNC_SOURCE_DIR，本机同步接口默认关闭。",
        )

    expanded = Path(os.path.expanduser(raw))
    if expanded.is_symlink():
        return None, "source_invalid", "同步源目录不能是符号链接。"
    try:
        src_root = expanded.resolve(strict=True)
    except OSError:
        return None, "source_invalid", "同步源目录不存在或不可访问。"

    if not src_root.is_dir():
        return None, "source_invalid", "同步源路径不是目录。"

    try:
        runtime_root = runtime_dir.resolve(strict=True)
    except OSError:
        return None, "source_invalid", "运行目录不可访问。"

    if src_root == runtime_root:
        return None, "source_invalid", "同步源目录不能与当前运行目录相同。"

    marker = src_root / "server.py"
    if marker.is_symlink() or not marker.is_file():
        return None, "source_invalid", "同步源目录缺少有效的 server.py。"

    return src_root, None, ""


def select_sync_files(
    requested_files: list[str] | None,
    src_root: Path | None = None,
) -> tuple[list[str], str | None, str]:
    """Validate requested relative paths strictly against allowlist & controlled subdir rules."""
    if requested_files is None:
        return discover_sync_files(src_root), None, ""
    if not isinstance(requested_files, list) or not requested_files:
        return [], "invalid_file", "files 必须是非空相对路径列表。"

    selected: list[str] = []
    seen: set[str] = set()
    for item in requested_files:
        if not isinstance(item, str):
            return [], "invalid_file", "files 中存在非字符串路径。"
        rel = item.strip().replace("\\", "/")
        if not is_allowed_sync_relpath(rel):
            return [], "invalid_file", f"文件不在运行时同步白名单中：{rel or '<empty>'}"
        if rel not in seen:
            seen.add(rel)
            selected.append(rel)
    return selected, None, ""


def _has_symlink_component(root: Path, rel_path: str) -> bool:
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _read_regular_file_nofollow(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not_regular_file")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            return f.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _validate_source_file_syntax(src_bytes: bytes, rel_path: str) -> str | None:
    suffix = Path(rel_path).suffix.lower()
    if suffix == ".py":
        try:
            with tempfile.TemporaryDirectory(prefix="mcp_sync_chk_") as tmpdir:
                tmp_src = os.path.join(tmpdir, "check.py")
                tmp_pyc = os.path.join(tmpdir, "check.pyc")
                with open(tmp_src, "wb") as f:
                    f.write(src_bytes)
                py_compile.compile(tmp_src, cfile=tmp_pyc, doraise=True)
        except Exception as exc:
            return f"{rel_path} Python 语法检查失败：{exc}"
    elif suffix in (".mjs", ".js"):
        node_bin = shutil.which("node")
        if node_bin:
            try:
                with tempfile.TemporaryDirectory(prefix="mcp_sync_chk_") as tmpdir:
                    tmp_js = os.path.join(tmpdir, f"check{suffix}")
                    with open(tmp_js, "wb") as f:
                        f.write(src_bytes)
                    proc = subprocess.run(
                        [node_bin, "--check", tmp_js],
                        shell=False,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
            except Exception as exc:
                return f"{rel_path} Node 语法检查异常：{exc}"
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                brief = detail[0][:160] if detail else f"exit={proc.returncode}"
                return f"{rel_path} JS 语法检查失败：{brief}"
    return None


def _atomic_write_bytes(dst_path: Path, data: bytes, mode: int) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.parent / f".{dst_path.name}.sync.{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp_path), flags, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst_path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def sync_runtime_files(
    runtime_dir: Path,
    *,
    source_dir: str | None = None,
    requested_files: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely sync allowlisted runtime files from LOCAL_MCP_SYNC_SOURCE_DIR into runtime_dir."""
    src_root, err_code, err_msg = resolve_sync_source_dir(runtime_dir, raw_source=source_dir)
    if err_code or src_root is None:
        return {"ok": False, "error": err_code or "source_invalid", "message": err_msg}

    selected, file_err, file_msg = select_sync_files(requested_files, src_root=src_root)
    if file_err:
        return {"ok": False, "error": file_err, "message": file_msg}

    runtime_root = runtime_dir.resolve()
    explicit_request = requested_files is not None

    staged: list[tuple[str, Path, bytes, int]] = []
    unchanged: list[str] = []
    skipped_missing: list[str] = []

    for rel in selected:
        src_path = src_root / rel
        if _has_symlink_component(src_root, rel):
            return {"ok": False, "error": "unsafe_path", "message": f"源路径包含符号链接，已拒绝：{rel}"}
        if not src_path.exists():
            if explicit_request:
                return {"ok": False, "error": "source_file_missing", "message": f"源目录中不存在该文件：{rel}"}
            skipped_missing.append(rel)
            continue

        try:
            src_resolved = src_path.resolve(strict=True)
            src_resolved.relative_to(src_root)
            src_bytes = _read_regular_file_nofollow(src_path)
            src_mode = stat.S_IMODE(src_path.lstat().st_mode)
        except Exception:
            return {"ok": False, "error": "unsafe_path", "message": f"源文件不可读或不是常规文件：{rel}"}

        dst_path = runtime_root / rel
        if _has_symlink_component(runtime_root, rel):
            return {"ok": False, "error": "unsafe_path", "message": f"目标路径包含符号链接，已拒绝：{rel}"}
        try:
            dst_path.parent.resolve().relative_to(runtime_root)
        except ValueError:
            return {"ok": False, "error": "unsafe_path", "message": f"目标路径越界，已拒绝：{rel}"}

        dst_bytes: bytes | None = None
        if dst_path.exists():
            try:
                dst_bytes = _read_regular_file_nofollow(dst_path)
            except Exception:
                return {"ok": False, "error": "unsafe_path", "message": f"目标文件不可读或不是常规文件：{rel}"}

        if dst_bytes is not None and dst_bytes == src_bytes:
            unchanged.append(rel)
            continue

        syntax_err = _validate_source_file_syntax(src_bytes, rel)
        if syntax_err:
            return {"ok": False, "error": "syntax_error", "message": syntax_err}

        mode = 0o755 if (src_mode & 0o111) else 0o644
        staged.append((rel, dst_path, src_bytes, mode))

    updated: list[str] = []
    if not dry_run:
        for rel, dst_path, src_bytes, mode in staged:
            _atomic_write_bytes(dst_path, src_bytes, mode)
            if _read_regular_file_nofollow(dst_path) != src_bytes:
                return {"ok": False, "error": "verify_failed", "message": f"写入后校验不一致：{rel}"}
            updated.append(rel)
    else:
        updated = [rel for rel, _, _, _ in staged]

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "updated": updated,
        "unchanged": unchanged,
        "skipped_missing": skipped_missing,
    }
