#!/bin/bash

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$SCRIPT_DIR/.env"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

WORKSPACE_DIR="${GEMINI_MCP_WORKSPACE:-$HOME}"
PORT="${MCP_PORT:-8765}"
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
SERVER_SCRIPT="$SCRIPT_DIR/server.py"
MCP_LOG="$SCRIPT_DIR/mcp-server.log"
CF_LOG="$SCRIPT_DIR/cloudflared.log"
ACTIVITY_LOG="$SCRIPT_DIR/activity.log"

MCP_PID=""
CF_PID=""
TAIL_PID=""

CLEANED_UP=0
cleanup() {
  if [ "$CLEANED_UP" -eq 1 ]; then
    return
  fi
  CLEANED_UP=1
  echo ""
  echo "正在安全关闭本地连接..."
  if [ -n "$TAIL_PID" ] && kill -0 "$TAIL_PID" 2>/dev/null; then
    kill "$TAIL_PID" 2>/dev/null || true
    wait "$TAIL_PID" 2>/dev/null || true
  fi
  if [ -n "$CF_PID" ] && kill -0 "$CF_PID" 2>/dev/null; then
    kill "$CF_PID" 2>/dev/null || true
    wait "$CF_PID" 2>/dev/null || true
  fi
  if [ -n "$MCP_PID" ] && kill -0 "$MCP_PID" 2>/dev/null; then
    kill "$MCP_PID" 2>/dev/null || true
    wait "$MCP_PID" 2>/dev/null || true
  fi
  echo "已断开连接，可以安全关闭窗口。"
}

on_signal() {
  cleanup
  exit 0
}

trap cleanup EXIT
trap on_signal INT TERM HUP

clear 2>/dev/null || true
echo "=================================================="
echo "   gemini-local-mcp — Gemini Web 本地开发桥梁"
echo "=================================================="
echo ""

# 1. 检查工作目录是否存在（支持外接硬盘挂载检测）
if [ ! -d "$WORKSPACE_DIR" ]; then
  echo "❌ 未检测到项目目录（如使用外接硬盘，请先插上硬盘后重试）："
  echo "   $WORKSPACE_DIR"
  echo ""
  echo "💡 可在 .env 中设置 GEMINI_MCP_WORKSPACE=/你的项目路径"
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi
echo "✅ 已检测到工作目录：$WORKSPACE_DIR"

# 2. 自动创建虚拟环境并安装依赖（首次运行）
if [ ! -x "$PYTHON_BIN" ]; then
  echo "📦 首次运行，正在创建 Python 虚拟环境并安装依赖..."
  python3 -m venv "$SCRIPT_DIR/.venv" || {
    echo "❌ 创建虚拟环境失败，请确认已安装 Python 3.10+"
    read -r -p "按回车键关闭此窗口..."
    exit 1
  }
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt" || {
    echo "❌ 安装依赖失败，请检查网络连接"
    read -r -p "按回车键关闭此窗口..."
    exit 1
  }
fi

# 3. 检查 cloudflared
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
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

# 4. 清理同端口旧实例
EXISTING_PIDS="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$EXISTING_PIDS" ]; then
  for pid in $EXISTING_PIDS; do
    CMD_LINE="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if echo "$CMD_LINE" | grep -q "server.py"; then
      echo "ℹ️  检测到旧的本地 MCP 服务 (PID $pid)，正在重启..."
      kill "$pid" 2>/dev/null || true
      sleep 1
    else
      echo "❌ 本地端口 $PORT 已被其他程序占用（PID: $pid - $CMD_LINE）。"
      read -r -p "按回车键关闭此窗口..."
      exit 1
    fi
  done
fi

# 5. 获取或生成 32 位随机密钥
SECRET="$(GEMINI_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --print-secret)"
if [ -z "$SECRET" ]; then
  echo "❌ 生成或读取 32 位随机密钥失败。"
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

# 6. 启动本地 MCP 服务
echo "🚀 正在启动本地 MCP 服务 (127.0.0.1:$PORT)..."
: > "$MCP_LOG"
EXTRA_ARGS=()
if [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "1" ] || [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "true" ]; then
  EXTRA_ARGS+=("--require-change-summary")
fi
GEMINI_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --host 127.0.0.1 --port "$PORT" "${EXTRA_ARGS[@]}" > "$MCP_LOG" 2>&1 &
MCP_PID=$!

SERVER_READY=0
for _ in $(seq 1 40); do
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    break
  fi
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    SERVER_READY=1
    break
  fi
  sleep 0.3
done

if [ "$SERVER_READY" -ne 1 ]; then
  echo "❌ 本地 MCP 服务启动失败，日志如下："
  tail -n 20 "$MCP_LOG" 2>/dev/null || true
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi
echo "✅ 本地 MCP 服务已就绪"

# 7. 启动 Cloudflare 临时安全隧道
echo "🌐 正在连接 Cloudflare 临时安全隧道，请稍等几秒..."
TUNNEL_BASE=""
for ATTEMPT in 1 2; do
  : > "$CF_LOG"
  if [ "$ATTEMPT" -eq 1 ]; then
    "$CLOUDFLARED_BIN" tunnel --no-autoupdate --url "http://127.0.0.1:$PORT" > "$CF_LOG" 2>&1 &
  else
    echo "⏳ 首次连接较慢，正在切换 HTTP/2 协议重试..."
    "$CLOUDFLARED_BIN" tunnel --no-autoupdate --protocol http2 --url "http://127.0.0.1:$PORT" > "$CF_LOG" 2>&1 &
  fi
  CF_PID=$!

  for _ in $(seq 1 50); do
    if ! kill -0 "$CF_PID" 2>/dev/null; then
      break
    fi
    TUNNEL_BASE="$(grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com' "$CF_LOG" | head -n 1 || true)"
    if [ -n "$TUNNEL_BASE" ]; then
      break 2
    fi
    sleep 0.5
  done

  if kill -0 "$CF_PID" 2>/dev/null; then
    kill "$CF_PID" 2>/dev/null || true
    wait "$CF_PID" 2>/dev/null || true
  fi
  CF_PID=""
done

if [ -z "$TUNNEL_BASE" ]; then
  echo "❌ 未能获取到 Cloudflare 隧道网址，请检查网络或代理后重试。日志如下："
  tail -n 20 "$CF_LOG" 2>/dev/null || true
  read -r -p "按回车键关闭此窗口..."
  exit 1
fi

FULL_MCP_URL="${TUNNEL_BASE}/mcp/${SECRET}"
printf '%s' "$FULL_MCP_URL" | pbcopy 2>/dev/null || true

echo ""
echo "======================================================================"
echo "🎉 连接已成功启动！请把下面这整行网址粘贴到 Gemini 网页版的 Custom MCP："
echo ""
echo "  $FULL_MCP_URL"
echo ""
echo "📋 （macOS 已自动复制到剪贴板，去浏览器直接 Command + V 粘贴即可）"
echo ""
echo "👀 本机实时改动监控页（仅限本机浏览器打开，带红绿代码对比）："
echo "  http://127.0.0.1:${PORT}/activity"
echo ""
echo "💡 提示：用完按 Control + C 或直接关闭此窗口即可安全断开。"
echo "======================================================================"
echo ""
echo "📡 实时操作播报（Gemini 修改文件或执行命令时会立刻显示在下方）："
echo ""

touch "$ACTIVITY_LOG"
tail -n 0 -f "$ACTIVITY_LOG" &
TAIL_PID=$!

CF_EXIT=0
wait "$CF_PID" || CF_EXIT=$?
echo ""
echo "⚠️  Cloudflare 隧道已退出（退出码：${CF_EXIT}）。"
read -r -p "按回车键关闭此窗口..."
