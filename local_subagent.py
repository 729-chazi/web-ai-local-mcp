"""Local parallel subagent runner backed by Google AI Studio (`gemini-2.5-pro` HIGH thinking).

Dispatches up to 5 concurrent subagent prompts over HTTP directly to Google AI Studio's
`generateContent` endpoint using `gemini-2.5-pro` with `thinkingLevel="HIGH"`.
Strictly read-only with respect to local files (blocking secret files via `secrets_guard`)
and completely independent of `external-ai-cli` / Nano Banana 3 Pro / `external-cli`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from secrets_guard import is_protected_secret_file, redact_secrets

DEFAULT_ACCOUNT_ID = "aistudio"
DEFAULT_MODEL = "gemini-2.5-pro"
DEFAULT_THINKING_LEVEL = "HIGH"
DEFAULT_KEY_FILE = Path("/path/to/your/projects/其他文件/GoogleAIStudio-apikey.txt")
MAX_TASKS_PER_CALL = 5
MAX_CONCURRENCY = 5
DEFAULT_TIMEOUT_SECONDS = 180
MAX_INLINE_TEXT_BYTES = 256 * 1024
MAX_INLINE_BINARY_BYTES = 8 * 1024 * 1024
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,80}$")
_VALID_THINKING_LEVELS = {"LOW", "MEDIUM", "HIGH"}
_BINARY_MIME_PREFIXES = ("image/", "application/pdf", "audio/", "video/")

_MODEL_ALIASES = {
    "": DEFAULT_MODEL,
    "default": DEFAULT_MODEL,
    "pro": "gemini-2.5-pro",
    "pro-high": "gemini-2.5-pro",
    "gemini-2.5-pro": "gemini-2.5-pro",
    "pro": "gemini-3.1-pro-preview",
    "gemini-3.1-pro-preview": "gemini-3.1-pro-preview",
    "gemini-2.5-pro": "gemini-2.5-pro",
}


def _resolve_ai_studio_api_key() -> str:
    """Load Google AI Studio API key from env or local key file without exposing it."""
    for env_name in ("GOOGLE_AI_STUDIO_API_KEY", "GEMINI_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val

    custom_file = os.environ.get("LOCAL_MCP_AI_STUDIO_KEY_FILE", "").strip()
    key_path = Path(os.path.expanduser(custom_file)) if custom_file else DEFAULT_KEY_FILE
    try:
        if key_path.is_symlink():
            raise RuntimeError("安全拦截：拒绝从符号链接读取 Google AI Studio API Key。")
        if key_path.is_file():
            for line in key_path.read_text(encoding="utf-8").splitlines():
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    return cleaned
    except RuntimeError:
        raise
    except OSError as exc:
        raise RuntimeError(f"读取 Google AI Studio API Key 文件失败：{exc}") from exc

    raise RuntimeError(
        "未找到 Google AI Studio API Key，请设置环境变量 `GOOGLE_AI_STUDIO_API_KEY` "
        "或确认本机密钥文件存在。"
    )


def _resolve_model_and_thinking(model_name: str, thinking_level: str = DEFAULT_THINKING_LEVEL) -> tuple[str, str]:
    raw_model = str(model_name or DEFAULT_MODEL).strip()
    lower = raw_model.lower()
    if lower in _MODEL_ALIASES:
        resolved = _MODEL_ALIASES[lower]
    elif _MODEL_ID_RE.match(raw_model):
        resolved = raw_model
    else:
        raise ValueError(f"无效的模型名称：{raw_model!r}")

    level = str(thinking_level or DEFAULT_THINKING_LEVEL).strip().upper()
    if level not in _VALID_THINKING_LEVELS:
        level = DEFAULT_THINKING_LEVEL
    return resolved, level


def _build_task_parts(prompt: str, files: list[Path]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for fp in files:
        if is_protected_secret_file(fp):
            raise PermissionError(f"安全拦截：禁止将敏感文件发送给外部模型：{fp.name}")
        mime, _ = mimetypes.guess_type(str(fp))
        mime = mime or "text/plain"
        raw_bytes = fp.read_bytes()
        if any(mime.startswith(pfx) for pfx in _BINARY_MIME_PREFIXES):
            if len(raw_bytes) > MAX_INLINE_BINARY_BYTES:
                raise ValueError(f"附件过大（超过 8MB）：{fp.name}")
            parts.append(
                {
                    "inlineData": {
                        "mimeType": mime,
                        "data": base64.b64encode(raw_bytes).decode("ascii"),
                    }
                }
            )
        else:
            if len(raw_bytes) > MAX_INLINE_TEXT_BYTES:
                text_body = raw_bytes[:MAX_INLINE_TEXT_BYTES].decode("utf-8", errors="replace")
                text_body += f"\n\n[已截断：原文件共 {len(raw_bytes)} 字节，仅展示前 {MAX_INLINE_TEXT_BYTES} 字节]"
            else:
                text_body = raw_bytes.decode("utf-8", errors="replace")
            parts.append({"text": f"=== FILE: {fp} ===\n{text_body}\n=== END FILE ==="})

    parts.append({"text": prompt})
    return parts


async def run_parallel_web_subagents(
    tasks: list[dict[str, Any]],
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
    model: str = DEFAULT_MODEL,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
    max_concurrency: int = 3,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    force_refresh_cookies: bool = False,
    temporary: bool = True,
    on_task_update: Any = None,
) -> dict[str, Any]:
    """Dispatch up to 5 concurrent subagent prompts to Google AI Studio (`gemini-2.5-pro` HIGH)."""
    del force_refresh_cookies, temporary  # 兼容旧调用签名
    if not tasks or not isinstance(tasks, list):
        raise ValueError("tasks 不能为空，必须传入至少 1 条子代理任务。")
    if len(tasks) > MAX_TASKS_PER_CALL:
        raise ValueError(f"单次最多并行调度 {MAX_TASKS_PER_CALL} 个本地子代理（当前传入 {len(tasks)} 个）。")

    resolved_model, resolved_thinking = _resolve_model_and_thinking(model, thinking_level)
    api_key = _resolve_ai_studio_api_key()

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
                raw_p = Path(os.path.expanduser(str(fp)))
                if raw_p.is_symlink():
                    raise PermissionError(f"安全拦截：禁止通过符号链接附加文件：{fp}")
                p = raw_p.resolve()
                if not p.is_file():
                    raise FileNotFoundError(f"任务 {tid} 指定的附件不存在：{fp}")
                if is_protected_secret_file(p):
                    raise PermissionError(f"安全拦截：禁止将敏感文件发送给外部模型：{p.name}")
                files.append(p)
        norm_tasks.append({"id": tid, "role": role, "prompt": prompt, "files": files})

    conc = max(1, min(int(max_concurrency), MAX_CONCURRENCY, len(norm_tasks)))
    per_task_timeout = max(15, min(int(timeout_seconds), 450))
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{resolved_model}:generateContent"
    sem = asyncio.Semaphore(conc)
    started_all = time.monotonic()

    def _post_generate_sync(payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=per_task_timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body_preview = redact_secrets(exc.read().decode("utf-8", errors="replace")[:300])
            raise RuntimeError(f"AI Studio HTTP {exc.code}: {body_preview}") from exc

    async def _run_one(t: dict[str, Any]) -> dict[str, Any]:
        tid = t["id"]
        role = t["role"]
        t0 = time.monotonic()
        if callable(on_task_update):
            try:
                on_task_update(tid, role, "in_progress", f"正在通过 AI Studio {resolved_model} ({resolved_thinking}) 执行")
            except Exception:
                pass
        try:
            parts = await asyncio.to_thread(_build_task_parts, t["prompt"], t["files"])
            payload = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {
                    "thinkingConfig": {"thinkingLevel": resolved_thinking}
                },
            }
            async with sem:
                data = await asyncio.wait_for(
                    asyncio.to_thread(_post_generate_sync, payload),
                    timeout=per_task_timeout + 5,
                )
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"AI Studio 未返回候选结果：{redact_secrets(str(data)[:240])}")
            resp_parts = (candidates[0].get("content") or {}).get("parts") or []
            text = redact_secrets(
                "".join(str(p.get("text") or "") for p in resp_parts if not p.get("thought")).strip()
            )
            usage = data.get("usageMetadata") or {}
            thoughts_tokens = int(usage.get("thoughtsTokenCount") or 0)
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
                "thoughts_tokens": thoughts_tokens,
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

    results = await asyncio.gather(*(_run_one(t) for t in norm_tasks))

    ok_count = sum(1 for r in results if r["status"] == "ok")
    return {
        "account_id": account_id or DEFAULT_ACCOUNT_ID,
        "model": f"{resolved_model} ({resolved_thinking})",
        "cookies_refreshed": False,
        "total": len(results),
        "succeeded": ok_count,
        "failed": len(results) - ok_count,
        "elapsed_seconds": round(time.monotonic() - started_all, 2),
        "results": results,
    }
