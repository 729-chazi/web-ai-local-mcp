"""Local multimodal AI runner with pluggable external CLI (`LOCAL_MCP_EXTERNAL_AI_CMD`) and REST API backend.

Default backend (`aistudio_web`) invokes the user-configured external multimodal CLI via
`LOCAL_MCP_EXTERNAL_AI_CMD` (parsed safely via `shlex.split`, `shell=False`), supporting local
images, screenshots, PDFs, and text files with `secrets_guard` protection.

An optional `backend="api"` mode retains the direct `generateContent` REST API runner (`gemini-2.5-pro`
with `thinkingLevel="HIGH"`) for explicit parallel HTTP calls when an API key is configured.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import json
import mimetypes
import os
import re
import shlex
import shutil
import signal
import stat
import time
import urllib.error
import urllib.request
import weakref
from pathlib import Path
from typing import Any

from secrets_guard import is_protected_secret_file, redact_secrets

DEFAULT_ACCOUNT_ID = "auto"
DEFAULT_BACKEND = "aistudio_web"
DEFAULT_MODEL = "gemini-2.5-pro"
DEFAULT_THINKING_LEVEL = "HIGH"
DEFAULT_KEY_FILE = Path.home() / ".gemini-local-mcp" / "aistudio_api_key.txt"
MAX_TASKS_PER_CALL = 5
MAX_CONCURRENCY = 5
DEFAULT_TIMEOUT_SECONDS = 180
MAX_INLINE_TEXT_BYTES = 256 * 1024
MAX_WEB_INLINE_TEXT_BYTES = 96 * 1024
MAX_WEB_PROMPT_UTF8_BYTES = 100 * 1024
MAX_INLINE_BINARY_BYTES = 8 * 1024 * 1024
MAX_WEB_BINARY_BYTES = 20 * 1024 * 1024
_MODEL_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{1,80}\Z")
_WEB_MODEL_NAME_RE = re.compile(r"\A[^\x00-\x1f\x7f]{1,80}\Z")
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_STRIPPED_SUBPROC_ENV_KEYS = ("GOOGLE_AI_STUDIO_API_KEY", "GEMINI_API_KEY", "MCP_SECRET")
_VALID_THINKING_LEVELS = {"LOW", "MEDIUM", "HIGH"}
_BINARY_MIME_PREFIXES = ("image/", "application/pdf", "audio/", "video/")
_BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".heic",
    ".heif",
    ".avif",
    ".bmp",
    ".tif",
    ".tiff",
    ".pdf",
    ".mp3",
    ".wav",
    ".m4a",
    ".ogg",
    ".mp4",
    ".mov",
    ".webm",
}
_BACKEND_ALIASES = {
    "": "aistudio_web",
    "default": "aistudio_web",
    "auto": "aistudio_web",
    "web": "aistudio_web",
    "free": "aistudio_web",
    "aistudio_web": "aistudio_web",
    "aistudio-web": "aistudio_web",
    "aistudio": "aistudio_only",
    "aistudio_only": "aistudio_only",
    "aistudio-only": "aistudio_only",
    "api": "api",
    "rest": "api",
}

_MODEL_ALIASES = {
    "pro": "gemini-pro",
    "pro-high": "gemini-pro",
    "gemini-pro": "gemini-pro",
    "pro": "gemini-3.1-pro-preview",
    "gemini-3.1-pro-preview": "gemini-3.1-pro-preview",
    "gemini-2.5-pro": "gemini-2.5-pro",
}


def _is_valid_rest_model(candidate: str) -> bool:
    return candidate.lower() in _MODEL_ALIASES or bool(_MODEL_ID_RE.fullmatch(candidate))


def _default_model_from_env(*, allow_web_display_name: bool = False) -> str:
    """Resolve default model from AI_STUDIO_MODEL / GEMINI_MODEL before falling back to DEFAULT_MODEL."""
    for env_key in ("AI_STUDIO_MODEL", "GEMINI_MODEL"):
        val = os.environ.get(env_key, "").strip()
        if not val or val.lower() == "default":
            continue
        if allow_web_display_name:
            if _WEB_MODEL_NAME_RE.fullmatch(val):
                return val
        elif _is_valid_rest_model(val):
            return val
    return DEFAULT_MODEL


def resolve_default_model(model_name: str = "", *, allow_web_display_name: bool = False) -> str:
    """Resolve explicit or env-derived default model name for display/logging without raising."""
    raw_model = str(model_name or "").strip()
    if not raw_model or raw_model.lower() == "default":
        raw_model = _default_model_from_env(allow_web_display_name=allow_web_display_name)
    if not allow_web_display_name:
        lower = raw_model.lower()
        if lower in _MODEL_ALIASES:
            return _MODEL_ALIASES[lower]
    return raw_model

_WEB_CLI_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _get_web_cli_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _WEB_CLI_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _WEB_CLI_LOCKS[loop] = lock
    return lock


def _resolve_backend(backend: str) -> str:
    key = str(backend or DEFAULT_BACKEND).strip().lower()
    if key in _BACKEND_ALIASES:
        return _BACKEND_ALIASES[key]
    raise ValueError(f"无效的 backend：{backend!r}（支持 aistudio_web / aistudio_only / api）")


def _build_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    for secret_key in _STRIPPED_SUBPROC_ENV_KEYS:
        env.pop(secret_key, None)
    extra_paths = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    current_path = env.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    for p in extra_paths:
        if p not in parts and Path(p).is_dir():
            parts.insert(0, p)
    env["PATH"] = os.pathsep.join(parts)
    return env


def _resolve_external_ai_command(search_path: str | None = None) -> list[str]:
    """Resolve user-configured external multimodal AI CLI from LOCAL_MCP_EXTERNAL_AI_CMD."""
    path_env = search_path if search_path is not None else _build_subprocess_env().get("PATH", "")

    def _wrap_executable(cand: Path) -> list[str]:
        if cand.suffix.lower() == ".mjs" or not os.access(cand, os.X_OK):
            node_bin = (
                shutil.which("node", path=path_env)
                or next((p for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node") if Path(p).is_file()), None)
                or "node"
            )
            return [node_bin, str(cand)]
        return [str(cand)]

    raw_cmd = os.environ.get("LOCAL_MCP_EXTERNAL_AI_CMD", "").strip()
    if not raw_cmd:
        raise RuntimeError(
            "未配置外部多模态 AI CLI（请在 .env 中设置 `LOCAL_MCP_EXTERNAL_AI_CMD=/path/to/your-ai-cli`），"
            "或改用 `backend=\"api\"` 并配置 `GOOGLE_AI_STUDIO_API_KEY`。"
        )
    if "\x00" in raw_cmd or "\n" in raw_cmd or "\r" in raw_cmd:
        raise ValueError("LOCAL_MCP_EXTERNAL_AI_CMD 包含非法控制字符。")
    try:
        tokens = shlex.split(raw_cmd)
    except ValueError as exc:
        raise ValueError(f"LOCAL_MCP_EXTERNAL_AI_CMD 语法无效：{exc}") from exc
    if not tokens or not tokens[0].strip():
        raise ValueError("LOCAL_MCP_EXTERNAL_AI_CMD 不能为空。")

    exe_raw = os.path.expanduser(tokens[0].strip())
    extra_args = tokens[1:]
    if os.path.sep in exe_raw or (os.path.altsep and os.path.altsep in exe_raw):
        if not os.path.isabs(exe_raw):
            raise ValueError(f"LOCAL_MCP_EXTERNAL_AI_CMD 含路径分隔符时必须使用绝对路径：{exe_raw}")
        explicit = Path(exe_raw)
        if not explicit.is_file():
            raise RuntimeError(f"LOCAL_MCP_EXTERNAL_AI_CMD 指向的可执行文件不存在：{explicit}")
        if explicit.suffix.lower() not in {".mjs", ".js"} and not os.access(explicit, os.X_OK):
            raise RuntimeError(f"LOCAL_MCP_EXTERNAL_AI_CMD 指向的文件不可执行（缺少 +x 权限）：{explicit}")
        return [*_wrap_executable(explicit), *extra_args]

    resolved = shutil.which(exe_raw, path=path_env)
    if not resolved:
        raise RuntimeError(f"在 PATH 中未找到 LOCAL_MCP_EXTERNAL_AI_CMD 指定的命令：{exe_raw}")
    return [*_wrap_executable(Path(resolved)), *extra_args]


def _is_binary_attachment(fp: Path) -> bool:
    if fp.suffix.lower() in _BINARY_EXTENSIONS:
        return True
    mime, _ = mimetypes.guess_type(str(fp))
    return bool(mime and any(mime.startswith(pfx) for pfx in _BINARY_MIME_PREFIXES))


def _sanitize_cli_text(text: str) -> str:
    return text.replace("\x00", "")


def _truncate_utf8(text: str, max_bytes: int, suffix: str) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    keep = max(0, max_bytes - len(suffix_bytes))
    return encoded[:keep].decode("utf-8", errors="ignore") + suffix


def _build_web_prompt_and_attachments(prompt: str, files: list[Path]) -> tuple[str, list[str]]:
    """Split local files into native `--attach` binaries and bounded inlined text blocks."""
    attachments: list[str] = []
    text_blocks: list[str] = []
    remaining_text_bytes = MAX_WEB_INLINE_TEXT_BYTES

    for fp in files:
        if fp.is_symlink():
            raise PermissionError(f"安全拦截：禁止通过符号链接附加文件：{fp.name}")
        resolved = fp.resolve(strict=True)
        if is_protected_secret_file(fp) or is_protected_secret_file(resolved):
            raise PermissionError(f"安全拦截：禁止将敏感文件发送给外部模型：{fp.name}")
        st = resolved.stat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"附件不是常规文件：{fp.name}")

        if _is_binary_attachment(resolved):
            if st.st_size > MAX_WEB_BINARY_BYTES:
                raise ValueError(f"附件过大（超过 20MB）：{fp.name}")
            att_str = str(resolved)
            if "\x00" in att_str:
                raise ValueError(f"附件路径包含非法 NUL 字节：{fp.name}")
            attachments.append(att_str)
        else:
            if remaining_text_bytes <= 0:
                text_blocks.append(f"=== FILE: {resolved.name} ===\n[已省略：文本附件总大小超过 96KB 上限]\n=== END FILE ===")
                continue
            with resolved.open("rb") as fh:
                chunk = fh.read(remaining_text_bytes + 1)
            if len(chunk) > remaining_text_bytes:
                text_body = _sanitize_cli_text(chunk[:remaining_text_bytes].decode("utf-8", errors="replace"))
                text_body += f"\n\n[已截断：原文件共 {st.st_size} 字节，仅展示前 {remaining_text_bytes} 字节]"
                remaining_text_bytes = 0
            else:
                text_body = _sanitize_cli_text(chunk.decode("utf-8", errors="replace"))
                remaining_text_bytes -= len(chunk)
            text_blocks.append(f"=== FILE: {resolved.name} ===\n{text_body}\n=== END FILE ===")

    clean_prompt = _sanitize_cli_text(prompt)
    if text_blocks:
        full_prompt = "\n\n".join(text_blocks) + "\n\n" + clean_prompt
    else:
        full_prompt = clean_prompt
    full_prompt = _truncate_utf8(
        full_prompt,
        MAX_WEB_PROMPT_UTF8_BYTES,
        "\n\n[已截断：总提示词超过 100KB 参数上限]",
    )
    return full_prompt, attachments


def _parse_external_ai_json(raw_out: str) -> dict[str, Any] | None:
    cleaned = (raw_out or "").strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    idx = cleaned.rfind("\n{")
    if idx != -1:
        try:
            parsed = json.loads(cleaned[idx + 1 :])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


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


def _resolve_model_and_thinking(
    model_name: str,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
    *,
    allow_web_display_name: bool = False,
) -> tuple[str, str]:
    raw_model = str(model_name or "").strip()
    if not raw_model or raw_model.lower() == "default":
        raw_model = _default_model_from_env(allow_web_display_name=allow_web_display_name)

    if allow_web_display_name:
        if _WEB_MODEL_NAME_RE.fullmatch(raw_model):
            resolved = raw_model
        else:
            raise ValueError(f"无效的模型名称：{raw_model!r}")
    else:
        lower = raw_model.lower()
        if lower in _MODEL_ALIASES:
            resolved = _MODEL_ALIASES[lower]
        elif _MODEL_ID_RE.fullmatch(raw_model):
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
    backend: str = DEFAULT_BACKEND,
    account_id: str = DEFAULT_ACCOUNT_ID,
    model: str = "",
    thinking_level: str = DEFAULT_THINKING_LEVEL,
    max_concurrency: int = 3,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    force_refresh_cookies: bool = False,
    temporary: bool = True,
    on_task_update: Any = None,
) -> dict[str, Any]:
    """Run up to 5 local multimodal AI tasks.

    Defaults to `backend="aistudio_web"`, routing through the user-configured
    `LOCAL_MCP_EXTERNAL_AI_CMD` CLI. Pass `backend="aistudio_only"` to restrict provider to
    `aistudio`, or `backend="api"` to explicitly use the REST `generateContent` API.
    """
    del force_refresh_cookies, temporary  # 兼容旧调用签名
    if not tasks or not isinstance(tasks, list):
        raise ValueError("tasks 不能为空，必须传入至少 1 条任务。")
    if len(tasks) > MAX_TASKS_PER_CALL:
        raise ValueError(f"单次最多调度 {MAX_TASKS_PER_CALL} 个本地 AI 任务（当前传入 {len(tasks)} 个）。")

    resolved_backend = _resolve_backend(backend)
    per_task_timeout = max(15, min(int(timeout_seconds), 450))

    norm_tasks: list[dict[str, Any]] = []
    for idx, item in enumerate(tasks, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 条任务格式无效，必须为对象。")
        prompt = _sanitize_cli_text(str(item.get("prompt") or "")).strip()
        if not prompt:
            raise ValueError(f"第 {idx} 条任务缺少 prompt。")
        tid = _sanitize_cli_text(str(item.get("id") or f"task-{idx}")).strip() or f"task-{idx}"
        role = _sanitize_cli_text(str(item.get("role") or f"本地 AI 任务 {idx}")).strip() or f"本地 AI 任务 {idx}"
        raw_files = item.get("files") or []
        if isinstance(raw_files, str):
            raw_files = [raw_files]
        elif not isinstance(raw_files, list):
            raise ValueError(f"任务 {tid} 的 files 参数必须为路径列表。")
        files: list[Path] = []
        for fp in raw_files:
            fp_str = str(fp or "").strip()
            if not fp_str:
                continue
            if "\x00" in fp_str:
                raise ValueError(f"任务 {tid} 的附件路径包含非法 NUL 字节。")
            raw_p = Path(os.path.expanduser(fp_str))
            if raw_p.is_symlink():
                raise PermissionError(f"安全拦截：禁止通过符号链接附加文件：{fp_str}")
            if is_protected_secret_file(raw_p):
                raise PermissionError(f"安全拦截：禁止将敏感文件发送给外部模型：{raw_p.name}")
            p = raw_p.resolve()
            if not p.exists():
                raise FileNotFoundError(f"任务 {tid} 指定的附件不存在：{fp_str}")
            st = p.stat()
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"任务 {tid} 指定的附件不是常规文件：{fp_str}")
            if is_protected_secret_file(p):
                raise PermissionError(f"安全拦截：禁止将敏感文件发送给外部模型：{p.name}")
            files.append(p)
        norm_tasks.append({"id": tid, "role": role, "prompt": prompt, "files": files})

    started_all = time.monotonic()

    if resolved_backend in {"aistudio_web", "aistudio_only"}:
        subproc_env = _build_subprocess_env()
        has_external_cmd = bool(os.environ.get("LOCAL_MCP_EXTERNAL_AI_CMD", "").strip())
        external_ai_cmd = (
            _resolve_external_ai_command(search_path=subproc_env.get("PATH", "")) if has_external_cmd else []
        )
        provider = "auto" if resolved_backend == "aistudio_web" else "aistudio"
        raw_acct = str(account_id or DEFAULT_ACCOUNT_ID).strip()
        web_account = "auto" if raw_acct.lower() in {"", "auto", "aistudio"} else raw_acct
        if not _ACCOUNT_ID_RE.match(web_account):
            raise ValueError(f"无效的 account_id：{web_account!r}")
        web_lock = _get_web_cli_lock()

        async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
            if proc.returncode is not None:
                return
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                pass

        async def _run_one_web(t: dict[str, Any]) -> dict[str, Any]:
            tid = t["id"]
            role = t["role"]
            t0 = time.monotonic()
            if callable(on_task_update):
                try:
                    on_task_update(tid, role, "in_progress", f"排队等待 AI Studio 网页通道 ({provider}/{web_account})")
                except Exception:
                    pass
            try:
                full_prompt, attachments = await asyncio.to_thread(
                    _build_web_prompt_and_attachments, t["prompt"], t["files"]
                )
                if not external_ai_cmd:
                    from headless_resume import run_aistudio_web_task

                    resolved_model, resolved_level = _resolve_model_and_thinking(
                        model,
                        thinking_level,
                        allow_web_display_name=True,
                    )
                    web_model = "Pro" if resolved_model.lower() in {"pro", "pro-high", "gemini-pro"} else resolved_model
                    cdp_acct = "" if web_account == "auto" else web_account
                    async with web_lock:
                        if callable(on_task_update):
                            try:
                                on_task_update(
                                    tid,
                                    role,
                                    "in_progress",
                                    f"正在通过内置无头 AI Studio 网页端执行（{web_model}/{resolved_level}，附件 {len(attachments)} 个）",
                                )
                            except Exception:
                                pass
                        res = await asyncio.to_thread(
                            run_aistudio_web_task,
                            prompt_text=full_prompt,
                            attachments=attachments,
                            account_id=cdp_acct,
                            model=web_model,
                            thinking=resolved_level.lower(),
                            timeout_seconds=float(per_task_timeout),
                        )
                    if not isinstance(res, dict) or not res.get("ok"):
                        err_detail = str((res or {}).get("error") or (res or {}).get("reason") or "AI Studio 网页端执行失败")
                        raise RuntimeError(err_detail[:2000])
                    text = redact_secrets(str(res.get("text") or "").strip())
                    if not text:
                        raise RuntimeError("AI Studio 网页端返回了空文本。")
                    elapsed = round(time.monotonic() - t0, 2)
                    actual_acct = str(res.get("account_id") or cdp_acct or "default")
                    if callable(on_task_update):
                        try:
                            on_task_update(
                                tid,
                                role,
                                "done",
                                f"完成（aistudio_web/{actual_acct}，{elapsed}s，{len(text)} 字符）",
                            )
                        except Exception:
                            pass
                    return {
                        "id": tid,
                        "role": role,
                        "status": "ok",
                        "elapsed_seconds": elapsed,
                        "provider": "aistudio_web",
                        "account_id": actual_acct,
                        "text": text,
                        "thoughts_tokens": 0,
                    }

                argv = [
                    *external_ai_cmd,
                    "ask",
                    f"--provider={provider}",
                    f"--account={web_account}",
                    f"--timeout={per_task_timeout * 1000}",
                    f"--prompt={full_prompt}",
                ]
                for att in attachments:
                    argv.append(f"--attach={att}")

                async with web_lock:
                    if callable(on_task_update):
                        try:
                            on_task_update(tid, role, "in_progress", f"正在通过 AI Studio 网页免费通道执行（附件 {len(attachments)} 个）")
                        except Exception:
                            pass
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *argv,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            start_new_session=True,
                            env=subproc_env,
                        )
                    except OSError as exc:
                        if exc.errno == errno.E2BIG:
                            raise ValueError("提示词或附件参数过长，超出操作系统命令行参数上限，请精简文本内容。") from exc
                        raise
                    try:
                        stdout_bytes, stderr_bytes = await asyncio.wait_for(
                            proc.communicate(),
                            timeout=per_task_timeout + 15,
                        )
                    except asyncio.TimeoutError:
                        await _kill_process_group(proc)
                        raise TimeoutError(f"AI Studio 网页执行超时（>{per_task_timeout}s）")
                    except BaseException:
                        await _kill_process_group(proc)
                        raise

                raw_out = stdout_bytes.decode("utf-8", errors="replace").strip()
                raw_err = stderr_bytes.decode("utf-8", errors="replace").strip()
                parsed = _parse_external_ai_json(raw_out) or _parse_external_ai_json(raw_err)

                if parsed is not None:
                    if parsed.get("ok") is True:
                        text = redact_secrets(str(parsed.get("text") or "").strip())
                        if not text:
                            raise RuntimeError("外部 AI 通道返回了空文本。")
                        used_provider = str(parsed.get("provider") or provider)
                        used_account = str(parsed.get("accountId") or web_account)
                        elapsed = round(time.monotonic() - t0, 2)
                        if callable(on_task_update):
                            try:
                                on_task_update(
                                    tid,
                                    role,
                                    "done",
                                    f"完成（{used_provider}/{used_account}，{elapsed}s，{len(text)} 字符）",
                                )
                            except Exception:
                                pass
                        return {
                            "id": tid,
                            "role": role,
                            "status": "ok",
                            "elapsed_seconds": elapsed,
                            "provider": used_provider,
                            "account_id": used_account,
                            "text": text,
                            "thoughts_tokens": 0,
                        }
                    if parsed.get("needsLogin"):
                        login_cmd = str(parsed.get("loginCommand") or "").strip()
                        err_detail = str(parsed.get("error") or "需要重新登录外部 AI 账号")
                        hint = f"（请执行 `{login_cmd}`）" if login_cmd else ""
                        raise RuntimeError(f"需要登录{hint}：{err_detail}")
                    err_detail = str(parsed.get("error") or parsed.get("message") or raw_err or raw_out)
                    raise RuntimeError(err_detail[:2000])

                if proc.returncode == 0 and raw_out:
                    text = redact_secrets(raw_out)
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
                        "provider": provider,
                        "account_id": web_account,
                        "text": text,
                        "thoughts_tokens": 0,
                    }

                raise RuntimeError((raw_err or raw_out or f"外部 AI CLI 退出码 {proc.returncode}")[:2000])
            except Exception as exc:
                elapsed = round(time.monotonic() - t0, 2)
                raw_err = str(exc).strip() or type(exc).__name__
                err_msg = redact_secrets(raw_err)[:2000]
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

        results: list[dict[str, Any]] = []
        for t in norm_tasks:
            results.append(await _run_one_web(t))

        ok_count = sum(1 for r in results if r["status"] == "ok")
        used_accounts = sorted({str(r.get("account_id")) for r in results if r.get("account_id")})
        used_providers = sorted({str(r.get("provider")) for r in results if r.get("provider")})
        return {
            "backend": resolved_backend,
            "account_id": ", ".join(used_accounts) if used_accounts else web_account,
            "model": f"AI Studio Web 免费通道 ({', '.join(used_providers) if used_providers else provider})",
            "cookies_refreshed": False,
            "total": len(results),
            "succeeded": ok_count,
            "failed": len(results) - ok_count,
            "elapsed_seconds": round(time.monotonic() - started_all, 2),
            "results": results,
        }

    # Optional explicit REST API backend (`backend="api"`)
    resolved_model, resolved_thinking = _resolve_model_and_thinking(model, thinking_level)
    api_key = _resolve_ai_studio_api_key()
    conc = max(1, min(int(max_concurrency), MAX_CONCURRENCY, len(norm_tasks)))
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{resolved_model}:generateContent"
    sem = asyncio.Semaphore(conc)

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

    async def _run_one_api(t: dict[str, Any]) -> dict[str, Any]:
        tid = t["id"]
        role = t["role"]
        t0 = time.monotonic()
        if callable(on_task_update):
            try:
                on_task_update(tid, role, "in_progress", f"正在通过 AI Studio API {resolved_model} ({resolved_thinking}) 执行")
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

    results = await asyncio.gather(*(_run_one_api(t) for t in norm_tasks))

    ok_count = sum(1 for r in results if r["status"] == "ok")
    return {
        "backend": "api",
        "account_id": account_id or "aistudio-api",
        "model": f"{resolved_model} ({resolved_thinking})",
        "cookies_refreshed": False,
        "total": len(results),
        "succeeded": ok_count,
        "failed": len(results) - ok_count,
        "elapsed_seconds": round(time.monotonic() - started_all, 2),
        "results": results,
    }
