#!/bin/bash

set -u
umask 077

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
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
ACTIVITY_LOG="$SCRIPT_DIR/activity.log"

MCP_PID=""
CF_PID=""
TAIL_PID=""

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
    echo "正在安全關閉本地連線..."
    kill_with_fallback "$TAIL_PID"
    kill_with_fallback "$CF_PID"
    kill_with_fallback "$MCP_PID"
    echo "已斷開連線，可以安全關閉視窗。"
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
echo "   web-ai-local-mcp — 網頁 AI 本地開發橋梁"
echo "=================================================="
echo ""

# Validate PORT
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "❌ 無效埠號：$PORT（請在 .env 中設定 1-65535 之間的整數）"
  read -r -p "按回車鍵關閉此視窗..."
  exit 1
fi

# 1. 檢查工作目錄是否存在（支援外接硬碟掛載偵測）
if [ ! -d "$WORKSPACE_DIR" ]; then
  echo "❌ 未偵測到專案目錄（如使用外接硬碟，請先插上硬碟後重試）："
  echo "   $WORKSPACE_DIR"
  echo ""
  echo "💡 可在 .env 中設定 LOCAL_MCP_WORKSPACE=/你的專案路徑"
  read -r -p "按回車鍵關閉此視窗..."
  exit 1
fi
echo "✅ 已偵測到工作目錄：$WORKSPACE_DIR"

# 2. 自動建立虛擬環境並安裝依賴（首次執行）
if [ ! -x "$PYTHON_BIN" ]; then
  echo "📦 首次執行，正在建立 Python 虛擬環境並安裝依賴..."
  python3 -m venv "$SCRIPT_DIR/.venv" || {
    echo "❌ 建立虛擬環境失敗，請確認已安裝 Python 3.10+"
    read -r -p "按回車鍵關閉此視窗..."
    exit 1
  }
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt" || {
    echo "❌ 安裝依賴失敗，請檢查網路連線"
    read -r -p "按回車鍵關閉此視窗..."
    exit 1
  }
fi

# 3. 檢查 cloudflared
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
  echo "❌ 未找到 cloudflared，請先安裝：brew install cloudflared"
  read -r -p "按回車鍵關閉此視窗..."
  exit 1
fi

# 4. 清理同埠舊例項（等待埠徹底釋放）
EXISTING_PIDS="$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$EXISTING_PIDS" ]; then
  for pid in $EXISTING_PIDS; do
    CMD_LINE="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if echo "$CMD_LINE" | grep -q "server.py"; then
      echo "ℹ️  偵測到舊的本地 MCP 服務 (PID $pid)，正在重啟..."
      kill_with_fallback "$pid"
    else
      echo "❌ 本地埠 $PORT 已被其他程式佔用（PID: $pid - $CMD_LINE）。"
      read -r -p "按回車鍵關閉此視窗..."
      exit 1
    fi
  done
fi

# 5. 獲取或生成 32 位隨機金鑰
SECRET="$(LOCAL_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --print-secret)"
if [ -z "$SECRET" ]; then
  echo "❌ 生成或讀取 32 位隨機金鑰失敗。"
  read -r -p "按回車鍵關閉此視窗..."
  exit 1
fi

# 6. 啟動本地 MCP 服務（相容 macOS 預設 Bash 3.2 空陣列展開）
echo "🚀 正在啟動本地 MCP 服務 (127.0.0.1:$PORT)..."
: > "$MCP_LOG"
EXTRA_ARGS=()
if [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "1" ] || [ "${MCP_REQUIRE_CHANGE_SUMMARY:-0}" = "true" ]; then
  EXTRA_ARGS+=("--require-change-summary")
fi
if [ "${MCP_ALLOW_GUI_SUDO:-0}" = "1" ] || [ "${MCP_ALLOW_GUI_SUDO:-0}" = "true" ]; then
  EXTRA_ARGS+=("--allow-gui-sudo")
fi
LOCAL_MCP_WORKSPACE="$WORKSPACE_DIR" "$PYTHON_BIN" "$SERVER_SCRIPT" --host 127.0.0.1 --port "$PORT" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} > "$MCP_LOG" 2>&1 &
MCP_PID=$!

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
  echo "❌ 本地 MCP 服務啟動失敗，日誌如下："
  tail -n 20 "$MCP_LOG" 2>/dev/null || true
  read -r -p "按回車鍵關閉此視窗..."
  exit 1
fi
echo "✅ 本地 MCP 服務已就緒"

# 7. 啟動 Cloudflare 臨時安全隧道（預設強制 HTTP/2，避免代理環境下 QUIC 斷流報 530）
echo "🌐 正在連線 Cloudflare 臨時安全隧道（HTTP/2 模式），請稍等幾秒..."
: > "$CF_LOG"
"$CLOUDFLARED_BIN" tunnel --no-autoupdate --protocol http2 --url "http://127.0.0.1:$PORT" > "$CF_LOG" 2>&1 &
CF_PID=$!

TUNNEL_BASE=""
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
  echo "❌ 未能獲取到 Cloudflare 隧道網址，請檢查網路或代理後重試。日誌如下："
  tail -n 20 "$CF_LOG" 2>/dev/null || true
  read -r -p "按回車鍵關閉此視窗..."
  exit 1
fi

FULL_MCP_URL="${TUNNEL_BASE}/mcp/${SECRET}"
printf '%s' "$FULL_MCP_URL" | pbcopy 2>/dev/null || true

echo ""
echo "======================================================================"
echo "🎉 連線已成功啟動！請把下面這整行網址貼上到網頁 AI 的自訂 MCP："
echo ""
echo "  $FULL_MCP_URL"
echo ""
echo "📋 （macOS 已自動複製到剪貼簿，建議等待 5～10 秒 DNS 生效後再貼上連線）"
echo ""
echo "👀 本機即時改動監控頁（僅限本機瀏覽器開啟，支援按專案篩選與紅綠 Diff）："
echo "  http://127.0.0.1:${PORT}/activity"
echo ""
echo "💡 提示："
echo "  1. Gemini 網頁版不支援直接修改已有 MCP 網址，重開隧道後需先刪除舊連線再重新新增。"
echo "  2. 連上後建議將關聯應用權限設為「始終允許」，避免每次操作反覆彈出視窗。"
echo "  3. 用完按 Control + C 或直接關閉此視窗即可安全斷開。"
echo "======================================================================"
echo ""
echo "📡 即時操作播報（網頁 AI 修改檔案或執行命令時會立刻顯示在下方）："
echo ""

touch "$ACTIVITY_LOG"
tail -n 0 -f "$ACTIVITY_LOG" &
TAIL_PID=$!

# 同時監控本地 MCP 服務與 Cloudflare 隧道，任一異常結束即提示並清理
while true; do
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    echo ""
    echo "⚠️  本地 MCP 服務已意外結束，日誌最後 15 行："
    tail -n 15 "$MCP_LOG" 2>/dev/null || true
    break
  fi
  if ! kill -0 "$CF_PID" 2>/dev/null; then
    echo ""
    echo "⚠️  Cloudflare 隧道已結束。"
    break
  fi
  sleep 2
done
read -r -p "按回車鍵關閉此視窗..."
