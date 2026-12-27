"""环境自检模块（/activity Doctor），从 server.py 拆出以便独立维护。"""

from __future__ import annotations

from datetime import datetime
import hashlib
import os
from pathlib import Path
import shutil
import socket
import stat
import sys
import time
from typing import Any, Callable

from mcp_server.runtime_sync import discover_sync_files, resolve_sync_source_dir
from orchestrator.guard import get_orchestrator_mode
from secrets_guard import redact_secrets

_LOOPBACK_HOSTS = frozenset({"", "127.0.0.1", "localhost", "::1"})
_CDP_PROBE_TIMEOUT_SECONDS = 0.3


def _probe_loopback_tcp(
    port: int,
    timeout: float = _CDP_PROBE_TIMEOUT_SECONDS,
    host: str = "127.0.0.1",
) -> bool:
    """Strictly probe hardcoded loopback (127.0.0.1 or ::1) with clamped timeout."""
    target = "::1" if host == "::1" else "127.0.0.1"
    try:
        clamped = max(0.05, min(float(timeout), 0.5))
        port_int = int(port)
        if not (1 <= port_int <= 65535):
            return False
        with socket.create_connection((target, port_int), timeout=clamped):
            return True
    except (OSError, ValueError, TypeError):
        return False


def _file_sha256_safe(path: Path, root: Path | None = None) -> tuple[str, str | None]:
    """Return ('ok', sha256) | ('missing', None) | ('unsafe', None) using O_NOFOLLOW + fstat."""
    try:
        if path.is_symlink():
            return "unsafe", None
        if root is not None:
            resolved_root = root.resolve(strict=True)
            resolved_parent = path.parent.resolve(strict=True)
            if not resolved_parent.is_relative_to(resolved_root):
                return "unsafe", None
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unsafe", None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unsafe", None

    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "unsafe", None
        fh = os.fdopen(fd, "rb")
        fd_owned = False
        h = hashlib.sha256()
        with fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return "ok", h.hexdigest()
    except OSError:
        return "unsafe", None
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass


def run_environment_doctor(
    *,
    base_dir: Path,
    server_version: str,
    bind_host: str,
    bind_port: int,
    restart_pending: bool,
    get_default_workspace_fn: Callable[[], Path],
    get_sandbox_status_fn: Callable[[], dict[str, Any]],
    get_running_bg_jobs_fn: Callable[[], list[dict[str, Any]]],
    get_pending_approvals_fn: Callable[[], list[dict[str, Any]]],
    get_active_write_ops_fn: Callable[[], int],
    get_permission_mode_fn: Callable[[], str],
    get_watcher_snapshot_fn: Callable[[], dict[str, Any]],
    get_delegate_snapshot_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run fast, zero-shell deterministic environment health checks for /activity Doctor."""
    t0 = time.monotonic()
    checks: list[dict[str, str]] = []

    def _add(check_id: str, name: str, status: str, summary: str, detail: str = "") -> None:
        checks.append(
            {
                "id": check_id,
                "name": name,
                "status": status,
                "summary": redact_secrets(summary),
                "detail": redact_secrets(detail),
            }
        )

    # 1. Python runtime & venv
    py_ver = ".".join(str(x) for x in sys.version_info[:3])
    in_venv = sys.prefix != sys.base_prefix
    py_status = "ok" if sys.version_info >= (3, 10) else "warn"
    _add(
        "python_runtime",
        "Python 运行环境",
        py_status,
        f"Python {py_ver}" + ("（虚拟环境）" if in_venv else "（系统环境）"),
        f"解释器：{sys.executable}",
    )

    # 2. Default workspace accessibility & disk space
    ws = get_default_workspace_fn()
    if not ws.exists() or not ws.is_dir():
        _add(
            "workspace",
            "默认工作区",
            "error",
            "工作区目录不存在或不可访问",
            f"当前配置路径：{ws}",
        )
    else:
        can_rw = os.access(ws, os.R_OK | os.W_OK | os.X_OK)
        disk_note = ""
        disk_status = "ok" if can_rw else "error"
        try:
            usage = shutil.disk_usage(ws)
            free_gb = usage.free / (1024 ** 3)
            total_gb = usage.total / (1024 ** 3)
            disk_note = f"可用空间 {free_gb:.1f} GB / 共 {total_gb:.1f} GB"
            if can_rw:
                if usage.free < 500 * 1024 * 1024:
                    disk_status = "error"
                elif usage.free < 2 * 1024 * 1024 * 1024:
                    disk_status = "warn"
        except OSError:
            disk_note = "无法读取磁盘空间"
        _add(
            "workspace",
            "默认工作区",
            disk_status,
            ("读写正常" if can_rw else "缺少读写权限") + (f" · {disk_note}" if disk_note else ""),
            f"路径：{ws}",
        )

    # 3. .mcp_secret & .env security permissions (never read/expose values)
    secret_path = base_dir / ".mcp_secret"
    env_path = base_dir / ".env"
    env_secrets_path = base_dir / ".env.secrets"
    if secret_path.is_file():
        try:
            mode = stat.S_IMODE(secret_path.stat().st_mode)
            mode_oct = f"{mode:04o}"
            if sys.platform != "win32" and (mode & 0o077):
                sec_status = "warn"
                sec_summary = f".mcp_secret 权限偏宽（{mode_oct}），建议 chmod 600"
            else:
                sec_status = "ok"
                sec_summary = f".mcp_secret 就绪（权限 {mode_oct}）"
        except OSError as exc:
            sec_status = "warn"
            sec_summary = f"无法检查 .mcp_secret 权限：{exc}"
    else:
        sec_status = "warn"
        sec_summary = "未检测到运行目录 .mcp_secret 文件（可能使用环境变量 MCP_SECRET）"
    env_flags = [
        f".env: {'有' if env_path.is_file() else '无'}",
        f".env.secrets: {'有' if env_secrets_path.is_file() else '无'}",
    ]
    _add("mcp_secret", "密钥与配置文件", sec_status, sec_summary, " · ".join(env_flags))

    # 4. Core CLI toolchain availability (zero-shell shutil.which)
    required_bins = ("git",)
    optional_bins = ("rg", "node", "cloudflared", "gh")
    found_bins: list[str] = []
    missing_req: list[str] = []
    missing_opt: list[str] = []
    for name in required_bins:
        if shutil.which(name):
            found_bins.append(name)
        else:
            missing_req.append(name)
    for name in optional_bins:
        if shutil.which(name):
            found_bins.append(name)
        else:
            missing_opt.append(name)
    if missing_req:
        tc_status = "error"
        tc_summary = f"缺少核心工具：{', '.join(missing_req)}"
    elif missing_opt:
        tc_status = "warn"
        tc_summary = f"核心就绪（已检测到 {len(found_bins)} 项），可选缺失：{', '.join(missing_opt)}"
    else:
        tc_status = "ok"
        tc_summary = f"全部工具就绪（{', '.join(found_bins)}）"
    _add(
        "toolchain",
        "本机工具链",
        tc_status,
        tc_summary,
        f"已检测到：{', '.join(found_bins) or '无'}",
    )

    # 5. macOS Seatbelt sandbox status
    sb = get_sandbox_status_fn()
    sb_supported = bool(sb.get("supported"))
    sb_enabled = bool(sb.get("enabled"))
    if sb_supported and sb_enabled:
        _add("sandbox", "进程沙箱（Seatbelt）", "ok", "已开启内核级敏感目录写保护", "sandbox-exec 可用且生效中")
    elif sb_supported:
        _add("sandbox", "进程沙箱（Seatbelt）", "warn", "支持 sandbox-exec 但当前未开启", "可在「设置」面板一键开启")
    else:
        _add("sandbox", "进程沙箱（Seatbelt）", "ok", "当前平台不支持 macOS Seatbelt", f"平台：{sys.platform}")

    # 6. Runtime concurrency & control-plane state
    running_jobs = get_running_bg_jobs_fn()
    pending_approvals = get_pending_approvals_fn()
    active_writes = get_active_write_ops_fn()
    perm_mode = get_permission_mode_fn()
    can_hot_switch = (len(running_jobs) == 0) and (active_writes == 0) and (not restart_pending)
    rt_status = "ok" if can_hot_switch else "warn"
    rt_summary = (
        f"权限={perm_mode} · 后台任务 {len(running_jobs)} · 进行中写入 {active_writes} · 待审批 {len(pending_approvals)}"
    )
    rt_detail = (
        f"版本 v{server_version} · 监听 {bind_host}:{bind_port} · "
        + ("当前空闲，可安全免重启切换工作区" if can_hot_switch else "存在活跃任务或写入，工作区热切换将自动拦截保护")
    )
    _add("runtime_state", "运行态与并发安全", rt_status, rt_summary, rt_detail)

    # 7. Headless watcher health
    watcher = get_watcher_snapshot_fn()
    w_enabled = bool(watcher.get("enabled"))
    w_err = str(watcher.get("last_error") or "").strip()
    if w_err:
        safe_err = redact_secrets(w_err)
        _add("headless_watcher", "无头后台续接", "warn", f"最近存在异常：{safe_err[:80]}", safe_err)
    elif w_enabled:
        sess_cnt = len(watcher.get("sessions") or [])
        _add("headless_watcher", "无头后台续接", "ok", f"已开启 · 监听 {sess_cnt} 个会话", "后台巡检正常")
    else:
        _add("headless_watcher", "无头后台续接", "ok", "未开启（按需在设置中启用）", "零后台资源占用")

    # 8. v2.3.0 Orchestrator guard status
    orch_mode = get_orchestrator_mode()
    _add(
        "orchestrator_guard",
        "自动监工护栏（v2.3.0）",
        "ok",
        f"当前模式：{orch_mode}",
        "支持先读后改、自动双检与红队质询、写盘前语法校验、同源雷达、防死磕退回与提交门禁",
    )

    # 9. Zero-quota delegate / AI Studio account & model configuration check
    if get_delegate_snapshot_fn is not None:
        try:
            ds = get_delegate_snapshot_fn() or {}
        except Exception as exc:
            ds = {}
            _add("delegate_accounts", "模型与免费账号配置（零额度自检）", "warn", f"读取账号快照失败：{exc}")
        if ds:
            accounts = ds.get("accounts") or []
            avail = [a["id"] for a in accounts if a.get("status") == "available"]
            cooling = []
            for a in accounts:
                if a.get("status") != "available":
                    rem = a.get("remaining_seconds")
                    rem_txt = f"剩 {max(1, int(rem // 60))} 分钟" if isinstance(rem, int) and rem >= 60 else (f"剩 {rem} 秒" if isinstance(rem, int) else "冷却中")
                    cooling.append(f"{a['id']}({rem_txt})")
            cg_bin = os.environ.get("LOCAL_MCP_CODEGRAPH_BIN", "").strip() or shutil.which("codegraph") or ""
            ai_model = str(ds.get("ai_studio_model") or "Pro")
            lock_model = str(ds.get("headless_lock_model") or "off")
            excl = ds.get("gemini_web_excluded") or []
            ext_missing = bool(ds.get("external_accounts_configured")) and not bool(ds.get("external_accounts_ready"))
            if ext_missing:
                d_status = "warn"
                d_summary = "外部账号配置文件缺失 · 请检查 LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR"
            elif not avail and cooling:
                d_status = "warn"
                d_summary = f"AI Studio {len(cooling)} 个账号均在配额冷却中（{', '.join(cooling)}）"
            else:
                d_status = "ok"
                cool_part = f" · 冷却中：{', '.join(cooling)}" if cooling else ""
                d_summary = f"可用账号 {len(avail)}/{len(accounts)}（{', '.join(avail) or '无'}）{cool_part}"
            d_detail = (
                f"AI Studio 模型：{ai_model} · 网页锁模型：{lock_model}"
                + (f" · Gemini 网页排除：{', '.join(excl)}" if excl else "")
                + f" · codegraph：{'就绪' if cg_bin else '未检测到'}"
            )
            _add("delegate_accounts", "模型与免费账号配置（零额度自检）", d_status, d_summary, d_detail)

    # 10. Tunnel provider & config presence check (never reads or exposes secret/config contents)
    tunnel_provider = (os.environ.get("MCP_TUNNEL_PROVIDER") or "").strip().lower() or "cloudflare"
    if tunnel_provider in ("none", "off", "disabled"):
        _add(
            "tunnel_config",
            "公网隧道配置",
            "ok",
            "已关闭公网隧道（仅本机模式）",
            f"MCP_TUNNEL_PROVIDER={tunnel_provider}",
        )
    elif tunnel_provider == "cloudflare":
        cf_bin = shutil.which("cloudflared")
        cf_cfg_exists = False
        try:
            custom_cf_cfg = os.environ.get("CLOUDFLARED_CONFIG", "").strip()
            if custom_cf_cfg and Path(os.path.expanduser(custom_cf_cfg)).is_file():
                cf_cfg_exists = True
            else:
                cf_dir = Path.home() / ".cloudflared"
                cf_cfg_exists = (cf_dir / "config.yml").is_file() or (cf_dir / "config.yaml").is_file()
        except (RuntimeError, OSError):
            cf_cfg_exists = False
        has_token = bool(os.environ.get("CLOUDFLARED_TUNNEL_TOKEN", "").strip())
        has_named = bool(os.environ.get("MCP_TUNNEL_NAME", "").strip())
        if not cf_bin:
            _add(
                "tunnel_config",
                "公网隧道配置",
                "warn",
                "未检测到 cloudflared（Cloudflare 隧道不可用）",
                f"provider=cloudflare · config_file={'有' if cf_cfg_exists else '无'}",
            )
        elif cf_cfg_exists or has_token or has_named:
            mode_parts = []
            if cf_cfg_exists:
                mode_parts.append("配置文件存在")
            if has_token:
                mode_parts.append("令牌环境变量已设置")
            if has_named:
                mode_parts.append("命名隧道已配置")
            _add(
                "tunnel_config",
                "公网隧道配置",
                "ok",
                "Cloudflare 隧道就绪（" + " · ".join(mode_parts) + "）",
                "provider=cloudflare · 仅检查文件与变量存在性，不读取密钥内容",
            )
        else:
            _add(
                "tunnel_config",
                "公网隧道配置",
                "ok",
                "cloudflared 已安装（临时隧道模式，未检测到 ~/.cloudflared/config.yml）",
                "provider=cloudflare · 如需固定域名可配置命名隧道",
            )
    elif tunnel_provider == "tailscale":
        ts_bin = shutil.which("tailscale")
        if ts_bin:
            _add(
                "tunnel_config",
                "公网隧道配置",
                "ok",
                "Tailscale CLI 已就绪（Funnel 模式）",
                "provider=tailscale",
            )
        else:
            _add(
                "tunnel_config",
                "公网隧道配置",
                "warn",
                "未检测到 tailscale CLI（Tailscale Funnel 不可用）",
                "provider=tailscale",
            )
    else:
        safe_provider = redact_secrets(tunnel_provider)[:32]
        _add(
            "tunnel_config",
            "公网隧道配置",
            "warn",
            f"未知的隧道提供方：{safe_provider}",
            "支持的值：cloudflare、tailscale、none",
        )

    # 11. Runtime code sync drift check (read-only SHA-256 compare when opt-in source configured)
    try:
        src_root, sync_err_code, sync_err_msg = resolve_sync_source_dir(base_dir)
    except OSError as exc:
        src_root, sync_err_code, sync_err_msg = None, "source_check_error", str(exc)
    if sync_err_code == "sync_source_not_configured":
        _add(
            "runtime_sync",
            "运行态代码同步",
            "ok",
            "未启用（按需配置 LOCAL_MCP_SYNC_SOURCE_DIR）",
            "本机源码同步接口默认关闭",
        )
    elif src_root is None:
        _add(
            "runtime_sync",
            "运行态代码同步",
            "warn",
            f"同步源配置异常（{sync_err_code or 'invalid'}）",
            sync_err_msg,
        )
    else:
        in_sync_cnt = 0
        drifted_paths: list[str] = []
        missing_paths: list[str] = []
        unsafe_paths: list[str] = []
        try:
            sync_candidates = discover_sync_files(src_root)
        except OSError as exc:
            sync_candidates = []
            _add("runtime_sync", "运行态代码同步", "warn", "扫描同步源目录失败", str(exc))
            sync_err_code = "scan_failed"
        if sync_err_code != "scan_failed":
            for rel in sync_candidates:
                src_status, src_hash = _file_sha256_safe(src_root / rel, root=src_root)
                if src_status == "missing":
                    continue
                if src_status != "ok" or src_hash is None:
                    unsafe_paths.append(rel)
                    continue
                dst_status, dst_hash = _file_sha256_safe(base_dir / rel, root=base_dir)
                if dst_status == "missing":
                    missing_paths.append(rel)
                elif dst_status != "ok" or dst_hash is None:
                    unsafe_paths.append(rel)
                elif dst_hash != src_hash:
                    drifted_paths.append(rel)
                else:
                    in_sync_cnt += 1
            total_checked = in_sync_cnt + len(drifted_paths) + len(missing_paths) + len(unsafe_paths)
            if total_checked == 0:
                _add(
                    "runtime_sync",
                    "运行态代码同步",
                    "warn",
                    "同步源未匹配到任何可校验的白名单文件",
                    "请检查 LOCAL_MCP_SYNC_SOURCE_DIR 是否指向仓库根目录",
                )
            elif not drifted_paths and not missing_paths and not unsafe_paths:
                _add(
                    "runtime_sync",
                    "运行态代码同步",
                    "ok",
                    f"运行态与源码完全一致（{in_sync_cnt} 个文件）",
                    f"已校验源码目录（{src_root.name}）",
                )
            else:
                issues = drifted_paths + missing_paths + unsafe_paths
                sample = issues[:5]
                extra = len(issues) - len(sample)
                sample_txt = ", ".join(sample) + (f" 等共 {len(issues)} 项" if extra > 0 else "")
                parts = []
                if drifted_paths:
                    parts.append(f"{len(drifted_paths)} 个文件漂移")
                if missing_paths:
                    parts.append(f"{len(missing_paths)} 个未同步")
                if unsafe_paths:
                    parts.append(f"{len(unsafe_paths)} 个符号链接或不可读")
                _add(
                    "runtime_sync",
                    "运行态代码同步",
                    "warn",
                    f"检测到{'、'.join(parts)}（共 {total_checked} 项）",
                    f"差异文件：{sample_txt}",
                )

    # 12. Optional Chrome CDP loopback reachability check (strictly loopback, opt-in only)
    cdp_host = (os.environ.get("MCP_CHROME_CDP_HOST") or os.environ.get("CHROME_CDP_HOST") or "").strip().lower()
    raw_cdp_port = (os.environ.get("MCP_CHROME_CDP_PORT") or os.environ.get("CHROME_CDP_PORT") or "").strip()
    watcher_cdp_port = watcher.get("cdp_port") if (w_enabled and isinstance(watcher, dict)) else None
    if cdp_host not in _LOOPBACK_HOSTS:
        _add(
            "chrome_cdp",
            "Chrome CDP 本地调试端口",
            "warn",
            "CDP 主机非本机回环地址，已拒绝探测（安全限制）",
            "仅允许探测 127.0.0.1 / localhost / ::1",
        )
    elif not raw_cdp_port and watcher_cdp_port is None:
        _add(
            "chrome_cdp",
            "Chrome CDP 本地调试端口",
            "ok",
            "未启用（未配置本地 CDP 端口）",
            "按需配置 MCP_CHROME_CDP_PORT 后启用回环连通性检查",
        )
    else:
        port_candidate: Any = raw_cdp_port if raw_cdp_port else watcher_cdp_port
        cdp_port: int | None = None
        port_str = str(port_candidate).strip()
        if not isinstance(port_candidate, bool) and port_str.isascii() and port_str.isdigit():
            parsed = int(port_str)
            if 1 <= parsed <= 65535:
                cdp_port = parsed
        probe_host = "::1" if cdp_host == "::1" else "127.0.0.1"
        host_display = f"[::1]:{cdp_port}" if probe_host == "::1" else f"127.0.0.1:{cdp_port}"
        if cdp_port is None:
            _add(
                "chrome_cdp",
                "Chrome CDP 本地调试端口",
                "warn",
                "CDP 端口配置无效（需为 1-65535 的整数）",
                f"当前配置值：{redact_secrets(port_str)[:32]}",
            )
        elif _probe_loopback_tcp(cdp_port, host=probe_host):
            _add(
                "chrome_cdp",
                "Chrome CDP 本地调试端口",
                "ok",
                f"本机 CDP 端口 {host_display} 可连通",
                "仅执行 0.3s 本机回环 TCP 探测",
            )
        else:
            _add(
                "chrome_cdp",
                "Chrome CDP 本地调试端口",
                "warn",
                f"本机 CDP 端口 {host_display} 未监听",
                "如需无头/CDP 复用，请确认本机 Chrome 已开启远程调试端口",
            )

    ok_cnt = sum(1 for c in checks if c["status"] == "ok")
    warn_cnt = sum(1 for c in checks if c["status"] == "warn")
    err_cnt = sum(1 for c in checks if c["status"] == "error")
    overall = "error" if err_cnt > 0 else ("warn" if warn_cnt > 0 else "ok")
    elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
    return {
        "ok": True,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_ms": elapsed_ms,
        "workspace": str(ws),
        "can_hot_switch": can_hot_switch,
        "summary": {
            "ok": ok_cnt,
            "warn": warn_cnt,
            "error": err_cnt,
            "total": len(checks),
            "status": overall,
        },
        "checks": checks,
    }
