"""多语言秒级只读编译器诊断模块（check_diagnostics）。

支持：
- Swift：先跑瞬时 swiftc -parse 抓语法错误；若工程存在 buildServer.json 或 Package.swift 且本机有 sourcekit-lsp，
  使用带空闲自动回收的项目级 LSP 进程池获取 textDocument/publishDiagnostics 语义类型检查诊断；无索引时平滑回退 swiftc -parse。
- Python：进程内 ast.parse + compile 毫秒级检查。
- JSON：进程内 json.loads 精确行列报错。
- JavaScript（.js/.mjs/.cjs）：node --check 语法检查。
- TypeScript（.ts/.tsx/.mts/.cts）：若项目存在 tsconfig.json 与 tsc，则执行只读 tsc --noEmit 并按目标文件过滤结果。

所有子进程均使用 shell=False，严格跳过受保护密钥文件并脱敏全部输出。
"""

from __future__ import annotations

import ast
import atexit
from collections import OrderedDict
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import threading
import time
from typing import Any
import urllib.parse

from secrets_guard import is_protected_secret_file, redact_secrets

SUPPORTED_DIAGNOSTIC_EXTENSIONS: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".swift": "swift",
    ".json": "json",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
}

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

_MAX_FILES = 12
_LSP_MAX_CACHED_PROJECTS = 2
_LSP_IDLE_TIMEOUT_S = 120.0
_DEFAULT_XCODE_SOURCEKIT_LSP = (
    "/Applications/Xcode.app/Contents/Developer/Toolchains/"
    "XcodeDefault.xctoolchain/usr/bin/sourcekit-lsp"
)

_SWIFTC_DIAG_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+):\s*(?P<sev>error|warning|note):\s*(?P<msg>.+)$"
)
_TSC_DIAG_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*(?P<sev>error|warning)\s+(?P<code>TS\d+):\s*(?P<msg>.+)$"
)
_NODE_LINE_RE = re.compile(r"^(?P<file>.+?):(?P<line>\d+)\s*$")


def _default_path_env() -> str:
    home = Path.home()
    return ":".join(
        [
            "/usr/local/bin",
            "/opt/homebrew/bin",
            str(home / ".local" / "bin"),
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    parts = [p for p in _default_path_env().split(":") if p]
    for p in env.get("PATH", "").split(":"):
        if p and p not in parts:
            parts.append(p)
    env["PATH"] = ":".join(parts)
    env["NO_COLOR"] = "1"
    return env


def _file_uri(path: Path) -> str:
    return "file://" + urllib.parse.quote(str(path.resolve()))


def resolve_sourcekit_lsp() -> str | None:
    """解析本机 sourcekit-lsp 绝对路径。"""
    env_bin = str(os.environ.get("LOCAL_MCP_SOURCEKIT_LSP_BIN") or "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        try:
            p = p.resolve()
        except OSError:
            pass
        if p.is_absolute() and p.is_file() and os.access(p, os.X_OK):
            return str(p)

    xcode_bin = Path(_DEFAULT_XCODE_SOURCEKIT_LSP)
    if xcode_bin.is_file() and os.access(xcode_bin, os.X_OK):
        return str(xcode_bin)

    found = shutil.which("sourcekit-lsp", path=_default_path_env())
    if found:
        fp = Path(found)
        if fp.is_absolute() and fp.is_file() and os.access(fp, os.X_OK):
            return str(fp)
    return None


def find_swift_project_root(file_path: Path) -> Path | None:
    """向上查找 Swift 工程根目录（含 buildServer.json 或 Package.swift，最多 12 层）。"""
    cur = file_path.parent if file_path.is_file() else file_path
    try:
        cur = cur.resolve()
    except OSError:
        pass
    for _ in range(12):
        if (cur / "buildServer.json").is_file() or (cur / "Package.swift").is_file():
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def find_tsconfig_root(file_path: Path) -> Path | None:
    """向上查找 TypeScript 工程根目录（含 tsconfig.json，最多 10 层）。"""
    cur = file_path.parent if file_path.is_file() else file_path
    try:
        cur = cur.resolve()
    except OSError:
        pass
    for _ in range(10):
        if (cur / "tsconfig.json").is_file():
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


class _SwiftLSPClient:
    """面向单一 Swift 工程的轻量 JSON-RPC sourcekit-lsp 客户端（支持推送诊断）。"""

    def __init__(self, project_root: Path, lsp_bin: str) -> None:
        self.project_root = project_root.resolve()
        self.lsp_bin = lsp_bin
        self.proc = subprocess.Popen(
            [lsp_bin],
            cwd=str(self.project_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_subprocess_env(),
            start_new_session=True,
        )
        self._next_id = 1
        self._doc_version = 1
        self._buf = bytearray()
        self._stderr_buf = bytearray()
        self._stderr_eof = self.proc.stderr is None
        self._initialized = False
        self._lock = threading.Lock()
        self.last_used = time.monotonic()

    def is_alive(self) -> bool:
        return self.proc.poll() is None

    def _send(self, payload: dict[str, Any]) -> None:
        if self.proc.stdin is None:
            raise EOFError("sourcekit-lsp stdin 不可用")
        body = json.dumps(payload).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        self.proc.stdin.write(header + body)
        self.proc.stdin.flush()

    def _drain_stderr_nonblock(self) -> None:
        if self._stderr_eof or self.proc.stderr is None:
            return
        err_fd = self.proc.stderr.fileno()
        while True:
            rlist, _, _ = select.select([err_fd], [], [], 0.0)
            if not rlist:
                break
            chunk = os.read(err_fd, 8192)
            if not chunk:
                self._stderr_eof = True
                break
            self._stderr_buf.extend(chunk)
            if len(self._stderr_buf) > 8192:
                del self._stderr_buf[:-4096]

    def _read_message(self, remaining_s: float) -> dict[str, Any] | None:
        if self.proc.stdout is None:
            raise EOFError("sourcekit-lsp stdout 不可用")
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + max(0.0, float(remaining_s))
        _MAX_LSP_HEADER_BYTES = 64 * 1024
        _MAX_LSP_BODY_BYTES = 16 * 1024 * 1024
        while True:
            sep = self._buf.find(b"\r\n\r\n")
            if sep == -1 and len(self._buf) > _MAX_LSP_HEADER_BYTES:
                raise RuntimeError("LSP 响应头超过最大长度限制")
            if sep != -1:
                header_text = bytes(self._buf[:sep]).decode("ascii", errors="replace")
                content_len: int | None = None
                for line in header_text.split("\r\n"):
                    if line.lower().startswith("content-length:"):
                        try:
                            content_len = int(line.split(":", 1)[1].strip())
                        except ValueError:
                            content_len = None
                if content_len is None or content_len <= 0 or content_len > _MAX_LSP_BODY_BYTES:
                    raise RuntimeError("LSP 响应头缺少合法 Content-Length")
                total_len = sep + 4 + content_len
                if len(self._buf) >= total_len:
                    body = bytes(self._buf[sep + 4 : total_len])
                    del self._buf[:total_len]
                    parsed = json.loads(body.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict):
                        return parsed
                    raise RuntimeError("LSP 响应体非 JSON 对象")
            if len(self._buf) > _MAX_LSP_BODY_BYTES + _MAX_LSP_HEADER_BYTES:
                raise RuntimeError("LSP 响应缓冲超过最大限制")
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            err_fd = self.proc.stderr.fileno() if (not self._stderr_eof and self.proc.stderr) else -1
            watch = [fd, err_fd] if err_fd >= 0 else [fd]
            rlist, _, _ = select.select(watch, [], [], min(rem, 0.2))
            if not rlist:
                return None
            if err_fd >= 0 and err_fd in rlist:
                chunk = os.read(err_fd, 8192)
                if chunk:
                    self._stderr_buf.extend(chunk)
                    if len(self._stderr_buf) > 8192:
                        del self._stderr_buf[:-4096]
                else:
                    self._stderr_eof = True
            if fd in rlist:
                chunk = os.read(fd, 65536)
                if not chunk:
                    self._drain_stderr_nonblock()
                    raise EOFError("sourcekit-lsp 进程提前退出")
                self._buf.extend(chunk)

    def _request(self, method: str, params: dict[str, Any], timeout_s: float) -> Any:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + max(0.2, float(timeout_s))
        while time.monotonic() < deadline:
            msg = self._read_message(deadline - time.monotonic())
            if msg is None:
                continue
            if "method" in msg and "id" in msg:
                try:
                    self._send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
                except Exception:
                    pass
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"LSP {method} 报错：{msg['error']}")
                return msg.get("result")
        raise TimeoutError(f"LSP {method} 超时（>{timeout_s:.1f}s）")

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def ensure_initialized(self, timeout_s: float) -> None:
        if self._initialized:
            return
        root_uri = _file_uri(self.project_root)
        self._request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "workspaceFolders": [{"uri": root_uri, "name": self.project_root.name}],
                "capabilities": {
                    "textDocument": {
                        "publishDiagnostics": {"relatedInformation": True},
                    }
                },
            },
            timeout_s=min(timeout_s, 15.0),
        )
        self._notify("initialized", {})
        self._initialized = True

    def check_file(self, file_path: Path, timeout_s: float = 15.0) -> list[dict[str, Any]]:
        """打开单个 Swift 文件并等待 textDocument/publishDiagnostics 推送。"""
        with self._lock:
            self.last_used = time.monotonic()
            deadline = time.monotonic() + max(2.0, float(timeout_s))
            self.ensure_initialized(max(2.0, deadline - time.monotonic()))
            doc_uri = _file_uri(file_path)
            text = file_path.read_text(encoding="utf-8", errors="replace")
            ver = self._doc_version
            self._doc_version += 1
            self._notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": doc_uri,
                        "languageId": "swift",
                        "version": ver,
                        "text": text,
                    }
                },
            )
            latest_diags: list[dict[str, Any]] | None = None
            first_received_at: float | None = None
            try:
                while time.monotonic() < deadline:
                    wait_rem = deadline - time.monotonic()
                    if first_received_at is not None:
                        # 首次收到推送后再观察短暂窗口（空诊断多等 0.6s 防二次语义推送，非空等 0.25s 即可）
                        grace = 0.25 if latest_diags else 0.6
                        since_first = time.monotonic() - first_received_at
                        if since_first >= grace:
                            break
                        wait_rem = min(wait_rem, max(0.05, grace - since_first))
                    msg = self._read_message(wait_rem)
                    if msg is None:
                        if first_received_at is not None:
                            break
                        continue
                    if "method" in msg and "id" in msg:
                        try:
                            self._send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
                        except Exception:
                            pass
                        continue
                    if msg.get("method") == "textDocument/publishDiagnostics":
                        params = msg.get("params") or {}
                        if params.get("uri") == doc_uri:
                            raw_list = params.get("diagnostics") or []
                            latest_diags = _convert_lsp_diagnostics(raw_list)
                            if first_received_at is None:
                                first_received_at = time.monotonic()
                            elif latest_diags:
                                # 已收到更新后的非空语义诊断，立即结束等待
                                break
            finally:
                try:
                    self._notify("textDocument/didClose", {"textDocument": {"uri": doc_uri}})
                except Exception:
                    pass
                self.last_used = time.monotonic()

            if latest_diags is None:
                raise TimeoutError(f"等待 sourcekit-lsp 诊断超时（>{timeout_s:.1f}s）")
            return latest_diags

    def close(self) -> None:
        try:
            if self.is_alive():
                self._request("shutdown", {}, timeout_s=1.5)
                self._notify("exit", {})
        except Exception:
            pass
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=1.5)
        except Exception:
            try:
                os.killpg(self.proc.pid, 15)
                self.proc.wait(timeout=1.0)
            except Exception:
                try:
                    os.killpg(self.proc.pid, 9)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
                try:
                    self.proc.wait(timeout=0.8)
                except Exception:
                    pass
        finally:
            for stream in (self.proc.stdout, self.proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass


def _convert_lsp_diagnostics(raw_items: list[Any]) -> list[dict[str, Any]]:
    sev_map = {1: "error", 2: "warning", 3: "info", 4: "hint"}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int, str]] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        sev = sev_map.get(int(item.get("severity") or 1), "error")
        rng = item.get("range") or {}
        start = rng.get("start") or {}
        line = int(start.get("line", 0)) + 1
        col = int(start.get("character", 0)) + 1
        msg = redact_secrets(" ".join(str(item.get("message") or "").split()))[:300]
        if not msg:
            continue
        key = (sev, line, col, msg)
        if key in seen:
            continue
        seen.add(key)
        out.append({"severity": sev, "line": line, "col": col, "message": msg})
    return out


class _SwiftLSPPool:
    """最多缓存 2 个 Swift 工程的 sourcekit-lsp 进程池，120s 空闲自动回收。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: OrderedDict[str, _SwiftLSPClient] = OrderedDict()

    def _reap_idle_locked(self) -> list[_SwiftLSPClient]:
        now = time.monotonic()
        stale: list[_SwiftLSPClient] = []
        for key, client in list(self._clients.items()):
            if not client.is_alive() or (now - client.last_used) > _LSP_IDLE_TIMEOUT_S:
                stale.append(self._clients.pop(key))
        return stale

    def get_client(self, project_root: Path, lsp_bin: str) -> _SwiftLSPClient:
        key = str(project_root.resolve())
        to_close: list[_SwiftLSPClient] = []
        with self._lock:
            to_close.extend(self._reap_idle_locked())
            client = self._clients.get(key)
            if client is not None and client.is_alive():
                self._clients.move_to_end(key)
                client.last_used = time.monotonic()
                chosen = client
            else:
                if client is not None:
                    to_close.append(self._clients.pop(key))
                while len(self._clients) >= _LSP_MAX_CACHED_PROJECTS:
                    _, evicted = self._clients.popitem(last=False)
                    to_close.append(evicted)
                chosen = _SwiftLSPClient(project_root, lsp_bin)
                self._clients[key] = chosen
        for dead in to_close:
            dead.close()
        return chosen

    def drop_client(self, project_root: Path) -> None:
        key = str(project_root.resolve())
        with self._lock:
            client = self._clients.pop(key, None)
        if client is not None:
            client.close()

    def shutdown_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for c in clients:
            c.close()


_SWIFT_LSP_POOL = _SwiftLSPPool()
atexit.register(_SWIFT_LSP_POOL.shutdown_all)


def shutdown_diagnostics_pool() -> None:
    """关闭所有缓存的 LSP 进程（测试或热重启收尾调用）。"""
    _SWIFT_LSP_POOL.shutdown_all()


def _check_python_file(file_path: Path) -> dict[str, Any]:
    diags: list[dict[str, Any]] = []
    try:
        src = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        diags.append({"severity": "error", "line": 1, "col": 1, "message": redact_secrets(f"UTF-8 解码失败：{exc}")})
        return {"file": str(file_path), "language": "python", "engine": "python-ast", "status": "error", "diagnostics": diags}
    except OSError as exc:
        diags.append({"severity": "error", "line": 1, "col": 1, "message": redact_secrets(f"读取失败：{exc}")})
        return {"file": str(file_path), "language": "python", "engine": "python-ast", "status": "error", "diagnostics": diags}

    try:
        tree = ast.parse(src, filename=str(file_path))
        compile(tree, filename=str(file_path), mode="exec")
    except SyntaxError as exc:
        diags.append(
            {
                "severity": "error",
                "line": int(exc.lineno or 1),
                "col": int(exc.offset or 1),
                "message": redact_secrets(str(exc.msg or exc)),
            }
        )
    except ValueError as exc:
        diags.append({"severity": "error", "line": 1, "col": 1, "message": redact_secrets(str(exc))})

    return {
        "file": str(file_path),
        "language": "python",
        "engine": "python-ast",
        "status": "error" if diags else "ok",
        "diagnostics": diags,
    }


def _check_json_file(file_path: Path) -> dict[str, Any]:
    diags: list[dict[str, Any]] = []
    try:
        text = file_path.read_text(encoding="utf-8")
        json.loads(text)
    except json.JSONDecodeError as exc:
        diags.append(
            {
                "severity": "error",
                "line": int(exc.lineno or 1),
                "col": int(exc.colno or 1),
                "message": redact_secrets(str(exc.msg or exc)),
            }
        )
    except (OSError, UnicodeDecodeError) as exc:
        diags.append({"severity": "error", "line": 1, "col": 1, "message": redact_secrets(str(exc))})

    return {
        "file": str(file_path),
        "language": "json",
        "engine": "json-parser",
        "status": "error" if diags else "ok",
        "diagnostics": diags,
    }


def _check_js_file(file_path: Path, timeout_s: float) -> dict[str, Any]:
    node_bin = shutil.which("node", path=_default_path_env())
    if not node_bin:
        return {
            "file": str(file_path),
            "language": "javascript",
            "engine": "node-check",
            "status": "skipped",
            "note": "未检测到 node，跳过 JS 语法检查",
            "diagnostics": [],
        }
    try:
        proc = subprocess.run(
            [node_bin, "--check", str(file_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(2.0, min(timeout_s, 10.0)),
            env=_subprocess_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "file": str(file_path),
            "language": "javascript",
            "engine": "node-check",
            "status": "error",
            "diagnostics": [{"severity": "error", "line": 1, "col": 1, "message": redact_secrets(str(exc))}],
        }
    if proc.returncode == 0:
        return {
            "file": str(file_path),
            "language": "javascript",
            "engine": "node-check",
            "status": "ok",
            "diagnostics": [],
        }

    stderr = (proc.stderr or proc.stdout or "").strip()
    line_no = 1
    msg = ""
    for ln in stderr.splitlines():
        m = _NODE_LINE_RE.match(ln.strip())
        if m:
            line_no = int(m.group("line"))
            continue
        if "SyntaxError:" in ln or "Error:" in ln:
            msg = ln.strip()
            break
    if not msg:
        msg = " ".join(stderr.splitlines()[:3])[:260] or f"node --check exit={proc.returncode}"
    return {
        "file": str(file_path),
        "language": "javascript",
        "engine": "node-check",
        "status": "error",
        "diagnostics": [{"severity": "error", "line": line_no, "col": 1, "message": redact_secrets(msg)}],
    }


def _check_swift_syntax_parse(file_path: Path, timeout_s: float) -> tuple[str, list[dict[str, Any]], str]:
    """用 swiftc -parse 做毫秒级 Swift 语法检查，返回 (status, diagnostics, note)。"""
    swiftc = shutil.which("swiftc", path=_default_path_env())
    if not swiftc:
        return "skipped", [], "未检测到 swiftc"
    try:
        proc = subprocess.run(
            [swiftc, "-parse", str(file_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(2.0, min(timeout_s, 8.0)),
            env=_subprocess_env(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "error", [{"severity": "error", "line": 1, "col": 1, "message": "swiftc -parse 超时"}], ""
    except OSError as exc:
        return "skipped", [], redact_secrets(str(exc))

    diags: list[dict[str, Any]] = []
    combined = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
    for ln in combined.splitlines():
        m = _SWIFTC_DIAG_RE.match(ln.strip())
        if not m:
            continue
        sev = m.group("sev").lower()
        if sev == "note":
            continue
        diags.append(
            {
                "severity": sev,
                "line": int(m.group("line")),
                "col": int(m.group("col")),
                "message": redact_secrets(m.group("msg").strip())[:300],
            }
        )
    if proc.returncode != 0 and not diags:
        tail = redact_secrets(combined.strip().splitlines()[-1][:240]) if combined.strip() else f"exit={proc.returncode}"
        diags.append({"severity": "error", "line": 1, "col": 1, "message": tail})
    has_err = any(d["severity"] == "error" for d in diags)
    has_warn = any(d["severity"] == "warning" for d in diags)
    status = "error" if has_err else ("warning" if has_warn else "ok")
    return status, diags, ""


def _check_swift_file(file_path: Path, timeout_s: float, use_lsp: bool = True) -> dict[str, Any]:
    # 1. 先跑 swiftc -parse 瞬时语法预检，有硬语法错直接秒返
    parse_status, parse_diags, parse_note = _check_swift_syntax_parse(file_path, timeout_s)
    if parse_status == "error":
        return {
            "file": str(file_path),
            "language": "swift",
            "engine": "swiftc-parse",
            "status": "error",
            "diagnostics": parse_diags,
        }

    # 2. 若启用 LSP 且工程有 buildServer.json / Package.swift，走缓存的 sourcekit-lsp 获取类型诊断
    proj_root = find_swift_project_root(file_path) if use_lsp else None
    lsp_bin = resolve_sourcekit_lsp() if proj_root is not None else None
    if proj_root is not None and lsp_bin is not None:
        try:
            client = _SWIFT_LSP_POOL.get_client(proj_root, lsp_bin)
            lsp_diags = client.check_file(file_path, timeout_s=max(5.0, min(timeout_s, 25.0)))
            has_err = any(d["severity"] == "error" for d in lsp_diags)
            has_warn = any(d["severity"] == "warning" for d in lsp_diags)
            return {
                "file": str(file_path),
                "language": "swift",
                "engine": "sourcekit-lsp",
                "status": "error" if has_err else ("warning" if has_warn else "ok"),
                "diagnostics": lsp_diags,
            }
        except Exception as exc:
            _SWIFT_LSP_POOL.drop_client(proj_root)
            fallback_note = redact_secrets(f"sourcekit-lsp 回退 swiftc-parse（{exc}）")
            return {
                "file": str(file_path),
                "language": "swift",
                "engine": "swiftc-parse (syntax only)",
                "status": parse_status,
                "note": fallback_note,
                "diagnostics": parse_diags,
            }

    note = parse_note or (
        "未发现 buildServer.json / Package.swift，仅完成语法检查（非完整类型检查）"
        if use_lsp
        else "已跳过 LSP，仅完成语法检查"
    )
    return {
        "file": str(file_path),
        "language": "swift",
        "engine": "swiftc-parse (syntax only)",
        "status": parse_status,
        "note": note,
        "diagnostics": parse_diags,
    }


def _check_ts_group(files: list[Path], timeout_s: float) -> list[dict[str, Any]]:
    by_root: dict[Path | None, list[Path]] = {}
    for fp in files:
        by_root.setdefault(find_tsconfig_root(fp), []).append(fp)

    results: list[dict[str, Any]] = []
    for root, group_files in by_root.items():
        if root is None:
            for fp in group_files:
                results.append(
                    {
                        "file": str(fp),
                        "language": "typescript",
                        "engine": "tsc",
                        "status": "skipped",
                        "note": "未找到 tsconfig.json，跳过 tsc 检查",
                        "diagnostics": [],
                    }
                )
            continue
        local_tsc = root / "node_modules" / ".bin" / "tsc"
        tsc_bin = str(local_tsc) if (local_tsc.is_file() and os.access(local_tsc, os.X_OK)) else shutil.which("tsc", path=_default_path_env())
        if not tsc_bin:
            for fp in group_files:
                results.append(
                    {
                        "file": str(fp),
                        "language": "typescript",
                        "engine": "tsc",
                        "status": "skipped",
                        "note": "未检测到 tsc，跳过 TypeScript 类型检查",
                        "diagnostics": [],
                    }
                )
            continue

        try:
            proc = subprocess.run(
                [tsc_bin, "--noEmit", "--pretty", "false", "-p", str(root / "tsconfig.json")],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(5.0, min(timeout_s, 25.0)),
                env=_subprocess_env(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            for fp in group_files:
                results.append(
                    {
                        "file": str(fp),
                        "language": "typescript",
                        "engine": "tsc",
                        "status": "error",
                        "diagnostics": [{"severity": "error", "line": 1, "col": 1, "message": redact_secrets(str(exc))}],
                    }
                )
            continue

        target_map: dict[str, Path] = {str(fp.resolve()): fp for fp in group_files}
        diags_by_file: dict[str, list[dict[str, Any]]] = {k: [] for k in target_map}
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        for ln in combined.splitlines():
            m = _TSC_DIAG_RE.match(ln.strip())
            if not m:
                continue
            raw_f = Path(m.group("file"))
            abs_f = str((raw_f if raw_f.is_absolute() else (root / raw_f)).resolve())
            if abs_f in diags_by_file:
                diags_by_file[abs_f].append(
                    {
                        "severity": m.group("sev").lower(),
                        "line": int(m.group("line")),
                        "col": int(m.group("col")),
                        "message": redact_secrets(f"{m.group('code')}: {m.group('msg').strip()}")[:300],
                    }
                )
        for abs_k, fp in target_map.items():
            dlist = diags_by_file[abs_k]
            has_err = any(d["severity"] == "error" for d in dlist)
            has_warn = any(d["severity"] == "warning" for d in dlist)
            results.append(
                {
                    "file": str(fp),
                    "language": "typescript",
                    "engine": "tsc",
                    "status": "error" if has_err else ("warning" if has_warn else "ok"),
                    "diagnostics": dlist,
                }
            )
    return results


def discover_diagnostic_targets(dir_path: Path, max_files: int = _MAX_FILES) -> list[Path]:
    """当传入目录时，优先扫描 Git 脏文件，否则取最近修改的支持源码文件。"""
    resolved = dir_path.resolve()
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        if len(candidates) >= max_files:
            return
        try:
            rp = p.resolve()
        except OSError:
            return
        if not rp.is_file() or rp.suffix.lower() not in SUPPORTED_DIAGNOSTIC_EXTENSIONS:
            return
        if is_protected_secret_file(rp):
            return
        if any(part in _SKIP_DIR_PARTS for part in rp.parts):
            return
        key = str(rp)
        if key in seen:
            return
        seen.add(key)
        candidates.append(rp)

    if (resolved / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(resolved), "status", "--porcelain"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                for ln in proc.stdout.splitlines():
                    if len(ln) < 4:
                        continue
                    rel = ln[3:].strip()
                    if " -> " in rel:
                        rel = rel.split(" -> ", 1)[1].strip()
                    _add(resolved / rel)
        except Exception:
            pass

    if not candidates:
        mtimes: list[tuple[float, Path]] = []
        for root, dirs, filenames in os.walk(resolved):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIR_PARTS and not d.startswith(".")]
            for fn in filenames:
                fp = Path(root) / fn
                if fp.suffix.lower() not in SUPPORTED_DIAGNOSTIC_EXTENSIONS:
                    continue
                if is_protected_secret_file(fp):
                    continue
                try:
                    mtimes.append((fp.stat().st_mtime, fp))
                except OSError:
                    continue
                if len(mtimes) >= 400:
                    break
            if len(mtimes) >= 400:
                break
        mtimes.sort(key=lambda item: item[0], reverse=True)
        for _, fp in mtimes[:max_files]:
            _add(fp)
    return candidates


def run_check_diagnostics(
    target_paths: list[Path],
    *,
    max_files: int = _MAX_FILES,
    timeout_s: float = 20.0,
    use_lsp: bool = True,
) -> dict[str, Any]:
    """对一组文件或目录执行只读编译器/语法诊断。"""
    t0 = time.monotonic()
    cap = max(1, min(int(max_files or _MAX_FILES), _MAX_FILES))
    resolved_files: list[Path] = []
    seen: set[str] = set()
    skipped_notes: list[str] = []

    for raw in target_paths:
        if len(resolved_files) >= cap:
            break
        if not raw.exists():
            skipped_notes.append(f"路径不存在：{raw}")
            continue
        if raw.is_dir():
            for discovered in discover_diagnostic_targets(raw, max_files=cap - len(resolved_files)):
                k = str(discovered)
                if k not in seen:
                    seen.add(k)
                    resolved_files.append(discovered)
            continue
        if is_protected_secret_file(raw):
            skipped_notes.append(f"已跳过受保护密钥文件：{raw.name}")
            continue
        try:
            rp = raw.resolve()
        except OSError:
            rp = raw
        if rp.suffix.lower() not in SUPPORTED_DIAGNOSTIC_EXTENSIONS:
            skipped_notes.append(f"暂不支持的文件类型：{rp.name}")
            continue
        k = str(rp)
        if k not in seen:
            seen.add(k)
            resolved_files.append(rp)

    results: list[dict[str, Any]] = []
    ts_files: list[Path] = []
    for fp in resolved_files:
        lang = SUPPORTED_DIAGNOSTIC_EXTENSIONS.get(fp.suffix.lower(), "")
        if lang == "python":
            results.append(_check_python_file(fp))
        elif lang == "json":
            results.append(_check_json_file(fp))
        elif lang == "javascript":
            results.append(_check_js_file(fp, timeout_s=timeout_s))
        elif lang == "swift":
            results.append(_check_swift_file(fp, timeout_s=timeout_s, use_lsp=use_lsp))
        elif lang == "typescript":
            ts_files.append(fp)

    if ts_files:
        results.extend(_check_ts_group(ts_files, timeout_s=timeout_s))

    error_count = sum(
        1 for r in results for d in (r.get("diagnostics") or []) if d.get("severity") == "error"
    )
    warning_count = sum(
        1 for r in results for d in (r.get("diagnostics") or []) if d.get("severity") == "warning"
    )
    elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
    return {
        "ok": error_count == 0,
        "files_checked": len(results),
        "error_count": error_count,
        "warning_count": warning_count,
        "elapsed_ms": elapsed_ms,
        "skipped": skipped_notes,
        "results": results,
    }


def format_diagnostics_report(report: dict[str, Any], base_dir: Path | None = None) -> str:
    """将结构化诊断报告格式化为高密度可读文本。"""
    files_checked = int(report.get("files_checked") or 0)
    err_cnt = int(report.get("error_count") or 0)
    warn_cnt = int(report.get("warning_count") or 0)
    elapsed_ms = int(report.get("elapsed_ms") or 0)
    skipped = report.get("skipped") or []
    results = report.get("results") or []

    if files_checked == 0:
        extra = f"（{'; '.join(skipped[:4])}）" if skipped else ""
        return f"编译器诊断：未找到可检查的支持源码文件{extra}。"

    status_tag = "通过（零错误）" if err_cnt == 0 else f"发现 {err_cnt} 个错误"
    warn_part = f" · {warn_cnt} 个警告" if warn_cnt else ""
    lines = [f"# 编译器诊断：{status_tag}{warn_part}（共检查 {files_checked} 个文件，耗时 {elapsed_ms}ms）"]

    resolved_base = base_dir.resolve() if base_dir is not None else None
    for item in results:
        raw_fp = Path(str(item.get("file") or ""))
        disp = str(raw_fp)
        if resolved_base is not None:
            try:
                disp = raw_fp.resolve().relative_to(resolved_base).as_posix()
            except (ValueError, OSError):
                disp = raw_fp.name
        engine = item.get("engine") or ""
        status = item.get("status") or "ok"
        note = str(item.get("note") or "").strip()
        diags = item.get("diagnostics") or []
        mark = "OK" if status == "ok" else ("WARN" if status == "warning" else ("SKIP" if status == "skipped" else "ERR"))
        header = f"- [{mark}] `{disp}`（{engine}）"
        if note:
            header += f" — {note}"
        lines.append(header)
        for d in diags[:20]:
            sev = str(d.get("severity") or "error").upper()
            ln = d.get("line", 1)
            col = d.get("col", 1)
            msg = d.get("message", "")
            lines.append(f"  - L{ln}:{col} [{sev}] {msg}")
        if len(diags) > 20:
            lines.append(f"  - ... 其余 {len(diags) - 20} 条诊断已省略")

    if skipped:
        lines.append("\n已跳过：" + "；".join(skipped[:5]))
    return redact_secrets("\n".join(lines))
