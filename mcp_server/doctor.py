"""环境自检模块（/activity Doctor），从 server.py 拆出以便独立维护。"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import shutil
import stat
import sys
import time
from typing import Any, Callable

from orchestrator.guard import get_orchestrator_mode
from secrets_guard import redact_secrets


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
