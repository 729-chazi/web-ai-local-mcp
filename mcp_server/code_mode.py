"""只读「代码模式」隔离沙箱模块（run_readonly_script）。

基于 pydantic-monty（Rust 实现的轻量 Python 沙箱）执行网页 AI 编写的短只读排查脚本：
- 沙箱内部无本地文件系统、无环境变量、无网络访问；
- 仅通过显式白名单外部函数向脚本提供只读查文件、搜代码、取大纲与查代码图谱能力；
- 严格执行超时、内存、递归深度、外部函数调用次数与输出大小硬上限，并对全部读写内容做敏感密钥脱敏与目录越界拦截。
"""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any

from code_graph import run_codegraph_explore
from code_outline import extract_outline
from secrets_guard import is_protected_secret_file, redact_secrets

try:
    from pydantic_monty import (
        CollectString,
        Monty,
        MontyError,
        ResourceLimits,
    )
    _MONTY_AVAILABLE = True
except Exception:
    CollectString = None  # type: ignore[assignment]
    Monty = None  # type: ignore[assignment]
    MontyError = Exception  # type: ignore[assignment,misc]
    ResourceLimits = None  # type: ignore[assignment]
    _MONTY_AVAILABLE = False

_MAX_CODE_CHARS = 16_000
_MAX_OUTPUT_BYTES = 32 * 1024
_MAX_SINGLE_READ_BYTES = 256 * 1024
_MAX_HOST_CALLS = 80
_MAX_LIST_ENTRIES = 300
_MAX_SEARCH_RESULTS = 100
_DEFAULT_TIMEOUT_S = 6.0
_MAX_TIMEOUT_S = 15.0
_DEFAULT_MEMORY_BYTES = 32 * 1024 * 1024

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

_POOL_LOCK = threading.Lock()
_MONTY_POOL: Any = None


def is_code_mode_available() -> bool:
    return _MONTY_AVAILABLE


def _get_monty_pool() -> Any:
    global _MONTY_POOL
    if not _MONTY_AVAILABLE:
        return None
    with _POOL_LOCK:
        if _MONTY_POOL is None:
            pool = Monty(
                min_processes=1,
                max_processes=2,
                checkout_timeout=5.0,
                request_timeout=20.0,
            )
            pool.__enter__()
            _MONTY_POOL = pool
        return _MONTY_POOL


def shutdown_code_mode_pool() -> None:
    """关闭复用的 Monty 沙箱工作进程池（进程退出或热重启时调用）。"""
    global _MONTY_POOL
    with _POOL_LOCK:
        pool = _MONTY_POOL
        _MONTY_POOL = None
    if pool is not None:
        try:
            pool.__exit__(None, None, None)
        except Exception:
            pass


atexit.register(shutdown_code_mode_pool)


_ALLOWED_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}


def _is_sandbox_blocked_file(path: Path) -> bool:
    if is_protected_secret_file(path):
        return True
    name = path.name.lower()
    if name == ".env" or (name.startswith(".env.") and name not in _ALLOWED_ENV_TEMPLATES):
        return True
    return False


def _resolve_scoped_path(root: Path, rel_path: str = "") -> Path:
    """严格将脚本传入的路径限定在 root 目录树内部，拒绝绝对路径逃逸、符号链接越界与受保护密钥文件。"""
    raw = str(rel_path or "").strip()
    resolved_root = root.resolve()
    if not raw or raw == ".":
        return resolved_root
    p = Path(raw)
    if p.is_absolute():
        cand = p.resolve()
    else:
        cand = (resolved_root / p).resolve()
    try:
        cand.relative_to(resolved_root)
    except ValueError as exc:
        raise PermissionError(f"路径越界：只允许访问根目录下文件（{raw}）") from exc
    if _is_sandbox_blocked_file(cand):
        raise PermissionError(f"安全拦截：禁止读取受保护密钥文件（{cand.name}）")
    return cand


def _is_binary_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return b"\x00" in f.read(2048)
    except OSError:
        return True


def _serialize_result_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return repr(value)


def run_readonly_script(
    root_path: Path,
    code: str,
    *,
    inputs: dict[str, Any] | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """在 pydantic-monty 隔离沙箱内执行只读 Python 脚本。"""
    t0 = time.monotonic()
    if not _MONTY_AVAILABLE:
        return {
            "ok": False,
            "error": "当前环境未安装 pydantic-monty，无法启用只读代码模式沙箱（可运行 pip install pydantic-monty 后重启服务）。",
        }

    src = str(code or "").strip()
    if not src:
        return {"ok": False, "error": "code 不能为空，请传入要执行的只读 Python 脚本。"}
    if len(src) > _MAX_CODE_CHARS:
        return {"ok": False, "error": f"脚本过长（>{_MAX_CODE_CHARS} 字符），请精简排查脚本。"}

    resolved_root = root_path.resolve()
    if not resolved_root.exists() or not resolved_root.is_dir():
        return {"ok": False, "error": f"根目录不存在或不是文件夹：{resolved_root}"}

    clamped_timeout = max(1.0, min(float(timeout_s or _DEFAULT_TIMEOUT_S), _MAX_TIMEOUT_S))
    call_counter = {"count": 0}
    read_records: list[tuple[str, int, int]] = []

    def _bump_call(name: str) -> None:
        call_counter["count"] += 1
        if call_counter["count"] > _MAX_HOST_CALLS:
            raise RuntimeError(f"超过单次脚本外部只读调用上限（{_MAX_HOST_CALLS} 次，触发于 {name}）")

    def host_list_files(rel_path: str = "", recursive: bool = False, max_entries: int = 200) -> list[str]:
        _bump_call("list_files")
        target = _resolve_scoped_path(resolved_root, rel_path)
        if not target.exists():
            raise FileNotFoundError(f"目录不存在：{rel_path}")
        if not target.is_dir():
            return [target.relative_to(resolved_root).as_posix()]
        cap = max(1, min(int(max_entries or 200), _MAX_LIST_ENTRIES))
        items: list[str] = []
        if not recursive:
            for entry in sorted(target.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".") and entry.name not in (".env.example", ".gitignore"):
                    continue
                if entry.name in _SKIP_DIR_PARTS or _is_sandbox_blocked_file(entry):
                    continue
                try:
                    rel = entry.resolve().relative_to(resolved_root).as_posix()
                except (ValueError, OSError):
                    continue
                items.append(rel + ("/" if entry.is_dir() else ""))
                if len(items) >= cap:
                    break
            return items
        for dirpath, dirs, filenames in os.walk(target):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIR_PARTS and not d.startswith("."))
            for fn in sorted(filenames):
                if fn.startswith(".") and fn not in (".env.example", ".gitignore"):
                    continue
                fp = Path(dirpath) / fn
                if _is_sandbox_blocked_file(fp):
                    continue
                try:
                    rel = fp.resolve().relative_to(resolved_root).as_posix()
                except (ValueError, OSError):
                    continue
                items.append(rel)
                if len(items) >= cap:
                    return items
        return items

    def host_read_text(rel_path: str, start_line: int = 1, end_line: int = 0) -> str:
        _bump_call("read_text")
        target = _resolve_scoped_path(resolved_root, rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"文件不存在：{rel_path}")
        if target.stat().st_size > _MAX_SINGLE_READ_BYTES * 8:
            raise ValueError(f"文件过大（>{_MAX_SINGLE_READ_BYTES * 8 // 1024} KB），请缩小范围")
        if _is_binary_file(target):
            raise ValueError(f"跳过二进制文件：{rel_path}")
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        if total == 0:
            return ""
        s = max(1, int(start_line or 1))
        e = total if (not end_line or int(end_line) <= 0) else min(total, int(end_line))
        if e < s:
            return ""
        chunk = "\n".join(lines[s - 1 : e])
        safe = redact_secrets(chunk)
        encoded = safe.encode("utf-8")
        if len(encoded) > _MAX_SINGLE_READ_BYTES:
            safe = encoded[:_MAX_SINGLE_READ_BYTES].decode("utf-8", errors="ignore")
        read_records.append((str(target), s, e))
        return safe

    def host_search_text(
        query: str,
        rel_path: str = "",
        is_regex: bool = False,
        file_glob: str = "",
        max_results: int = 60,
    ) -> list[dict[str, Any]]:
        _bump_call("search_text")
        q = str(query or "")
        if not q:
            return []
        target = _resolve_scoped_path(resolved_root, rel_path)
        if not target.exists():
            return []
        cap = max(1, min(int(max_results or 60), _MAX_SEARCH_RESULTS))
        hits: list[dict[str, Any]] = []
        rg = shutil.which("rg")
        if rg:
            cmd = [
                rg,
                "-n",
                "--no-heading",
                "--color",
                "never",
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
            ]
            if not is_regex:
                cmd.append("-F")
            if file_glob and isinstance(file_glob, str):
                clean_glob = file_glob.strip()
                if clean_glob and not clean_glob.startswith("-") and "\n" not in clean_glob and "\x00" not in clean_glob:
                    cmd.extend(["--glob", clean_glob])
            cmd.extend(["--", q, str(target)])
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=min(5.0, clamped_timeout),
                    check=False,
                )
                if proc.returncode in (0, 1):
                    for ln in proc.stdout.splitlines():
                        parts = ln.split(":", 2)
                        if len(parts) < 3:
                            continue
                        fp = Path(parts[0])
                        if _is_sandbox_blocked_file(fp):
                            continue
                        try:
                            rel = fp.resolve().relative_to(resolved_root).as_posix()
                            line_no = int(parts[1])
                        except (ValueError, OSError):
                            continue
                        hits.append(
                            {
                                "file": rel,
                                "line": line_no,
                                "text": redact_secrets(parts[2].strip())[:240],
                            }
                        )
                        if len(hits) >= cap:
                            break
                    return hits
            except (OSError, subprocess.TimeoutExpired):
                pass

        # Pure-Python fallback
        pat = re.compile(q) if is_regex else None
        files_to_scan = [target] if target.is_file() else []
        if target.is_dir():
            for dirpath, dirs, filenames in os.walk(target):
                dirs[:] = [d for d in dirs if d not in _SKIP_DIR_PARTS and not d.startswith(".")]
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    if file_glob and not fp.match(file_glob):
                        continue
                    files_to_scan.append(fp)
        for fp in files_to_scan:
            if _is_sandbox_blocked_file(fp) or _is_binary_file(fp):
                continue
            try:
                rel = fp.resolve().relative_to(resolved_root).as_posix()
                lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            except (ValueError, OSError):
                continue
            for idx, line in enumerate(lines, start=1):
                matched = bool(pat.search(line)) if pat is not None else (q in line)
                if matched:
                    hits.append({"file": rel, "line": idx, "text": redact_secrets(line.strip())[:240]})
                    if len(hits) >= cap:
                        return hits
        return hits

    def host_file_outline(rel_path: str) -> list[dict[str, Any]]:
        _bump_call("file_outline")
        target = _resolve_scoped_path(resolved_root, rel_path)
        if not target.is_file() or _is_binary_file(target):
            return []
        text = target.read_text(encoding="utf-8", errors="replace")
        try:
            _, syms, _ = extract_outline(target, text, max_symbols=200)
        except (SyntaxError, ValueError, RecursionError):
            return []
        return [
            {
                "kind": s.kind,
                "name": s.name,
                "start_line": s.start_line,
                "end_line": s.end_line,
                "depth": s.depth,
                "signature": s.signature,
            }
            for s in syms
        ]

    def host_codegraph(query: str, max_files: int = 4) -> str:
        _bump_call("codegraph")
        res = run_codegraph_explore(
            resolved_root,
            str(query or ""),
            max_files=max(1, min(int(max_files or 4), 8)),
            auto_init=False,
            timeout_s=min(6.0, clamped_timeout),
        )
        if res.get("ok"):
            return str(res.get("output") or "")
        return f"ERROR: {res.get('error') or 'codegraph unavailable'}"

    external_lookup = {
        "list_files": host_list_files,
        "read_text": host_read_text,
        "search_text": host_search_text,
        "file_outline": host_file_outline,
        "codegraph": host_codegraph,
    }

    safe_inputs: dict[str, Any] = {}
    if isinstance(inputs, dict):
        for k, v in list(inputs.items())[:20]:
            ks = str(k).strip()
            if ks and ks.isidentifier():
                safe_inputs[ks] = v

    pool = _get_monty_pool()
    limits = ResourceLimits(
        max_feed_duration_secs=clamped_timeout,
        max_turn_duration_secs=min(clamped_timeout, 5.0),
        max_memory=_DEFAULT_MEMORY_BYTES,
        max_recursion_depth=64,
        max_suspensions=min(_MAX_HOST_CALLS + 16, 120),
        max_total_sleep_secs=0.0,
    )
    buf = CollectString(max_bytes=_MAX_OUTPUT_BYTES)
    try:
        with pool.checkout(limits=limits) as session:
            result_val = session.feed_run(
                src,
                inputs=safe_inputs or None,
                external_lookup=external_lookup,
                print_callback=buf,
            )
    except MontyError as exc:
        if type(exc).__name__ in ("MontyCrashedError", "MontyDisconnectError", "MontyShutdown", "MontyConnectError"):
            shutdown_code_mode_pool()
        elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "error": redact_secrets(f"沙箱执行错误（{type(exc).__name__}）：{exc}"),
            "stdout": redact_secrets(buf.output),
            "host_calls": call_counter["count"],
            "elapsed_ms": elapsed_ms,
        }
    except Exception as exc:
        shutdown_code_mode_pool()
        elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "error": redact_secrets(f"沙箱运行异常：{exc}"),
            "stdout": redact_secrets(buf.output),
            "host_calls": call_counter["count"],
            "elapsed_ms": elapsed_ms,
        }

    elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
    stdout_text = redact_secrets(buf.output)
    val_text = redact_secrets(_serialize_result_value(result_val))
    combined = stdout_text
    if val_text:
        combined = (combined.rstrip("\n") + "\n\n[返回值]\n" + val_text) if combined.strip() else val_text
    encoded = combined.encode("utf-8")
    truncated = False
    if len(encoded) > _MAX_OUTPUT_BYTES:
        combined = encoded[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore") + "\n... (输出已达 32 KB 上限)"
        truncated = True

    return {
        "ok": True,
        "output": combined or "(脚本执行完成，无输出)",
        "host_calls": call_counter["count"],
        "elapsed_ms": elapsed_ms,
        "truncated": truncated,
        "read_records": read_records,
    }
