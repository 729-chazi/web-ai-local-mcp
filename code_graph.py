"""只读代码图谱桥接模块：通过安全只读子进程调用本机 codegraph CLI 绝对路径。

零新增第三方依赖；仅在受控 Git 仓库下支持懒初始化与超时平滑回退。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

from secrets_guard import redact_secrets

_MAX_EXPLORE_BYTES = 48 * 1024
_DEFAULT_EXPLORE_TIMEOUT_S = 20.0
_DEFAULT_INIT_TIMEOUT_S = 45.0
_DEFAULT_CALLERS_TIMEOUT_S = 4.0
_MAX_QUERY_CHARS = 500
_SKIP_PATH_PARTS = {
    "node_modules",
    ".git",
    ".build",
    "dist",
    "build",
    "__pycache__",
    ".venv",
    "venv",
    ".codegraph",
}


def _default_path_env() -> str:
    home = Path.home()
    return ":".join(
        [
            "/usr/local/bin",
            "/opt/homebrew/bin",
            str(home / ".local" / "bin"),
            str(home / ".npm-global" / "bin"),
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )


def resolve_codegraph_command() -> list[str] | None:
    """解析本机 codegraph 绝对可执行命令（优先绝对 node + npm-shim 路径，禁止 shell 展开）。"""
    env_override = str(os.environ.get("LOCAL_MCP_CODEGRAPH_BIN") or "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        try:
            p = p.resolve()
        except OSError:
            pass
        if p.is_absolute() and p.is_file() and os.access(p, os.X_OK):
            return [str(p)]

    home = Path.home()
    node_candidates = [
        Path("/usr/local/bin/node"),
        Path("/opt/homebrew/bin/node"),
    ]
    shim_candidates = [
        home / ".npm-global" / "lib" / "node_modules" / "@colbymchenry" / "codegraph" / "npm-shim.js",
        Path("/usr/local/lib/node_modules/@colbymchenry/codegraph/npm-shim.js"),
        Path("/opt/homebrew/lib/node_modules/@colbymchenry/codegraph/npm-shim.js"),
    ]
    node_bin = next((n for n in node_candidates if n.is_file() and os.access(n, os.X_OK)), None)
    if node_bin is not None:
        for shim in shim_candidates:
            if shim.is_file():
                return [str(node_bin.resolve()), str(shim.resolve())]

    bin_candidates = [
        home / ".npm-global" / "bin" / "codegraph",
        home / ".local" / "bin" / "codegraph",
        Path("/usr/local/bin/codegraph"),
        Path("/opt/homebrew/bin/codegraph"),
    ]
    for cand in bin_candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand.resolve())]

    found = shutil.which("codegraph", path=_default_path_env())
    if found:
        fp = Path(found)
        if fp.is_absolute() and fp.is_file():
            return [str(fp)]
    return None


def _build_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    existing_path = env.get("PATH", "")
    parts = [p for p in _default_path_env().split(":") if p]
    for p in existing_path.split(":"):
        if p and p not in parts:
            parts.append(p)
    env["PATH"] = ":".join(parts)
    env["NO_COLOR"] = "1"
    env["CODEGRAPH_TELEMETRY"] = "0"
    return env


def find_git_root(target: Path) -> Path | None:
    """向上查找包含 .git 的仓库根目录（最多 15 层）。"""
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


def has_codegraph_index(project_root: Path) -> bool:
    return (project_root / ".codegraph" / "codegraph.db").is_file()


def _is_safe_init_root(repo_root: Path) -> bool:
    """禁止对系统根目录或用户主目录执行自动建索引。"""
    try:
        resolved = repo_root.resolve()
    except OSError:
        return False
    if resolved == Path("/") or resolved == Path.home().resolve():
        return False
    return (resolved / ".git").exists()


def ensure_codegraph_index(
    repo_root: Path,
    *,
    auto_init: bool = True,
    init_timeout_s: float = _DEFAULT_INIT_TIMEOUT_S,
) -> tuple[bool, bool, str]:
    """确保目标仓库存在 .codegraph 索引。

    返回 (ready, did_auto_init, message)。
    """
    if has_codegraph_index(repo_root):
        return True, False, ""
    if not auto_init:
        return False, False, f"目标目录 {repo_root} 尚未建立 .codegraph 索引（已关闭自动初始化）。"
    if not _is_safe_init_root(repo_root):
        return False, False, f"目标目录 {repo_root} 不是受控 Git 仓库，跳过自动建索引。"

    cmd = resolve_codegraph_command()
    if not cmd:
        return False, False, "本机未找到 codegraph 可执行文件。"

    resolved_root = repo_root.resolve()
    try:
        proc = subprocess.run(
            [*cmd, "init", "--yes", "--local-only", str(resolved_root)],
            cwd=str(resolved_root),
            env=_build_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(5.0, float(init_timeout_s)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, False, f"自动建立 codegraph 索引超时（>{int(init_timeout_s)}s），请回退使用 search_files。"
    except OSError as exc:
        return False, False, redact_secrets(f"启动 codegraph 建索引失败：{exc}")

    if proc.returncode == 0 and has_codegraph_index(resolved_root):
        return True, True, ""
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    tail = redact_secrets(detail[-1][:200]) if detail else f"exit={proc.returncode}"
    return False, False, f"自动建立 codegraph 索引失败（{tail}），请回退使用 search_files。"


def run_codegraph_explore(
    target_path: Path,
    query: str,
    *,
    max_files: int = 4,
    auto_init: bool = True,
    timeout_s: float = _DEFAULT_EXPLORE_TIMEOUT_S,
    init_timeout_s: float = _DEFAULT_INIT_TIMEOUT_S,
) -> dict[str, Any]:
    """执行只读代码图谱探索，返回定义位置、源码片段、上下游调用链与影响面。"""
    clean_query = " ".join(str(query or "").strip().split())
    if not clean_query:
        return {"ok": False, "error": "query 不能为空，请传入符号名或要探索的问题。"}
    if len(clean_query) > _MAX_QUERY_CHARS:
        clean_query = clean_query[:_MAX_QUERY_CHARS]

    cmd = resolve_codegraph_command()
    if not cmd:
        return {
            "ok": False,
            "error": "本机未找到 codegraph 可执行文件，请回退使用 search_files / read_file。",
        }

    base_dir = target_path if target_path.is_dir() else target_path.parent
    if has_codegraph_index(base_dir):
        project_root = base_dir
    else:
        git_root = find_git_root(base_dir)
        project_root = git_root if git_root is not None else base_dir

    ready, did_init, init_msg = ensure_codegraph_index(
        project_root,
        auto_init=auto_init,
        init_timeout_s=init_timeout_s,
    )
    if not ready:
        return {
            "ok": False,
            "root": str(project_root),
            "auto_initialized": False,
            "error": redact_secrets(init_msg),
        }

    capped_files = max(1, min(int(max_files or 4), 10))
    resolved_root = project_root.resolve()
    try:
        proc = subprocess.run(
            [*cmd, "explore", "-p", str(resolved_root), "--max-files", str(capped_files), "--", clean_query],
            cwd=str(resolved_root),
            env=_build_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(3.0, float(timeout_s)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "root": str(resolved_root),
            "auto_initialized": did_init,
            "error": f"codegraph explore 查询超时（>{int(timeout_s)}s），请缩小查询词或回退使用 search_files。",
        }
    except OSError as exc:
        return {
            "ok": False,
            "root": str(resolved_root),
            "auto_initialized": did_init,
            "error": redact_secrets(f"调用 codegraph explore 失败：{exc}"),
        }

    if proc.returncode != 0:
        err_lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = redact_secrets(err_lines[-1][:240]) if err_lines else f"exit={proc.returncode}"
        return {
            "ok": False,
            "root": str(resolved_root),
            "auto_initialized": did_init,
            "error": f"codegraph explore 执行失败（{tail}），可回退使用 search_files。",
        }

    raw_output = (proc.stdout or "").strip()
    if not raw_output:
        return {
            "ok": False,
            "root": str(resolved_root),
            "auto_initialized": did_init,
            "error": f"codegraph 未找到与「{redact_secrets(clean_query)}」相关的符号，建议改用 search_files 补充检索。",
        }

    safe_output = redact_secrets(raw_output)
    encoded = safe_output.encode("utf-8")
    if len(encoded) > _MAX_EXPLORE_BYTES:
        safe_output = encoded[:_MAX_EXPLORE_BYTES].decode("utf-8", errors="ignore") + "\n... (输出已达 48 KB 上限)"

    return {
        "ok": True,
        "root": str(resolved_root),
        "auto_initialized": did_init,
        "output": safe_output,
    }


def _normalize_repo_rel_path(repo_root: Path, raw_path: str) -> str:
    """将 codegraph 返回的文件路径统一归一化为相对 repo_root 的 POSIX 路径。"""
    p = Path(raw_path)
    try:
        abs_p = p.resolve() if p.is_absolute() else (repo_root / p).resolve()
        return abs_p.relative_to(repo_root.resolve()).as_posix()
    except (ValueError, OSError):
        return os.path.normpath(raw_path).replace("\\", "/")


def query_codegraph_callers(
    repo_root: Path,
    target: Path,
    symbols: list[str],
    *,
    max_refs: int = 5,
    timeout_s: float = _DEFAULT_CALLERS_TIMEOUT_S,
) -> list[str] | None:
    """面向 sibling_radar 的高速只读调用点查询。

    仅在已有 .codegraph 索引时执行（绝不在热路径触发建索引），
    多个符号共享同一个总超时预算：
    - 正常查完且确实无外部调用时返回空列表 []（不误触发 git grep 文本回退）；
    - 无索引、命令异常、超时或部分符号失败且未拿到任何命中时返回 None，由调用方平滑回退到 git grep。
    """
    if not has_codegraph_index(repo_root):
        return None
    cmd = resolve_codegraph_command()
    if not cmd:
        return None

    resolved_root = repo_root.resolve()
    try:
        target_rel = target.resolve().relative_to(resolved_root).as_posix()
    except (ValueError, OSError):
        target_rel = os.path.normpath(target.name)

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    hits: list[str] = []
    seen_keys: set[str] = set()
    had_success = False
    had_error = False
    for sym in symbols:
        if len(hits) >= max_refs:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            return hits if hits else None
        try:
            proc = subprocess.run(
                [*cmd, "callers", "-p", str(resolved_root), "-l", str(max(max_refs * 2, 10)), "--json", "--", sym],
                cwd=str(resolved_root),
                env=_build_subprocess_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=remaining,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return hits if hits else None
        if proc.returncode != 0:
            had_error = True
            continue
        try:
            payload = json.loads(proc.stdout or "")
        except ValueError:
            had_error = True
            continue
        if not isinstance(payload, dict) or "error" in payload:
            had_error = True
            continue
        if "callers" not in payload or not isinstance(payload["callers"], list):
            had_error = True
            continue
        callers = payload["callers"]
        had_success = True
        for item in callers:
            if len(hits) >= max_refs:
                break
            if not isinstance(item, dict):
                continue
            raw_file = str(item.get("filePath") or "").strip()
            if not raw_file:
                continue
            rel_file = _normalize_repo_rel_path(resolved_root, raw_file)
            if not rel_file or os.path.normcase(rel_file) == os.path.normcase(target_rel):
                continue
            if any(part in _SKIP_PATH_PARTS for part in Path(rel_file).parts):
                continue
            lines = item.get("lines")
            if isinstance(lines, list) and lines:
                line_no = str(lines[0])
            else:
                line_no = str(item.get("startLine") or 1)
            dedup_key = f"{rel_file}:{line_no}:{sym}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            caller_name = redact_secrets(str(item.get("name") or "").strip())
            rels = item.get("relationships")
            rel_label = ""
            if isinstance(rels, list) and rels:
                rel_label = f" [{','.join(str(r) for r in rels[:2])}]"
            caller_part = f" <- {caller_name}{rel_label}" if caller_name else ""
            hits.append(f"{rel_file}:{line_no} ({sym}{caller_part})")

    if hits:
        return hits
    if had_success and not had_error:
        return []
    return None
