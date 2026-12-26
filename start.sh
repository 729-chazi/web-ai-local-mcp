#!/bin/bash

set -u
umask 077

# Resolve real script directory even when invoked via symlink (compatible with macOS Bash 3.2)
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in
    /*) ;;
    *) SOURCE="$DIR/$SOURCE" ;;
  esac
done
SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
ENV_FILE="$SCRIPT_DIR/.env"

# Safe KEY=VALUE loader for .env (avoids arbitrary shell execution via `source`)
if [ -f "$ENV_FILE" ]; then
  while IFS= read -r raw_line || [ -n "$raw_line" ]; do
    line="${raw_line%$'\r'}"
    case "$line" in
      ''|\#*) continue ;;
    esac
    if [[ "$line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      val="${BASH_REMATCH[2]}"
      # Strip matching surrounding single or double quotes
      if [[ "$val" =~ ^\"(.*)\"$ ]]; then
        val="${BASH_REMATCH[1]}"
      elif [[ "$val" =~ ^\'(.*)\'$ ]]; then
        val="${BASH_REMATCH[1]}"
      fi
      export "$key=$val"
    fi
  done < "$ENV_FILE"
fi

WORKSPACE_DIR="${LOCAL_MCP_WORKSPACE:-${GEMINI_MCP_WORKSPACE:-$HOME}}"
PORT="${MCP_PORT:-8765}"
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
SERVER_SCRIPT="$SCRIPT_DIR/server.py"
MCP_LOG="$SCRIPT_DIR/mcp-server.log"
CF_LOG="$SCRIPT_DIR/cloudflared.log"
TS_LOG="$SCRIPT_DIR/tailscale-funnel.log"
ACTIVITY_LOG="$SCRIPT_DIR/activity.log"
TUNNEL_PROVIDER="$(printf '%s' "${MCP_TUNNEL_PROVIDER:-cloudflare}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
if [ -z "$TUNNEL_PROVIDER" ]; then
  TUNNEL_PROVIDER="cloudflare"
fi

MCP_PID=""
CF_PID=""
TAIL_PID=""
LOCK_DIR="$SCRIPT_DIR/.start.lock.d"
OWNS_LOCK=0

FORCE_RESTART=0
case "$(printf '%s' "${MCP_FORCE_RESTART:-0}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')" in
  1|true|yes|on) FORCE_RESTART=1 ;;
esac
for arg in ${@+"$@"}; do
  case "$arg" in
    --force|-f) FORCE_RESTART=1 ;;
  esac
done

pause_before_exit() {
  if [ -t 0 ] && [ "${MCP_NO_PAUSE:-0}" != "1" ]; then
    read -r -p "按回车键关闭此窗口..." || true
  fi
}

is_active_launcher_pid() {
  local pid="$1"
  if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]] || [ "$pid" = "$$" ]; then
    return 1
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    return 1
  fi
  local cmd=""
  cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  case "$cmd" in
    *start.sh*|*bash*|*zsh*|*/sh\ *|sh\ *|*.command*) return 0 ;;
  esac
  return 1
}

acquire_launcher_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s\n' "$$" > "$LOCK_DIR/pid"
    printf '%s\n' "$PORT" > "$LOCK_DIR/port"
    OWNS_LOCK=1
    return 0
  fi

  local lock_pid=""
  lock_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [ -z "$lock_pid" ]; then
    sleep 0.2
    lock_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  fi

  if [ -z "$lock_pid" ]; then
    # Guard against TOCTOU race on slow/waking external drives: only reclaim an
    # empty lock directory if it is at least 10 seconds old.
    if ! python3 -c 'import os, sys, time; sys.exit(0 if (time.time() - os.path.getmtime(sys.argv[1])) >= 10 else 1)' "$LOCK_DIR" 2>/dev/null; then
      echo "ℹ️  检测到另一个启动窗口正在初始化，已取消重复启动。"
      pause_before_exit
      exit 0
    fi
    rm -rf "$LOCK_DIR" 2>/dev/null || true
  elif is_active_launcher_pid "$lock_pid"; then
    if [ "$FORCE_RESTART" -eq 1 ]; then
      echo "ℹ️  检测到已有启动窗口 (PID ${lock_pid})，按 --force 模式正在优雅关闭旧实例..."
      local old_cf_pid="" old_mcp_pid=""
      if [ -f "$LOCK_DIR/cf.pid" ]; then
        old_cf_pid="$(cat "$LOCK_DIR/cf.pid" 2>/dev/null || true)"
      fi
      if [ -f "$LOCK_DIR/mcp.pid" ]; then
        old_mcp_pid="$(cat "$LOCK_DIR/mcp.pid" 2>/dev/null || true)"
      fi
      kill_with_fallback "$lock_pid"
      if [ -n "$old_cf_pid" ] && [ "$old_cf_pid" != "$$" ] && [[ "$old_cf_pid" =~ ^[0-9]+$ ]]; then
        local cf_cmd=""
        cf_cmd="$(ps -p "$old_cf_pid" -o command= 2>/dev/null || true)"
        if echo "$cf_cmd" | grep -Eq '(cloudflared|tailscale)'; then
          kill_with_fallback "$old_cf_pid"
        fi
      fi
      if [ -n "$old_mcp_pid" ] && [ "$old_mcp_pid" != "$$" ] && [[ "$old_mcp_pid" =~ ^[0-9]+$ ]]; then
        local mcp_cmd=""
        mcp_cmd="$(ps -p "$old_mcp_pid" -o command= 2>/dev/null || true)"
        if echo "$mcp_cmd" | grep -Fq "server.py"; then
          kill_with_fallback "$old_mcp_pid"
        fi
      fi
      rm -rf "$LOCK_DIR" 2>/dev/null || true
    else
      echo "ℹ️  本地 MCP 服务已在另一个终端窗口中运行（启动进程 PID ${lock_pid}，端口 ${PORT}）。"
      echo "   为避免中断现有连接或引发 502，已取消重复启动；请直接切回原有终端窗口。"
      echo "   本机监控页：http://127.0.0.1:${PORT}/activity"
      echo "   如需强制重启替换旧实例，请运行：./start.sh --force"
      pause_before_exit
      exit 0
    fi
  else
    rm -rf "$LOCK_DIR" 2>/dev/null || true
  fi

  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s\n' "$$" > "$LOCK_DIR/pid"
    printf '%s\n' "$PORT" > "$LOCK_DIR/port"
    OWNS_LOCK=1
    return 0
  fi

  echo "ℹ️  检测到另一个启动窗口正在初始化，已取消重复启动。"
  pause_before_exit
  exit 0
}

kill_with_fallback() {
  local pid="$1"
  if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
    return
  fi
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! kill -0 "$pid" 2>/dev/null; then
      wait "$pid" 2>/dev/null || true
      return
    fi
    sleep 0.2
  done
  kill -9 "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
}

CLEANED_UP=0
cleanup() {
  if [ "$CLEANED_UP" -eq 1 ]; then
    return
  fi
  CLEANED_UP=1
  if [ -n "$TAIL_PID" ] || [ -n "$CF_PID" ] || [ -n "$MCP_PID" ]; then
    echo ""
    echo "正在安全关闭本地连接..."
    kill_with_fallback "$TAIL_PID"
    kill_with_fallback "$CF_PID"
    kill_with_fallback "$MCP_PID"
    TAIL_PID=""
    CF_PID=""
    MCP_PID=""
    echo "已断开连接，可以安全关闭窗口。"
  fi
  if [ "$OWNS_LOCK" -eq 1 ] && [ -d "$LOCK_DIR" ]; then
    local lock_pid=""
    lock_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -z "$lock_pid" ] || [ "$lock_pid" = "$$" ]; then
      rm -rf "$LOCK_DIR" 2>/dev/null || true
    fi
    OWNS_LOCK=0
  fi
}

on_signal() {
  cleanup
  exit 0
}

trap cleanup EXIT
trap on_signal INT TERM HUP

clear 2>/dev/null || true
echo "=================================================="
echo "   web-ai-local-mcp — 网页 AI 本地开发桥梁"
echo "=================================================="
echo ""

# Validate PORT & TUNNEL_PROVIDER
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "❌ 无效端口号：$PORT（请在 .env 中设置 1-65535 之间的整数）"
  pause_before_exit
  exit 1
fi

case "$TUNNEL_PROVIDER" in
  cloudflare|tailscale) ;;
  *)
    echo "❌ 无效隧道类型：MCP_TUNNEL_PROVIDER=${TUNNEL_PROVIDER}（仅支持 cloudflare 或 tailscale）"
    pause_before_exit
    exit 1
    ;;
esac

# 0. 单实例互斥锁（防止双击重复启动暗杀旧后端或留下僵尸隧道导致 502）
acquire_launcher_lock

# 1. 检查工作目录是否存在（支持外接硬盘挂载检测）
if [ ! -d "$WORKSPACE_DIR" ]; then
  echo "❌ 未检测到项目目录（如使用外接硬盘，请先插上硬盘后重试）："
  echo "   $WORKSPACE_DIR"
  echo ""
  echo "💡 可在 .env 中设置 LOCAL_MCP_WORKSPACE=/你的项目路径"
  cleanup
  pause_before_exit
  exit 1
fi
echo "✅ 已检测到工作目录：$WORKSPACE_DIR"

# 2. 自动创建虚拟环境并安装依赖（首次运行或依赖残缺时自动修复，校验 Python >= 3.10）
if [ ! -x "$PYTHON_BIN" ] || ! "$PYTHON_BIN" -c "import mcp" >/dev/null 2>&1; then
  if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
    echo "❌ 需要 Python 3.10 或更高版本，请先安装（例如：brew install python@3.12）"
    cleanup
    pause_before_exit
    exit 1
  fi
  echo "📦 正在准备 Python 虚拟环境并安装依赖..."
  if [ ! -x "$PYTHON_BIN" ]; then
    python3 -m venv "$SCRIPT_DIR/.venv" || {
      rm -rf "$SCRIPT_DIR/.venv"
      echo "❌ 创建虚拟环境失败，请确认 Python 3.10+ 环境正常"
      cleanup
      pause_before_exit
      exit 1
    }
  fi
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt" || {
    echo "❌ 安装依赖失败，请检查网络连接后重试"
    cleanup
    pause_before_exit
    exit 1
  }
fi

# 3. 检查隧道工具（cloudflared 或 tailscale）
CLOUDFLARED_BIN=""
TAILSCALE_BIN=""
if [ "$TUNNEL_PROVIDER" = "tailscale" ]; then
  TAILSCALE_BIN="$(command -v tailscale || true)"
  if [ -z "$TAILSCALE_BIN" ]; then
    for candidate in /Applications/Tailscale.app/Contents/MacOS/Tailscale /opt/homebrew/bin/tailscale /usr/local/bin/tailscale; do
      if [ -x "$candidate" ]; then
        TAILSCALE_BIN="$candidate"
        break
      fi
    done
  fi
  if [ -z "$TAILSCALE_BIN" ]; then
    echo "❌ 未找到 tailscale，请先安装 Tailscale（https://tailscale.com/download 或 brew install --cask tailscale）"
    cleanup
    pause_before_exit
    exit 1
  fi
else
  CLOUDFLARED_BIN="$(command -v cloudflared || true)"
  if [ -z "$CLOUDFLARED_BIN" ]; then
    for candidate in /opt/homebrew/bin/cloudflared /usr/local/bin/cloudflared; do
      if [ -x "$candidate" ]; then
        CLOUDFLARED_BIN="$candidate"
        break
      fi
    done
  fi

  if [ -z "$CLOUDFLARED_BIN" ]; then
    echo "❌ 未找到 cloudflared，请先安装：brew install cloudflared"
    cleanup
    pause_before_exit
    exit 1
  fi
fi

# 4. 检查同端口是否已有本地 MCP 实例（默认拒绝重复启动，仅 --force 时替换）
EXISTING_PIDS="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$EXISTING_PIDS" ]; then
  for pid in $EXISTING_PIDS; do
    CMD_LINE="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    IS_MCP_PROC=0
    if echo "$CMD_LINE" | grep -Fq "$SERVER_SCRIPT"; then
      IS_MCP_PROC=1
    elif echo "$CMD_LINE" | grep -Fq "server.py" && curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
      IS_MCP_PROC=1
    fi
    if [ "$IS_MCP_PROC" -eq 1 ]; then
      if [ "$FORCE_RESTART" -eq 1 ]; then
        echo "ℹ️  检测到旧的本地 MCP 服务 (PID $pid)，按 --force 模式正在重启..."
        kill_with_fallback "$pid"
      else
        echo "ℹ️  检测到本地 MCP 服务已在运行（PID ${pid}，端口 ${PORT}）。"
        echo "   为避免中断已有连接或引发 502，已取消重复启动；请直接切回原有终端窗口。"
        echo "   本机监控页：http://127.0.0.1:${PORT}/activity"
        echo "   如需强制重启替换旧实例，请运行：./start.sh --force"
        cleanup
        pause_before_exit
        exit 0
      fi
    else
      echo "❌ 本地端口 $PORT 已被其他程序占用（PID: $pid - $CMD_LINE）。"
      cleanup
      pause_before_exit
      exit 1
    fi
  done
fi

# 5. 获取或生成 32 位随机密钥
SECRET="$(LOCAL_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --print-secret)"
if [ -z "$SECRET" ]; then
  echo "❌ 生成或读取 32 位随机密钥失败。"
  cleanup
  pause_before_exit
  exit 1
fi

# 6. 启动本地 MCP 服务（兼容 macOS 默认 Bash 3.2 空数组展开）
BIND_HOST="${LOCAL_MCP_HOST:-0.0.0.0}"
echo "🚀 正在启动本地 MCP 服务 ($BIND_HOST:$PORT)..."
: > "$MCP_LOG"
EXTRA_ARGS=()
if [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "1" ] || [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "true" ]; then
  EXTRA_ARGS+=("--require-change-summary")
fi
if [ "${MCP_ALLOW_GUI_SUDO:-0}" = "1" ] || [ "${MCP_ALLOW_GUI_SUDO:-0}" = "true" ]; then
  EXTRA_ARGS+=("--allow-gui-sudo")
fi
LOCAL_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --host "$BIND_HOST" --port "$PORT" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} > "$MCP_LOG" 2>&1 &
MCP_PID=$!
if [ "$OWNS_LOCK" -eq 1 ] && [ -d "$LOCK_DIR" ]; then
  printf '%s\n' "$MCP_PID" > "$LOCK_DIR/mcp.pid" 2>/dev/null || true
fi

SERVER_READY=0
for _ in $(seq 1 40); do
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    break
  fi
  if curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && kill -0 "$MCP_PID" 2>/dev/null; then
    SERVER_READY=1
    break
  fi
  sleep 0.3
done

if [ "$SERVER_READY" -ne 1 ]; then
  echo "❌ 本地 MCP 服务启动失败，日志如下："
  tail -n 20 "$MCP_LOG" 2>/dev/null || true
  cleanup
  pause_before_exit
  exit 1
fi
echo "✅ 本地 MCP 服务已就绪"

# 7. 启动公网安全隧道（默认 Cloudflare 临时隧道；设 MCP_TUNNEL_PROVIDER=tailscale 启用免费永久 *.ts.net 域名）
TUNNEL_BASE=""
IS_PERMANENT_TUNNEL=0

if [ "$TUNNEL_PROVIDER" = "tailscale" ]; then
  echo "🌐 正在连接 Tailscale Funnel（免费永久固定域名模式），请稍等几秒..."
  TS_STATUS_JSON="$("$TAILSCALE_BIN" status --json 2>/dev/null || true)"
  TS_RC=0
  TS_INFO="$(printf '%s' "$TS_STATUS_JSON" | "$PYTHON_BIN" -c '
import json, re, sys
raw = sys.stdin.read().strip()
if not raw:
    sys.exit(2)
try:
    data = json.loads(raw)
except Exception:
    sys.exit(2)
state = str(data.get("BackendState") or "")
dns = str((data.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
if state != "Running":
    print("NOT_RUNNING:" + state)
    sys.exit(3)
if not re.fullmatch(r"[a-z0-9.-]+\.ts\.net", dns):
    print("NO_DNS:" + dns)
    sys.exit(4)
print(dns)
' 2>/dev/null)" || TS_RC=$?
  TS_RC="${TS_RC:-0}"
  if [ "$TS_RC" -ne 0 ] || [ -z "$TS_INFO" ]; then
    echo "❌ Tailscale 未就绪（${TS_INFO:-无法读取 status --json}）。"
    echo "   请先打开 Tailscale 并登录账号，并在管理后台开启 MagicDNS 与 HTTPS/Funnel 后重试。"
    cleanup
    pause_before_exit
    exit 1
  fi

  : > "$TS_LOG"
  "$TAILSCALE_BIN" funnel --https=443 "http://127.0.0.1:$PORT" > "$TS_LOG" 2>&1 &
  CF_PID=$!
  if [ "$OWNS_LOCK" -eq 1 ] && [ -d "$LOCK_DIR" ]; then
    printf '%s\n' "$CF_PID" > "$LOCK_DIR/cf.pid" 2>/dev/null || true
  fi

  for _ in $(seq 1 40); do
    if ! kill -0 "$CF_PID" 2>/dev/null; then
      break
    fi
    if grep -Fq "Available on the internet" "$TS_LOG" 2>/dev/null; then
      TUNNEL_BASE="https://${TS_INFO}"
      IS_PERMANENT_TUNNEL=1
      break
    fi
    if "$TAILSCALE_BIN" funnel status --json 2>/dev/null | "$PYTHON_BIN" -c '
import json, sys
dns, port = sys.argv[1], sys.argv[2]
try:
    data = json.loads(sys.stdin.read() or "{}")
except Exception:
    sys.exit(1)
host_key = f"{dns}:443"
allow = (data.get("AllowFunnel") or {}).get(host_key) is True
handlers = ((data.get("Web") or {}).get(host_key) or {}).get("Handlers") or {}
expected = f"http://127.0.0.1:{port}"
matched = any(
    isinstance(h, dict) and str(h.get("Proxy") or "").rstrip("/") == expected
    for h in handlers.values()
)
sys.exit(0 if (allow and matched) else 1)
' "$TS_INFO" "$PORT" 2>/dev/null; then
      TUNNEL_BASE="https://${TS_INFO}"
      IS_PERMANENT_TUNNEL=1
      break
    fi
    sleep 0.5
  done

  if [ -z "$TUNNEL_BASE" ]; then
    echo "❌ 未能启动 Tailscale Funnel（若首次使用，请按下方日志中的授权链接开启 Funnel 后重试）："
    tail -n 25 "$TS_LOG" 2>/dev/null || true
    cleanup
    pause_before_exit
    exit 1
  fi
else
  echo "🌐 正在连接 Cloudflare 临时安全隧道（HTTP/2 模式），请稍等几秒..."
  : > "$CF_LOG"
  NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}" \
  no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}" \
  "$CLOUDFLARED_BIN" tunnel --no-autoupdate --protocol http2 --url "http://127.0.0.1:$PORT" > "$CF_LOG" 2>&1 &
  CF_PID=$!
  if [ "$OWNS_LOCK" -eq 1 ] && [ -d "$LOCK_DIR" ]; then
    printf '%s\n' "$CF_PID" > "$LOCK_DIR/cf.pid" 2>/dev/null || true
  fi

  for _ in $(seq 1 60); do
    if ! kill -0 "$CF_PID" 2>/dev/null; then
      break
    fi
    TUNNEL_BASE="$(grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com' "$CF_LOG" | head -n 1 || true)"
    if [ -n "$TUNNEL_BASE" ]; then
      break
    fi
    sleep 0.5
  done

  if [ -z "$TUNNEL_BASE" ]; then
    echo "❌ 未能获取到 Cloudflare 隧道网址，请检查网络或代理后重试。日志如下："
    tail -n 20 "$CF_LOG" 2>/dev/null || true
    cleanup
    pause_before_exit
    exit 1
  fi
fi

FULL_MCP_URL="${TUNNEL_BASE}/mcp/${SECRET}"
printf '%s' "$FULL_MCP_URL" | pbcopy 2>/dev/null || true

echo ""
echo "======================================================================"
if [ "$IS_PERMANENT_TUNNEL" -eq 1 ]; then
  echo "🎉 Tailscale Funnel 永久固定域名已启动！请把下面这整行网址粘贴到网页 AI 的自定义 MCP："
else
  echo "🎉 连接已成功启动！请把下面这整行网址粘贴到网页 AI 的自定义 MCP："
fi
echo ""
echo "  $FULL_MCP_URL"
echo ""
if [ "$IS_PERMANENT_TUNNEL" -eq 1 ]; then
  echo "📋 （macOS 已自动复制到剪贴板，后续重启无需再修改网页 AI 里的 MCP 网址）"
else
  echo "📋 （macOS 已自动复制到剪贴板，建议等待 5～10 秒 DNS 生效后再粘贴连接）"
fi
echo ""
echo "👀 本机实时改动监控页（仅限本机浏览器打开，支持按项目筛选与红绿 Diff）："
echo "  http://127.0.0.1:${PORT}/activity"
echo ""
echo "💡 提示："
if [ "$IS_PERMANENT_TUNNEL" -eq 1 ]; then
  echo "  1. 当前为 Tailscale Funnel 免费永久地址，以后重新启动无需在 Gemini 网页版删旧重加。"
else
  echo "  1. Gemini 网页版不支持直接修改已有 MCP 网址，重开隧道后需先删除旧连接再重新添加（或在 .env 设 MCP_TUNNEL_PROVIDER=tailscale 启用免费永久域名）。"
fi
echo "  2. 连上后建议将关联应用权限设为「始终允许」，避免每次操作反复弹窗。"
if [ "$IS_PERMANENT_TUNNEL" -eq 1 ]; then
  echo "  3. 用完按 Control + C 或直接关闭此窗口即可安全断开（前台隧道会自动关闭；如强杀终端后需手动确认关闭，可运行 tailscale funnel --https=443 off）。"
else
  echo "  3. 用完按 Control + C 或直接关闭此窗口即可安全断开（前台隧道会自动关闭，不长期暴露公网）。"
fi
echo "======================================================================"
echo ""
case "$(printf '%s' "${MCP_TERMINAL_LOG_ALL:-1}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')" in
  0|false|no|off)
    echo "📡 实时操作播报（当前仅显示修改、写入、命令与报错；设 MCP_TERMINAL_LOG_ALL=1 可显示全部操作）："
    ;;
  *)
    echo "📡 实时操作播报（网页 AI 读写文件、搜索、查记忆或执行命令都会实时显示在下方）："
    ;;
esac
echo ""

touch "$ACTIVITY_LOG"
tail -n 0 -F "$ACTIVITY_LOG" &
TAIL_PID=$!

# 同时监控本地 MCP 服务与 Cloudflare 隧道，任一异常退出即提示并清理
while true; do
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    echo ""
    echo "⚠️  本地 MCP 服务已意外退出，日志最后 15 行："
    tail -n 15 "$MCP_LOG" 2>/dev/null || true
    break
  fi
  if ! kill -0 "$CF_PID" 2>/dev/null; then
    echo ""
    if [ "$TUNNEL_PROVIDER" = "tailscale" ]; then
      echo "⚠️  Tailscale Funnel 隧道已退出。"
    else
      echo "⚠️  Cloudflare 隧道已退出。"
    fi
    break
  fi
  sleep 2
done
cleanup
pause_before_exit
