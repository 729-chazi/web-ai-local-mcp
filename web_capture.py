"""Headless Chrome CDP web page screenshot & console/network error self-verification.

Security & Zero-Bloat Design:
- Strict SSRF guard: only http:// and https:// URLs; unwraps IPv4-mapped IPv6 and rejects
  any non-global IP (including CGNAT 100.64.0.0/10, RFC1918, link-local, metadata) except
  explicit loopback targets; blocks public-to-loopback transitions inside CDP Fetch.enable.
- Process-group isolation (`start_new_session=True` + `os.killpg` on timeout/error) and
  Python-managed TemporaryDirectory so headless Chrome processes and temp profiles never leak.
- PNG is written to a temp file (capped at 12 MB) rather than buffered through stdout JSON.
- All error strings, titles, and URLs pass through redact_secrets() and per-item length caps.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
from typing import Any
from urllib.parse import urlparse

from secrets_guard import redact_secrets

_SCRIPT_PATH = Path(__file__).resolve().parent / "scripts" / "capture-web-page.mjs"
_MAX_TIMEOUT_SECONDS = 30
_MAX_META_STDOUT_BYTES = 256 * 1024  # Metadata JSON only (PNG written to temp file)
_MAX_PNG_BYTES = 12 * 1024 * 1024
_MAX_ERR_ITEM_CHARS = 300


def _normalize_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Allow loopback and globally routable public IPs; block CGNAT, RFC1918, link-local, metadata."""
    ip_norm = _normalize_ip(ip_obj)
    if ip_norm.is_loopback:
        return False
    # Explicitly block CGNAT 100.64.0.0/10 even on older Python runtimes
    if isinstance(ip_norm, ipaddress.IPv4Address) and ip_norm in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return not ip_norm.is_global


def _is_loopback_target(parsed_url: Any) -> bool:
    host = (parsed_url.hostname or "").strip().lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip_norm = _normalize_ip(ipaddress.ip_address(host))
        return ip_norm.is_loopback
    except ValueError:
        return False


def validate_capture_url(url: str) -> tuple[bool, str, bool]:
    """Validate URL against SSRF. Returns (ok, url_or_error, allow_loopback)."""
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        return False, "URL 不能为空且长度不能超过 2048 字符。", False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False, "URL 格式无效。", False

    if parsed.scheme.lower() not in ("http", "https"):
        return False, redact_secrets(f"安全拦截：仅允许 http/https 协议，已拒绝 {parsed.scheme!r}。"), False
    if parsed.username or parsed.password:
        return False, "安全拦截：URL 禁止包含用户名或密码。", False

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL 缺少主机名。", False

    if _is_loopback_target(parsed):
        return True, raw, True

    try:
        ip_obj = ipaddress.ip_address(host)
        if _is_disallowed_ip(ip_obj):
            return False, redact_secrets(f"安全拦截：禁止访问非公网地址 {host}。"), False
        return True, raw, False
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(
            host,
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        return False, redact_secrets(f"无法解析主机名 {host}：{exc}"), False

    if not infos:
        return False, redact_secrets(f"主机名 {host} 无可用 IP 记录。"), False

    saw_loopback = False
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = _normalize_ip(ipaddress.ip_address(addr))
        except ValueError:
            continue
        if ip_obj.is_loopback:
            saw_loopback = True
            continue
        if _is_disallowed_ip(ip_obj):
            return False, redact_secrets(f"安全拦截：{host} 解析到受限内网地址 {addr}。"), False

    return True, raw, saw_loopback


def _clean_err_list(items: Any) -> list[str]:
    out: list[str] = []
    for raw in (items or [])[:15]:
        safe = redact_secrets(str(raw))
        if len(safe) > _MAX_ERR_ITEM_CHARS:
            safe = safe[: _MAX_ERR_ITEM_CHARS - 3] + "..."
        out.append(safe)
    return out


def _kill_proc_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


def capture_web_page_sync(
    url: str,
    width: int = 1280,
    height: int = 800,
    wait_ms: int = 800,
    full_page: bool = False,
) -> dict[str, Any]:
    """Run headless Chrome CDP capture script in an isolated process group and return parsed result."""
    ok_url, msg_or_url, allow_loopback = validate_capture_url(url)
    if not ok_url:
        return {"ok": False, "error": redact_secrets(msg_or_url)}

    node_bin = shutil.which("node")
    if not node_bin:
        return {"ok": False, "error": "未找到 node 运行时，无法执行网页截图。"}
    if not _SCRIPT_PATH.is_file():
        return {"ok": False, "error": f"缺少截图脚本：{_SCRIPT_PATH}"}

    w = max(320, min(2560, int(width or 1280)))
    h = max(320, min(2560, int(height or 800)))
    wait = max(0, min(8000, int(wait_ms if wait_ms is not None else 800)))

    with tempfile.TemporaryDirectory(prefix="mcp-webcap-") as td:
        out_png = os.path.join(td, "capture.png")
        profile_dir = os.path.join(td, "profile")
        os.makedirs(profile_dir, mode=0o700, exist_ok=True)

        argv = [
            node_bin,
            str(_SCRIPT_PATH),
            msg_or_url,
            out_png,
            profile_dir,
            str(w),
            str(h),
            str(wait),
            "1" if full_page else "0",
            "1" if allow_loopback else "0",
        ]
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return {"ok": False, "error": redact_secrets(f"启动网页截图进程失败：{exc}")}

        try:
            stdout_b, stderr_b = proc.communicate(timeout=_MAX_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            return {"ok": False, "error": f"网页截图超时（>{_MAX_TIMEOUT_SECONDS}s），已强制清理无头浏览器进程组。"}
        except Exception as exc:
            _kill_proc_group(proc)
            return {"ok": False, "error": redact_secrets(f"网页截图异常中断：{exc}")}
        finally:
            if proc.poll() is None:
                _kill_proc_group(proc)

        raw_out = (stdout_b or b"")[:_MAX_META_STDOUT_BYTES]
        try:
            data = json.loads(raw_out.decode("utf-8", errors="replace"))
        except ValueError:
            err_hint = redact_secrets((stderr_b or b"").decode("utf-8", errors="replace").strip()[:300])
            return {"ok": False, "error": f"网页截图输出解析失败（退出码 {proc.returncode}）：{err_hint}"}

        if not isinstance(data, dict) or not data.get("ok"):
            err_str = redact_secrets(str((data or {}).get("error") or "未知截图错误"))[:300]
            return {"ok": False, "error": err_str}

        png_b64 = ""
        try:
            if os.path.isfile(out_png):
                with open(out_png, "rb") as pf:
                    png_raw = pf.read(_MAX_PNG_BYTES + 1)
                if len(png_raw) > _MAX_PNG_BYTES:
                    return {"ok": False, "error": f"截图体积超过 {_MAX_PNG_BYTES // (1024 * 1024)} MB 上限。"}
                if png_raw[:8] != b"\x89PNG\r\n\x1a\n":
                    return {"ok": False, "error": "生成的截图不是有效的 PNG 文件。"}
                png_b64 = base64.b64encode(png_raw).decode("ascii")
        except OSError as exc:
            return {"ok": False, "error": redact_secrets(f"读取临时截图文件失败：{exc}")}

        data["png_base64"] = png_b64
        data["console_errors"] = _clean_err_list(data.get("console_errors"))
        data["network_errors"] = _clean_err_list(data.get("network_errors"))
        data["title"] = redact_secrets(str(data.get("title") or ""))[:200]
        data["final_url"] = redact_secrets(str(data.get("final_url") or msg_or_url))[:300]
        return data
