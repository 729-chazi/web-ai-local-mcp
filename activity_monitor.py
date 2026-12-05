"""Activity logger and localhost-only multi-session live diff monitor for web-ai-local-mcp."""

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
SESSION_NAMES_FILE = BASE_DIR / "session_names.json"
MAX_MEMORY_EVENTS = 300

SESSION_COLORS = [
    "#58a6ff",  # blue
    "#d2a8ff",  # purple
    "#3fb950",  # green
    "#f0883e",  # orange
    "#ff7b72",  # red-pink
    "#39c5cf",  # cyan
    "#e3b341",  # amber
    "#f778ba",  # magenta
]

_LOCK = threading.Lock()
_EVENTS: deque[dict[str, Any]] = deque(maxlen=MAX_MEMORY_EVENTS)
_EVENT_SEQ = 0
_SESSION_REGISTRY: dict[str, dict[str, Any]] = {}
_SESSION_SEQ = 0
_CUSTOM_NAMES: dict[str, str] = {}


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


def _infer_project_name(*paths: str) -> str:
    """Infer the top-level project folder name under DEFAULT_WORKSPACE."""
    for raw in paths:
        if not raw:
            continue
        try:
            p = Path(raw)
            if p.is_relative_to(DEFAULT_WORKSPACE):
                rel = p.relative_to(DEFAULT_WORKSPACE)
                if rel.parts:
                    top = rel.parts[0]
                    if top and not top.startswith("."):
                        return top
        except Exception:
            continue
    return ""


def _format_session_label(info: dict[str, Any]) -> str:
    """Compute display label: custom name > inferred project name > generic session number."""
    num = info.get("session_num", 0)
    custom = (info.get("custom_name") or "").strip()
    if custom:
        return f"{custom} (#{num})" if num else custom
    proj = (info.get("project_name") or "").strip()
    if proj:
        return f"{proj} · #{num}" if num else proj
    short_hash = info.get("short_hash") or ""
    base = f"会话 #{num}" if num else "会话"
    return f"{base} ({short_hash})" if short_hash else base


def _load_custom_names() -> None:
    if not SESSION_NAMES_FILE.is_file():
        return
    try:
        data = json.loads(SESSION_NAMES_FILE.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    _CUSTOM_NAMES[k] = v.strip()[:40]
    except Exception:
        pass


def _save_custom_names_locked() -> None:
    try:
        SESSION_NAMES_FILE.write_text(
            json.dumps(_CUSTOM_NAMES, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def _register_session_locked(
    session_id: str,
    client_name: str = "",
    project_name: str = "",
) -> dict[str, Any]:
    """Assign a stable human-friendly label and color to a session ID."""
    global _SESSION_SEQ
    key = (session_id or "default").strip() or "default"
    existing = _SESSION_REGISTRY.get(key)
    if existing is not None:
        if client_name and not existing.get("client_name"):
            existing["client_name"] = client_name
        if project_name:
            existing["project_name"] = project_name
        if key in _CUSTOM_NAMES:
            existing["custom_name"] = _CUSTOM_NAMES[key]
        existing["session_label"] = _format_session_label(existing)
        return existing

    _SESSION_SEQ += 1
    color = SESSION_COLORS[(_SESSION_SEQ - 1) % len(SESSION_COLORS)]
    short_hash = key[-4:] if len(key) >= 4 and key != "default" else ""

    info = {
        "session_id": key,
        "session_num": _SESSION_SEQ,
        "short_hash": short_hash,
        "project_name": project_name,
        "custom_name": _CUSTOM_NAMES.get(key, ""),
        "session_color": color,
        "client_name": client_name,
    }
    info["session_label"] = _format_session_label(info)
    _SESSION_REGISTRY[key] = info
    return info


def _load_recent_from_disk() -> None:
    """Preload custom names and recent events from disk on server startup."""
    global _EVENT_SEQ
    _load_custom_names()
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
                    sid = str(item.get("session_id") or "default")
                    proj = _infer_project_name(str(item.get("full_target") or ""))
                    sinfo = _register_session_locked(
                        sid,
                        str(item.get("client_name") or ""),
                        project_name=proj,
                    )
                    item["session_id"] = sinfo["session_id"]
                    item["session_label"] = sinfo["session_label"]
                    item["session_color"] = sinfo["session_color"]
                    _EVENTS.append(item)
                    _EVENT_SEQ = max(_EVENT_SEQ, int(item.get("id", 0)))
            except Exception:
                continue
    except OSError:
        pass


_load_recent_from_disk()


def rename_session(session_id: str, new_name: str) -> dict[str, Any]:
    """Set or clear a custom display name for a session."""
    key = (session_id or "default").strip() or "default"
    cleaned = (new_name or "").strip()[:40]
    with _LOCK:
        if cleaned:
            _CUSTOM_NAMES[key] = cleaned
        else:
            _CUSTOM_NAMES.pop(key, None)
        _save_custom_names_locked()

        info = _register_session_locked(key)
        info["custom_name"] = cleaned
        info["session_label"] = _format_session_label(info)
        return dict(info)


def record_activity(
    action: str,
    target: str,
    summary: str,
    *,
    category: str = "mutation",
    detail: str = "",
    status: str = "ok",
    print_to_terminal: bool = True,
    session_id: str = "",
    client_name: str = "",
    project_hint: str = "",
) -> dict[str, Any]:
    """Record a tool event to memory, activity.jsonl, and activity.log."""
    global _EVENT_SEQ
    now = datetime.now()
    ts_display = now.strftime("%H:%M:%S")
    ts_iso = now.isoformat(timespec="seconds")
    short_target = _shorten_path(target)
    inferred_proj = _infer_project_name(target, project_hint)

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
        sinfo = _register_session_locked(session_id, client_name, project_name=inferred_proj)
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
            "session_id": sinfo["session_id"],
            "session_label": sinfo["session_label"],
            "session_color": sinfo["session_color"],
            "client_name": sinfo["client_name"],
        }
        _EVENTS.append(event)

        try:
            with ACTIVITY_JSONL_FILE.open("a", encoding="utf-8") as jf:
                jf.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass

        if print_to_terminal:
            log_line = f"[{ts_display}] [{sinfo['session_label']}] {label}：{short_target}"
            if summary:
                log_line += f"（{summary}）"
            try:
                with ACTIVITY_LOG_FILE.open("a", encoding="utf-8") as lf:
                    lf.write(log_line + "\n")
            except OSError:
                pass

    return event


def get_recent_events(
    only_mutations: bool = False,
    session_id: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (events newest-first with live session labels, active sessions summary)."""
    with _LOCK:
        all_items = [dict(e) for e in _EVENTS]
        registry_copy = {k: dict(v) for k, v in _SESSION_REGISTRY.items()}

    for ev in all_items:
        sid = str(ev.get("session_id") or "default")
        info = registry_copy.get(sid)
        if info:
            ev["session_label"] = info["session_label"]
            ev["session_color"] = info["session_color"]

    if only_mutations:
        base_items = [e for e in all_items if e.get("category") == "mutation"]
    else:
        base_items = all_items

    counts: dict[str, int] = {}
    last_seen: dict[str, int] = {}
    for ev in base_items:
        sid = str(ev.get("session_id") or "default")
        counts[sid] = counts.get(sid, 0) + 1
        last_seen[sid] = max(last_seen.get(sid, 0), int(ev.get("id", 0)))

    sessions: list[dict[str, Any]] = []
    for sid, cnt in counts.items():
        info = registry_copy.get(sid) or {
            "session_id": sid,
            "session_num": 0,
            "session_label": sid,
            "custom_name": "",
            "project_name": "",
            "session_color": SESSION_COLORS[0],
            "client_name": "",
        }
        sessions.append({**info, "count": cnt, "last_id": last_seen.get(sid, 0)})
    sessions.sort(key=lambda s: s["last_id"], reverse=True)

    filtered = base_items
    if session_id and session_id != "all":
        filtered = [e for e in base_items if str(e.get("session_id") or "default") == session_id]
    filtered = list(reversed(filtered))
    return filtered, sessions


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
  <title>Web AI 本地改动实时监控</title>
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
      background: rgba(15, 17, 23, 0.94);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      padding: 14px 20px 10px;
    }
    .header-top {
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
    .session-bar {
      margin-top: 10px;
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
    }
    .session-bar-label { font-size: 12px; color: var(--muted); }
    button {
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 5px 11px;
      font-size: 12.5px;
      cursor: pointer;
    }
    button:hover { border-color: var(--blue); }
    button.active { background: rgba(88, 166, 255, 0.16); border-color: var(--blue); color: var(--blue); }
    .session-group {
      display: inline-flex;
      align-items: center;
      border-radius: 999px;
      overflow: hidden;
      border: 1px solid var(--border);
      background: var(--card);
    }
    .session-group.active {
      border-color: var(--blue);
      background: rgba(88, 166, 255, 0.14);
    }
    .session-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      border: none;
      border-radius: 0;
      background: transparent;
      padding: 4px 8px 4px 10px;
      font-size: 12px;
      color: var(--text);
    }
    .session-group.active .session-pill { color: var(--blue); }
    .rename-btn {
      border: none;
      border-left: 1px solid var(--border);
      border-radius: 0;
      background: transparent;
      padding: 4px 8px;
      font-size: 11px;
      color: var(--muted);
    }
    .rename-btn:hover { color: var(--text); background: rgba(255,255,255,0.06); }
    .session-dot {
      width: 8px; height: 8px; border-radius: 50%; display: inline-block;
    }
    main { max-width: 1020px; margin: 18px auto 48px; padding: 0 16px; }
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
    .card-left { display: flex; align-items: center; gap: 8px; min-width: 0; flex-wrap: wrap; }
    .time { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--muted); }
    .session-tag {
      font-size: 11.5px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid currentColor;
      white-space: nowrap;
    }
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
    <div class="header-top">
      <div class="title">
        <span id="statusDot" class="dot"></span>
        <span>Web AI 本地改动实时监控</span>
      </div>
      <div class="controls">
        <button id="btnMutations" class="active" onclick="setMode(true)">只看文件改动 & 命令</button>
        <button id="btnAll" onclick="setMode(false)">全部操作（含读取）</button>
        <button id="btnPause" onclick="togglePause()">暂停刷新</button>
      </div>
    </div>
    <div id="sessionBar" class="session-bar"></div>
  </header>
  <main>
    <div class="hint">仅限本机访问（127.0.0.1），每 2 秒自动刷新。会话会自动按正在操作的项目名命名，也可点击顶部标签旁的 ✎ 随时自定义名字。</div>
    <div id="list"></div>
  </main>
  <script>
    let onlyMutations = true;
    let selectedSession = 'all';
    let paused = false;
    const expandedIds = new Set();

    function setMode(mutOnly) {
      onlyMutations = mutOnly;
      document.getElementById('btnMutations').classList.toggle('active', mutOnly);
      document.getElementById('btnAll').classList.toggle('active', !mutOnly);
      fetchEvents();
    }

    function setSession(sid) {
      selectedSession = sid;
      fetchEvents();
    }

    async function renameSessionPrompt(sid, currentCustom) {
      const next = window.prompt('给这个会话起个好记的名字（留空则恢复自动按项目命名）：', currentCustom || '');
      if (next === null) return;
      try {
        await fetch('/activity/rename', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: sid, name: next })
        });
        fetchEvents();
      } catch (e) {
        console.error(e);
      }
    }

    function togglePause() {
      paused = !paused;
      document.getElementById('btnPause').textContent = paused ? '恢复刷新' : '暂停刷新';
      document.getElementById('statusDot').classList.toggle('paused', paused);
    }

    function escapeHtml(s) {
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }

    function jsArg(s) {
      return JSON.stringify(String(s || '')).replace(/</g, '\\u003c');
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

    function renderSessions(sessions) {
      const bar = document.getElementById('sessionBar');
      if (!sessions || sessions.length === 0) {
        bar.innerHTML = '';
        return;
      }
      const total = sessions.reduce((acc, s) => acc + s.count, 0);
      let html = '<span class="session-bar-label">按会话筛选：</span>';
      html += `<button style="border-radius:999px" class="${selectedSession === 'all' ? 'active' : ''}" onclick="setSession('all')">全部会话 (${total})</button>`;
      for (const s of sessions) {
        const active = selectedSession === s.session_id ? 'active' : '';
        html += `<span class="session-group ${active}">`
          + `<button class="session-pill" onclick='setSession(${jsArg(s.session_id)})'>`
          + `<span class="session-dot" style="background:${escapeHtml(s.session_color)}"></span>`
          + `${escapeHtml(s.session_label)} (${s.count})</button>`
          + `<button class="rename-btn" title="重命名此会话" onclick='renameSessionPrompt(${jsArg(s.session_id)}, ${jsArg(s.custom_name || "")})'>✎</button>`
          + `</span>`;
      }
      bar.innerHTML = html;
    }

    async function fetchEvents() {
      try {
        const qs = new URLSearchParams({
          only_mutations: onlyMutations ? '1' : '0',
          session_id: selectedSession
        });
        const res = await fetch('/activity/events?' + qs.toString());
        const data = await res.json();
        renderSessions(data.sessions || []);
        const list = document.getElementById('list');
        if (!data.events || data.events.length === 0) {
          list.innerHTML = '<div class="empty">还没有记录到操作。网页 AI 修改文件或执行命令后，这里会立刻显示。</div>';
          return;
        }
        list.innerHTML = data.events.map(ev => {
          const isOpen = expandedIds.has(ev.id);
          const hasDetail = Boolean(ev.detail && ev.detail.trim());
          const sColor = escapeHtml(ev.session_color || '#58a6ff');
          const sLabel = escapeHtml(ev.session_label || '会话');
          return `
            <div class="card">
              <div class="card-head" onclick="toggleExpand(${ev.id})">
                <div class="card-left">
                  <span class="time">${escapeHtml(ev.time)}</span>
                  <span class="session-tag" style="color:${sColor}">${sLabel}</span>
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
