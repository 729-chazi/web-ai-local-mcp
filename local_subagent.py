"""Local parallel subagent runner backed by gemini-webapi (HanaokaYuzu/Gemini-API).

Extracts and auto-refreshes secondary-account cookies from external-ai-cli's headless
Chrome profile (default: acct-2) via Chrome DevTools Protocol (CDP), then dispatches
concurrent temporary chats over HTTP without leaving the active @Web AI Local MCP turn.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from secrets_guard import redact_secrets

DEFAULT_ACCOUNT_ID = "acct-2"
IMG_GEN_ACCOUNTS_FILE = Path.home() / ".external-ai-cli" / "accounts.json"
COOKIE_CACHE_DIR = Path.home() / ".gemini-local-mcp"
COOKIE_CACHE_FILE = COOKIE_CACHE_DIR / "web_fallback_cookies.json"
MAX_TASKS_PER_CALL = 5
MAX_CONCURRENCY = 5
DEFAULT_TIMEOUT_SECONDS = 180

_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)

_COOKIE_LOCK = asyncio.Lock()


def resolve_chrome_profile_dir(account_id: str = DEFAULT_ACCOUNT_ID) -> tuple[Path, int]:
    """Resolve Chrome profileDir and external-ai-cli debugPort for the configured fallback account."""
    env_dir = os.environ.get("LOCAL_MCP_WEB_FALLBACK_PROFILE_DIR", "").strip()
    if env_dir:
        return Path(os.path.expanduser(env_dir)).resolve(), 9223

    target_id = os.environ.get("LOCAL_MCP_WEB_FALLBACK_ACCOUNT", "").strip() or account_id or DEFAULT_ACCOUNT_ID
    debug_port = 9223
    if IMG_GEN_ACCOUNTS_FILE.is_file():
        try:
            data = json.loads(IMG_GEN_ACCOUNTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data.get("debugPort"), int) and data["debugPort"] > 0:
                debug_port = int(data["debugPort"])
            for acct in data.get("accounts", []):
                if isinstance(acct, dict) and acct.get("id") == target_id and acct.get("profileDir"):
                    return Path(os.path.expanduser(str(acct["profileDir"]))).resolve(), debug_port
        except Exception:
            pass
    return (Path.home() / ".external-ai-cli" / "profiles" / target_id).resolve(), debug_port


def _find_chrome_binary() -> str:
    env_bin = os.environ.get("IMG_GEN_CHROME_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for cand in _CHROME_CANDIDATES:
        if Path(cand).is_file():
            return cand
    raise RuntimeError("未找到本机 Chrome 浏览器可执行文件，请设置 IMG_GEN_CHROME_BIN。")


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_cookie_cache(account_id: str, cookies: list[dict[str, Any]]) -> None:
    COOKIE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(COOKIE_CACHE_DIR, 0o700)
    payload = {
        "account_id": account_id,
        "cookies": cookies,
        "updated_at": int(time.time()),
    }
    tmp_path = COOKIE_CACHE_FILE.with_name(
        f".web_fallback_cookies.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, COOKIE_CACHE_FILE)
        os.chmod(COOKIE_CACHE_FILE, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _read_cookie_cache(account_id: str) -> list[dict[str, Any]] | None:
    if not COOKIE_CACHE_FILE.is_file():
        return None
    try:
        data = json.loads(COOKIE_CACHE_FILE.read_text(encoding="utf-8"))
        if data.get("account_id") != account_id:
            return None
        cookies = data.get("cookies")
        if isinstance(cookies, list) and any(
            isinstance(c, dict) and c.get("name") == "__Secure-1PSID" and c.get("value")
            for c in cookies
        ):
            return cookies
    except Exception:
        return None
    return None


def _clear_upstream_cookie_cache(cookies: list[dict[str, Any]]) -> None:
    """Clear gemini_webapi's internal temp cookie cache so stale jars never override fresh CDP cookies."""
    psid = ""
    for c in cookies:
        if isinstance(c, dict) and c.get("name") == "__Secure-1PSID" and c.get("value"):
            psid = str(c["value"])
            break
    if not psid:
        return
    try:
        from gemini_webapi.utils.rotate_1psidts import _get_cookies_cache_path

        cache_path = Path(_get_cookies_cache_path(psid))
        if cache_path.is_file():
            cache_path.unlink(missing_ok=True)
    except Exception:
        pass


_CDP_EXTRACT_NODE_SCRIPT = r"""
const port = Number(process.argv[1]);
const waitMs = Number(process.argv[2] || 3500);
const targetTimeoutMs = Number(process.argv[3] || 15000);

async function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function waitForTargets(port, timeoutMs = targetTimeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (res.ok) {
        const list = await res.json();
        const page = list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
        if (page) return page;
      }
    } catch {}
    await sleep(250);
  }
  throw new Error('cdp_target_timeout');
}

async function getCookiesViaCdp(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => {
      try { ws.close(); } catch {}
      reject(new Error('cdp_ws_timeout'));
    }, 15000);

    ws.onopen = () => {
      ws.send(JSON.stringify({ id: 1, method: 'Network.getAllCookies' }));
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(String(ev.data));
        if (msg.id === 1) {
          clearTimeout(timer);
          ws.close();
          if (msg.error) reject(new Error(msg.error.message || 'cdp_error'));
          else resolve(msg.result?.cookies || []);
        }
      } catch (e) {
        clearTimeout(timer);
        ws.close();
        reject(e);
      }
    };
    ws.onerror = (err) => {
      clearTimeout(timer);
      reject(new Error(err?.message || 'cdp_ws_error'));
    };
  });
}

(async () => {
  const target = await waitForTargets(port);
  if (waitMs > 0) await sleep(waitMs);
  const cookies = await getCookiesViaCdp(target.webSocketDebuggerUrl);
  const picked = [];
  for (const c of cookies) {
    const dom = String(c.domain || '');
    if (dom !== '.google.com' && dom !== 'gemini.google.com') continue;
    if (!c.name || !c.value) continue;
    picked.push({
      name: String(c.name),
      value: String(c.value),
      domain: dom,
      secure: Boolean(c.secure),
    });
  }
  process.stdout.write(JSON.stringify({ cookies: picked, url: target.url || '' }));
})().catch((err) => {
  process.stderr.write(String(err?.message || err));
  process.exit(1);
});
"""


def _extract_cookies_via_cdp_sync(account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict[str, Any]]:
    """Extract live Google/Gemini cookies from external-ai-cli's Chrome profile via CDP."""
    profile_dir, existing_port = resolve_chrome_profile_dir(account_id)
    if not profile_dir.is_dir():
        raise RuntimeError(
            f"未找到账号 {account_id} 的 Chrome 配置目录 ({profile_dir})，请先执行 `external-ai login --account {account_id}`。"
        )

    chrome_bin = _find_chrome_binary()
    free_port = _pick_free_port()
    proc: subprocess.Popen[str] | None = None
    try:
        args = [
            chrome_bin,
            "--headless=new",
            f"--remote-debugging-port={free_port}",
            f"--user-data-dir={profile_dir}",
            "--profile-directory=Default",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-blink-features=AutomationControlled",
            "--window-size=1280,800",
            "https://gemini.google.com/app",
        ]
        proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        res = subprocess.run(
            ["node", "-e", _CDP_EXTRACT_NODE_SCRIPT, str(free_port), "4000", "15000"],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if res.returncode != 0:
            # 若目标 profile 正被 external-ai-cli 的常驻 Chrome 占用，尝试直接从 existing_port 读取
            res2 = subprocess.run(
                ["node", "-e", _CDP_EXTRACT_NODE_SCRIPT, str(existing_port), "200", "2500"],
                capture_output=True,
                text=True,
                timeout=6,
            )
            if res2.returncode != 0:
                raise RuntimeError(
                    f"从 {account_id} 的无头 Chrome 提取 Cookie 失败：{res.stderr.strip() or res2.stderr.strip()}"
                )
            res = res2

        parsed = json.loads(res.stdout.strip() or "{}")
        cookies = parsed.get("cookies") if isinstance(parsed.get("cookies"), list) else []
        has_psid = any(
            isinstance(c, dict) and c.get("name") == "__Secure-1PSID" and c.get("value")
            for c in cookies
        )
        if not has_psid:
            raise RuntimeError(
                f"账号 {account_id} 尚未登录 Gemini 或登录已过期，请先运行 `external-ai login --account {account_id}`。"
            )
        _write_cookie_cache(account_id, cookies)
        _clear_upstream_cookie_cache(cookies)
        return cookies
    finally:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=4)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass


def _resolve_model_and_thinking(model_name: str) -> tuple[Any, bool]:
    from gemini_webapi.constants import Model

    key = (model_name or "unspecified").strip().lower()
    if key in {"thinking", "pro-thinking", "high"}:
        return Model.UNSPECIFIED, True
    mapping = {
        "unspecified": Model.UNSPECIFIED,
        "auto": Model.UNSPECIFIED,
        "pro": Model.ADVANCED_PRO,
        "advanced_pro": Model.ADVANCED_PRO,
        "basic_pro": Model.BASIC_PRO,
        "flash": Model.ADVANCED_FLASH,
        "advanced_flash": Model.ADVANCED_FLASH,
        "basic_flash": Model.BASIC_FLASH,
        "lite": Model.BASIC_LITE,
    }
    return mapping.get(key, Model.UNSPECIFIED), False


async def _init_gemini_client(account_id: str, force_refresh: bool = False) -> tuple[Any, bool]:
    """Initialize GeminiClient with cached cookies, auto-refreshing from Chrome profile once on failure."""
    try:
        from gemini_webapi import GeminiClient
    except ImportError as exc:
        raise RuntimeError(
            "未安装 `gemini-webapi`，请在本地虚拟环境执行 `uv pip install gemini-webapi`。"
        ) from exc

    async with _COOKIE_LOCK:
        cached = None if force_refresh else _read_cookie_cache(account_id)
        refreshed = False
        if cached is None:
            cookies = await asyncio.to_thread(_extract_cookies_via_cdp_sync, account_id)
            refreshed = True
        else:
            cookies = cached

    async def _try_init(cookie_list: list[dict[str, Any]]) -> Any:
        _clear_upstream_cookie_cache(cookie_list)
        client = GeminiClient()
        try:
            for c in cookie_list:
                name = str(c.get("name") or "").strip()
                value = str(c.get("value") or "")
                domain = str(c.get("domain") or ".google.com")
                secure = bool(c.get("secure", True))
                if name and value:
                    client._cookies.set(name, value, domain=domain, secure=secure)
            await asyncio.wait_for(
                client.init(
                    timeout=120,
                    auto_close=False,
                    auto_refresh=False,
                    verbose=False,
                ),
                timeout=35,
            )
            acct_status = getattr(client, "account_status", None)
            status_name = getattr(acct_status, "name", "")
            if status_name and status_name != "AVAILABLE":
                raise RuntimeError(f"Gemini Web 账号状态不可用：{status_name}")
        except BaseException:
            try:
                await client.close()
            except Exception:
                pass
            raise
        # 持久化初始化时可能刷新的 Cookie
        merged = {
            (str(c.get("domain") or ".google.com"), str(c.get("name") or "")): dict(c)
            for c in cookie_list
            if isinstance(c, dict) and c.get("name")
        }
        try:
            for k, v in client.cookies.items():
                if v:
                    key = (".google.com", str(k))
                    merged[key] = {
                        "name": str(k),
                        "value": str(v),
                        "domain": ".google.com",
                        "secure": True,
                    }
        except Exception:
            pass
        updated_list = list(merged.values())
        if updated_list:
            async with _COOKIE_LOCK:
                _write_cookie_cache(account_id, updated_list)
        return client

    try:
        return await _try_init(cookies), refreshed
    except Exception as first_err:
        if refreshed:
            raise RuntimeError(
                f"账号 {account_id} 初始化 Gemini Web 客户端失败（已尝试重新提取 Cookie）：{first_err}。"
                f"请执行 `external-ai login --account {account_id}` 检查登录状态。"
            ) from first_err
        async with _COOKIE_LOCK:
            cookies2 = await asyncio.to_thread(_extract_cookies_via_cdp_sync, account_id)
        try:
            return await _try_init(cookies2), True
        except Exception as second_err:
            raise RuntimeError(
                f"账号 {account_id} 刷新 Cookie 后仍无法初始化 Gemini Web 客户端：{second_err}。"
                f"请执行 `external-ai login --account {account_id}` 重新登录。"
            ) from second_err


async def run_parallel_web_subagents(
    tasks: list[dict[str, Any]],
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
    model: str = "unspecified",
    max_concurrency: int = 3,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    force_refresh_cookies: bool = False,
    temporary: bool = True,
    on_task_update: Any = None,
) -> dict[str, Any]:
    """Dispatch up to 5 concurrent subagent prompts against Gemini Web via gemini-webapi."""
    if not tasks or not isinstance(tasks, list):
        raise ValueError("tasks 不能为空，必须传入至少 1 条子代理任务。")
    if len(tasks) > MAX_TASKS_PER_CALL:
        raise ValueError(f"单次最多并行调度 {MAX_TASKS_PER_CALL} 个本地子代理（当前传入 {len(tasks)} 个）。")

    norm_tasks: list[dict[str, Any]] = []
    for idx, item in enumerate(tasks, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 条任务格式无效，必须为对象。")
        prompt = str(item.get("prompt") or "").strip()
        if not prompt:
            raise ValueError(f"第 {idx} 条任务缺少 prompt。")
        tid = str(item.get("id") or f"sub-{idx}").strip()
        role = str(item.get("role") or f"本地子代理 {idx}").strip()
        raw_files = item.get("files") or []
        files: list[Path] = []
        if isinstance(raw_files, list):
            for fp in raw_files:
                p = Path(os.path.expanduser(str(fp))).resolve()
                if not p.is_file():
                    raise FileNotFoundError(f"任务 {tid} 指定的附件不存在：{fp}")
                files.append(p)
        norm_tasks.append({"id": tid, "role": role, "prompt": prompt, "files": files})

    conc = max(1, min(int(max_concurrency), MAX_CONCURRENCY, len(norm_tasks)))
    per_task_timeout = max(15, min(int(timeout_seconds), 450))
    resolved_model, extended_thinking = _resolve_model_and_thinking(model)

    client, refreshed = await _init_gemini_client(account_id, force_refresh=force_refresh_cookies)
    sem = asyncio.Semaphore(conc)
    started_all = time.monotonic()

    async def _run_one(t: dict[str, Any]) -> dict[str, Any]:
        tid = t["id"]
        role = t["role"]
        t0 = time.monotonic()
        if callable(on_task_update):
            try:
                on_task_update(tid, role, "in_progress", "正在通过本地 Gemini Web 通道执行")
            except Exception:
                pass
        try:
            async with sem:
                resp = await asyncio.wait_for(
                    client.generate_content(
                        t["prompt"],
                        files=t["files"] or None,
                        model=resolved_model,
                        temporary=temporary,
                        extended_thinking=extended_thinking,
                    ),
                    timeout=per_task_timeout,
                )
            text = redact_secrets(str(getattr(resp, "text", "") or "").strip())
            thoughts = redact_secrets(str(getattr(resp, "thoughts", "") or "").strip())
            elapsed = round(time.monotonic() - t0, 2)
            if callable(on_task_update):
                try:
                    on_task_update(tid, role, "done", f"完成（{elapsed}s，{len(text)} 字符）")
                except Exception:
                    pass
            return {
                "id": tid,
                "role": role,
                "status": "ok",
                "elapsed_seconds": elapsed,
                "text": text,
                "thoughts_chars": len(thoughts),
            }
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 2)
            raw_err = str(exc).strip() or type(exc).__name__
            err_msg = redact_secrets(raw_err)
            if callable(on_task_update):
                try:
                    on_task_update(tid, role, "blocked", f"失败：{err_msg[:120]}")
                except Exception:
                    pass
            return {
                "id": tid,
                "role": role,
                "status": "error",
                "elapsed_seconds": elapsed,
                "error": err_msg,
            }

    try:
        results = await asyncio.gather(*(_run_one(t) for t in norm_tasks))
    finally:
        try:
            await client.close()
        except Exception:
            pass

    ok_count = sum(1 for r in results if r["status"] == "ok")
    return {
        "account_id": account_id,
        "model": model,
        "cookies_refreshed": refreshed,
        "total": len(results),
        "succeeded": ok_count,
        "failed": len(results) - ok_count,
        "elapsed_seconds": round(time.monotonic() - started_all, 2),
        "results": results,
    }
