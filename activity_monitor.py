"""Activity logger and localhost-only live diff monitor for gemini-local-mcp."""

from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.requests import Request

from safety import DEFAULT_WORKSPACE

BASE_DIR = Path(__file__).resolve().parent
ACTIVITY_LOG_FILE = BASE_DIR / "activity.log"
ACTIVITY_JSONL_FILE = BASE_DIR / "activity.jsonl"
MAX_MEMORY_EVENTS = 200

_LOCK = threading.Lock()
_EVENTS: deque[dict[str, Any]] = deque(maxlen=MAX_MEMORY_EVENTS)
_EVENT_SEQ = 0


def _shorten_path(raw_path: str) -> str:
    """Shorten paths under DEFAULT_WORKSPACE or HOME for readable display."""
    if not raw_path:
        return ""
    try:
        p = Path(raw_path)
        if p.is_relative_to(DEFAULT_WORKSPACE):
            return str(p.relative_to(DEFAULT_WORKSPACE))
        home = Path.home()
        if p.is_relative_to(home):
            return "~/" + str(p.relative_to(home))
    except Exception:
        pass
    return raw_path


def _load_recent_from_disk() -> None:
    """Preload recent events from activity.jsonl on server startup."""
    global _EVENT_SEQ
    if not ACTIVITY_JSONL_FILE.is_file():
        return
    try:
        lines = ACTIVITY_JSONL_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-MAX_MEMORY_EVENTS:]:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    _EVENTS.append(item)
                    _EVENT_SEQ = max(_EVENT_SEQ, int(item.get("id", 0)))
            except Exception:
                continue
    except OSError:
        pass


_load_recent_from_disk()


def record_activity(
    action: str,
    target: str,
    summary: str,
    *,
    category: str = "mutation",
    detail: str = "",
    status: str = "ok",
    print_to_terminal: bool = True,
) -> dict[str, Any]:
    """Record a tool event to memory, activity.jsonl, and activity.log."""
    global _EVENT_SEQ
    now = datetime.now()
    ts_display = now.strftime("%H:%M:%S")
    ts_iso = now.isoformat(timespec="seconds")
    short_target = _shorten_path(target)

    icons = {
        "edit_file": "✏️  修改文件",
        "write_file": "📝 写入文件",
        "run_command": "💻 执行命令",
        "read_file": "📖 读取文件",
        "list_files": "📂 查看目录",
        "search_files": "🔍 搜索代码",
    }
    label = icons.get(action, f"🔧 {action}")
    if status != "ok":
        label = f"⚠️  {label}"

    with _LOCK:
        _EVENT_SEQ += 1
        event = {
            "id": _EVENT_SEQ,
            "time": ts_display,
            "iso_time": ts_iso,
            "action": action,
            "label": label,
            "category": category,
            "target": short_target,
            "full_target": target,
            "summary": summary,
            "detail": detail[:12000] if detail else "",
            "status": status,
        }
        _EVENTS.append(event)

        try:
            with ACTIVITY_JSONL_FILE.open("a", encoding="utf-8") as jf:
                jf.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass

        if print_to_terminal:
            log_line = f"[{ts_display}] {label}：{short_target}"
            if summary:
                log_line += f"（{summary}）"
            try:
                with ACTIVITY_LOG_FILE.open("a", encoding="utf-8") as lf:
                    lf.write(log_line + "\n")
            except OSError:
                pass

    return event


def get_recent_events(only_mutations: bool = False) -> list[dict[str, Any]]:
    """Return recent events newest-first."""
    with _LOCK:
        items = list(_EVENTS)
    if only_mutations:
        items = [e for e in items if e.get("category") == "mutation"]
    items.reverse()
    return items


def is_local_only_request(request: Request) -> bool:
    """Strictly allow only direct localhost requests; block anything proxied via Cloudflare Tunnel."""
    forbidden_headers = (
        "cf-connecting-ip",
        "cf-ray",
        "cf-visitor",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-real-ip",
    )
    for h in forbidden_headers:
        if request.headers.get(h):
            return False

    host = (request.headers.get("host") or "").strip().lower()
    if not (
        host.startswith("127.0.0.1")
        or host.startswith("localhost")
        or host.startswith("[::1]")
    ):
        return False

    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        return False

    return True


ACTIVITY_PAGE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Gemini 本地改动实时监控</title>
  <style>
    :root {
      --bg: #0f1117;
      --card: #171a23;
      --border: #262b38;
      --text: #e6e9f2;
      --muted: #8b93a7;
      --green-bg: rgba(46, 160, 67, 0.16);
      --green: #56d364;
      --red-bg: rgba(248, 81, 73, 0.16);
      --red: #ff7b72;
      --blue: #58a6ff;
      --amber: #e3b341;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    header {
      position: sticky;
      top: 0;
      z-index: 10;
      background: rgba(15, 17, 23, 0.92);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      padding: 14px 20px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .title { font-size: 16px; font-weight: 600; display: flex; align-items: center; gap: 8px; }
    .dot {
      width: 9px; height: 9px; border-radius: 50%;
      background: var(--green); display: inline-block;
      box-shadow: 0 0 8px var(--green);
    }
    .dot.paused { background: var(--amber); box-shadow: none; }
    .controls { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    button {
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 13px;
      cursor: pointer;
    }
    button:hover { border-color: var(--blue); }
    button.active { background: rgba(88, 166, 255, 0.16); border-color: var(--blue); color: var(--blue); }
    main { max-width: 980px; margin: 18px auto 48px; padding: 0 16px; }
    .hint { color: var(--muted); font-size: 12px; margin-bottom: 14px; }
    .empty {
      text-align: center; color: var(--muted); padding: 48px 16px;
      background: var(--card); border: 1px dashed var(--border); border-radius: 12px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      margin-bottom: 12px;
      overflow: hidden;
    }
    .card-head {
      padding: 12px 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      cursor: pointer;
    }
    .card-left { display: flex; align-items: center; gap: 10px; min-width: 0; flex-wrap: wrap; }
    .time { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--muted); }
    .badge {
      font-size: 12px; font-weight: 600; padding: 2px 8px; border-radius: 999px;
      background: rgba(88, 166, 255, 0.14); color: var(--blue); white-space: nowrap;
    }
    .badge.edit { background: rgba(227, 179, 65, 0.16); color: var(--amber); }
    .badge.write { background: rgba(86, 211, 100, 0.16); color: var(--green); }
    .badge.cmd { background: rgba(188, 140, 255, 0.16); color: #d2a8ff; }
    .badge.err { background: var(--red-bg); color: var(--red); }
    .target {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 13px; color: var(--text); word-break: break-all;
    }
    .summary { font-size: 12px; color: var(--muted); white-space: nowrap; }
    .detail {
      border-top: 1px solid var(--border);
      background: #0b0d12;
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      overflow-x: auto;
      white-space: pre;
      max-height: 460px;
      overflow-y: auto;
    }
    .diff-add { background: var(--green-bg); color: var(--green); display: block; }
    .diff-del { background: var(--red-bg); color: var(--red); display: block; }
    .diff-hunk { color: var(--blue); display: block; }
    .diff-norm { color: #c9d1d9; display: block; }
  </style>
</head>
<body>
  <header>
    <div class="title">
      <span id="statusDot" class="dot"></span>
      <span>Gemini 本地改动实时监控</span>
    </div>
    <div class="controls">
      <button id="btnMutations" class="active" onclick="setMode(true)">只看文件改动 & 命令</button>
      <button id="btnAll" onclick="setMode(false)">全部操作（含读取）</button>
      <button id="btnPause" onclick="togglePause()">暂停刷新</button>
    </div>
  </header>
  <main>
    <div class="hint">仅限本机浏览器访问（127.0.0.1），每 2 秒自动刷新。点击任意一条记录可展开 / 收起红绿代码对比（Diff）或命令输出。</div>
    <div id="list"></div>
  </main>
  <script>
    let onlyMutations = true;
    let paused = false;
    const expandedIds = new Set();

    function setMode(mutOnly) {
      onlyMutations = mutOnly;
      document.getElementById('btnMutations').classList.toggle('active', mutOnly);
      document.getElementById('btnAll').classList.toggle('active', !mutOnly);
      fetchEvents();
    }

    function togglePause() {
      paused = !paused;
      document.getElementById('btnPause').textContent = paused ? '恢复刷新' : '暂停刷新';
      document.getElementById('statusDot').classList.toggle('paused', paused);
    }

    function escapeHtml(s) {
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }

    function renderDiff(text) {
      return text.split('\\n').map(line => {
        const safe = escapeHtml(line);
        if (line.startsWith('+') && !line.startsWith('+++')) return '<span class="diff-add">' + safe + '</span>';
        if (line.startsWith('-') && !line.startsWith('---')) return '<span class="diff-del">' + safe + '</span>';
        if (line.startsWith('@@') || line.startsWith('---') || line.startsWith('+++')) return '<span class="diff-hunk">' + safe + '</span>';
        return '<span class="diff-norm">' + safe + '</span>';
      }).join('');
    }

    function badgeClass(ev) {
      if (ev.status !== 'ok') return 'badge err';
      if (ev.action === 'edit_file') return 'badge edit';
      if (ev.action === 'write_file') return 'badge write';
      if (ev.action === 'run_command') return 'badge cmd';
      return 'badge';
    }

    function toggleExpand(id) {
      if (expandedIds.has(id)) expandedIds.delete(id);
      else expandedIds.add(id);
      fetchEvents();
    }

    async function fetchEvents() {
      try {
        const res = await fetch('/activity/events?only_mutations=' + (onlyMutations ? '1' : '0'));
        const data = await res.json();
        const list = document.getElementById('list');
        if (!data.events || data.events.length === 0) {
          list.innerHTML = '<div class="empty">还没有记录到操作。Gemini 在网页版修改文件或执行命令后，这里会立刻显示。</div>';
          return;
        }
        list.innerHTML = data.events.map(ev => {
          const isOpen = expandedIds.has(ev.id);
          const hasDetail = Boolean(ev.detail && ev.detail.trim());
          return `
            <div class="card">
              <div class="card-head" onclick="toggleExpand(${ev.id})">
                <div class="card-left">
                  <span class="time">${escapeHtml(ev.time)}</span>
                  <span class="${badgeClass(ev)}">${escapeHtml(ev.label)}</span>
                  <span class="target">${escapeHtml(ev.target)}</span>
                </div>
                <div class="summary">${escapeHtml(ev.summary)}${hasDetail ? (isOpen ? ' ▲' : ' ▼') : ''}</div>
              </div>
              ${isOpen && hasDetail ? `<div class="detail">${renderDiff(ev.detail)}</div>` : ''}
            </div>
          `;
        }).join('');
      } catch (e) {
        console.error(e);
      }
    }

    fetchEvents();
    setInterval(() => { if (!paused) fetchEvents(); }, 2000);
  </script>
</body>
</html>
"""


def render_activity_html() -> str:
    return ACTIVITY_PAGE_HTML
