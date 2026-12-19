#!/usr/bin/env python3
"""
delegate-to-gemini.py — Zero-token blocking CLI for web-ai-local-mcp Delegate Mode.

Supports two backends with automatic priority routing (`--backend auto`, default):
  1. Google AI Studio (`ai-studio`, prioritized when an API key is configured):
     - Runs `--test-cmd` locally, captures bounded `git diff` + changed files +
       optional `--context-file`s, encodes `--attach` images/PDFs as inlineData,
       and calls Gemini (default `gemini-2.5-pro` with `high` thinking level) for a
       strict <= 8 KiB structured JSON report.
     - Automatically falls back to Gemini Web CDP if AI Studio has no key, hits
       quota/rate limits (HTTP 402/403/429/5xx), exceeds inline payload limits, or
       encounters network errors.
  2. Gemini Web via local MCP (`gemini-web`):
     - Dispatches the task + native CDP `--attach` files to Gemini Web through the
       local MCP control plane, waits via HTTP long-polling with zero external LLM
       tokens consumed while waiting, and prints the compact JSON report.

Exit codes:
  0 — Task completed with status == "passed"
  1 — Task completed with status != "passed" (e.g., "failed")
  4 — Human intervention required (e.g., Gemini Web login / CAPTCHA / 2FA)
  2 — Configuration, network, HTTP, timeout, or cancellation error
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delegate_explore  # noqa: E402  只读查代码工具，与本脚本同目录

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from secrets_guard import redact_secrets as _repo_redact_secrets
except Exception:  # pragma: no cover - standalone fallback
    _repo_redact_secrets = None

try:
    import task_bus as _task_bus
except Exception:  # pragma: no cover - standalone fallback
    _task_bus = None

VALID_MODES = ("verify", "review", "verify-and-review", "visual-acceptance", "custom")
VALID_BACKENDS = ("auto", "aistudio-web", "ai-studio", "gemini-web")
VALID_THINKING_LEVELS = ("low", "medium", "high", "xhigh")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_AI_STUDIO_MODEL = "gemini-2.5-pro"
# 报告上限：每条问题要能写清证据（哪个文件哪一行、为什么），3 KiB 常被截断；8 KiB 仍远小于读一个大文件
MAX_REPORT_BYTES = 8192
# 仍只在原有三种评审模式默认启用查证；没有固定的默认总轮数。
DEFAULT_EXPLORE_MODES = frozenset({"review", "verify-and-review", "visual-acceptance"})
MAX_EXPLICIT_EXPLORE_ROUNDS = 8  # 私有本机手动设置保留原 0–8 范围
MAX_NO_PROGRESS_ROUNDS = 2
MAX_CONTEXT_FILES = 20
MAX_CONTEXT_FILE_BYTES = 256 * 1024
MAX_AUTO_CONTEXT_FILES_DEFAULT = 12
MAX_AUTO_CONTEXT_FILES_CAP = 20
MAX_AUTO_CONTEXT_FILE_BYTES = 48 * 1024
MAX_AUTO_CONTEXT_BUDGET_CHARS = 96 * 1024
MAX_REPO_TREE_PATHS = 200
MAX_DIFF_CHARS = 96 * 1024
MAX_CHANGED_FILES_BUDGET_CHARS = 96 * 1024
MAX_TEST_OUTPUT_CHARS = 12 * 1024
MAX_AI_STUDIO_INLINE_BYTES = 15 * 1024 * 1024
MAX_AISTUDIO_WEB_PROMPT_BYTES = 480 * 1024
AI_STUDIO_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

_AUTO_CONTEXT_SKIP_NAMES = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "cargo.lock",
        "podfile.lock",
        "package.resolved",
        "gemfile.lock",
        "composer.lock",
        "uv.lock",
    }
)
_AUTO_CONTEXT_SKIP_SUFFIXES = (".min.js", ".min.css", ".map", ".svg", ".pbxproj", ".xcworkspacedata", ".lock")
_AUTO_CONTEXT_SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        "dist",
        "build",
        ".build",
        "deriveddata",
        "pods",
        "vendor",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        ".nuxt",
        "target",
    }
)
_GENERIC_FILE_STEMS = frozenset(
    {
        "index",
        "main",
        "init",
        "__init__",
        "test",
        "tests",
        "utils",
        "util",
        "helpers",
        "helper",
        "common",
        "config",
        "types",
        "models",
        "views",
        "app",
        "server",
        "client",
        "readme",
        "changelog",
        "setup",
        "constants",
        "styles",
    }
)
_SYMBOL_STOPWORDS = frozenset(
    {
        "self",
        "true",
        "false",
        "none",
        "null",
        "return",
        "import",
        "from",
        "init",
        "body",
        "view",
        "data",
        "state",
        "error",
        "result",
        "value",
        "items",
        "item",
        "index",
        "count",
        "title",
        "name",
        "text",
        "style",
        "color",
        "width",
        "height",
        "start",
        "stop",
        "main",
        "test",
        "setup",
        "teardown",
        "async",
        "await",
        "const",
        "class",
        "struct",
        "enum",
        "func",
        "function",
        "default",
        "export",
        "public",
        "private",
        "internal",
        "static",
        "override",
        "final",
        "string",
        "number",
        "boolean",
        "object",
        "array",
        "list",
        "dict",
        "args",
        "kwargs",
        "options",
        "config",
        "params",
        "payload",
        "response",
        "request",
    }
)
_DIFF_DECL_RE = re.compile(
    r"^[+-]\s*(?:export\s+(?:default\s+)?)?"
    r"(?:public\s+|private\s+|internal\s+|fileprivate\s+|open\s+|protected\s+|final\s+|static\s+|async\s+|override\s+)*"
    r"(?:def|class|struct|enum|protocol|actor|func|function|interface|type|const)\s+([A-Za-z_][A-Za-z0-9_]{3,63})\b"
)
_DIFF_HUNK_DECL_RE = re.compile(
    r"^@@[^@]+@@\s*.*?\b(?:def|class|struct|enum|protocol|actor|func|function|interface|type)\s+([A-Za-z_][A-Za-z0-9_]{3,63})\b"
)
_SIM_DEVICE_RE = re.compile(r"^(?:booted|[A-Fa-f0-9][A-Fa-f0-9-]{7,63})$")
_SIM_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,199}$")

EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_ERROR = 2
EXIT_NEEDS_HUMAN = 4

_RUN_ID_RE = re.compile(r"^run-\d{8}-\d{6}-[0-9a-f]{6}\Z")
_MAX_KEPT_RUNS = 40


def _resolve_runs_dir(override: str = "") -> Path:
    raw = str(override or os.environ.get("DELEGATE_RUNS_DIR") or "").strip()
    base = Path(os.path.expanduser(raw)) if raw else (Path.home() / ".gemini-local-mcp" / "delegate-runs")
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def _atomic_write_ledger(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_ledger(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


_WORKER_STARTUP_GRACE_SECONDS = 15.0


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _pid_alive(pid: Any) -> bool:
    if not _is_strict_int(pid) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _iter_run_ledgers_by_mtime(runs_dir: Path) -> list[Path]:
    entries: list[tuple[float, Path]] = []
    try:
        candidates = list(runs_dir.glob("run-*.json"))
    except OSError:
        return []
    for p in candidates:
        if p.name.endswith(".req.json") or not _RUN_ID_RE.match(p.stem):
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        entries.append((mtime, p))
    entries.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in entries]


def _prune_old_runs(runs_dir: Path, keep: int = _MAX_KEPT_RUNS) -> None:
    ledgers = _iter_run_ledgers_by_mtime(runs_dir)
    for old in ledgers[keep:]:
        rec = _read_ledger(old)
        if rec and str(rec.get("state") or "") == "running" and _pid_alive(rec.get("pid")):
            continue
        stem = old.stem
        for suffix in (".json", ".req.json", ".stderr.log"):
            try:
                (runs_dir / f"{stem}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass


def _resolve_run_id(runs_dir: Path, raw: str, cwd: str = "") -> str:
    raw_str = str(raw or "")
    target = raw_str.strip()
    if target == "latest":
        candidates = _iter_run_ledgers_by_mtime(runs_dir)
        norm_cwd = os.path.realpath(os.path.abspath(cwd)) if cwd else ""
        for p in candidates:
            rec = _read_ledger(p)
            if not rec:
                continue
            rec_cwd = str(rec.get("cwd") or "")
            if norm_cwd and (not rec_cwd or os.path.realpath(os.path.abspath(rec_cwd)) != norm_cwd):
                continue
            rid = str(rec.get("run_id") or p.stem)
            if _RUN_ID_RE.match(rid):
                return rid
        return ""
    if _RUN_ID_RE.match(raw_str):
        return raw_str
    return ""


def _read_stderr_tail(runs_dir: Path, run_id: str, max_chars: int = 2000) -> str:
    log_path = runs_dir / f"{run_id}.stderr.log"
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
        return raw[-max_chars:].strip()
    except OSError:
        return ""


def _list_runs_summary(runs_dir: Path, limit: int = 10) -> list[dict[str, Any]]:
    now = time.time()
    out: list[dict[str, Any]] = []
    ledgers = _iter_run_ledgers_by_mtime(runs_dir)
    for p in ledgers[:limit]:
        rec = _read_ledger(p)
        if not rec:
            continue
        pid = rec.get("pid")
        created = float(rec.get("created_at") or now)
        updated = float(rec.get("updated_at") or created)
        state = str(rec.get("state") or "unknown")
        alive = _pid_alive(pid) if state == "running" else False
        out.append(
            {
                "run_id": rec.get("run_id") or p.stem,
                "state": state,
                "alive": alive,
                "pid": pid,
                "mode": rec.get("mode", ""),
                "cwd": rec.get("cwd", ""),
                "exit_code": rec.get("exit_code"),
                "elapsed_seconds": round(max(0.0, (now if state == "running" else updated) - created), 1),
            }
        )
    return out


def _emit_finished_ledger(rec: dict[str, Any], run_id: str, output_format: str) -> int:
    out_obj = rec.get("output")
    if not isinstance(out_obj, dict):
        out_obj = {
            "ok": False,
            "error": "empty_worker_output",
            "message": "Detached worker exited without output.",
        }
    if "run_id" not in out_obj:
        out_obj = {**out_obj, "run_id": run_id}
    _emit_output(out_obj, output_format)
    code = rec.get("exit_code")
    return int(code) if _is_strict_int(code) else EXIT_ERROR


def _reap_child_bounded(child_proc: subprocess.Popen[Any] | None, timeout: float = 2.0) -> None:
    if child_proc is None or child_proc.returncode is not None:
        return
    try:
        child_proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass


def _mark_worker_died(
    runs_dir: Path,
    ledger_path: Path,
    rec: dict[str, Any] | None,
    run_id: str,
    output_format: str,
) -> int:
    try:
        (runs_dir / f"{run_id}.req.json").unlink(missing_ok=True)
    except OSError:
        pass
    stderr_tail = _read_stderr_tail(runs_dir, run_id)
    err_out = {
        "ok": False,
        "run_id": run_id,
        "error": "worker_died",
        "message": "Detached delegate worker exited unexpectedly before writing a final report.",
        "stderr_tail": stderr_tail,
    }
    now = time.time()
    updated_rec = dict(rec) if isinstance(rec, dict) else {"run_id": run_id, "created_at": now}
    updated_rec["state"] = "error"
    updated_rec["exit_code"] = EXIT_ERROR
    updated_rec["output"] = err_out
    updated_rec["updated_at"] = now
    try:
        _atomic_write_ledger(ledger_path, updated_rec)
    except OSError:
        pass
    _emit_output(err_out, output_format)
    return EXIT_ERROR


def _wait_for_detached_run(
    runs_dir: Path,
    run_id: str,
    output_format: str,
    *,
    child_proc: subprocess.Popen[Any] | None = None,
) -> int:
    ledger_path = runs_dir / f"{run_id}.json"
    if not ledger_path.exists():
        _emit_output(
            {"ok": False, "error": "run_not_found", "run_id": run_id, "message": f"No delegate run found: {run_id}"},
            output_format,
        )
        return EXIT_ERROR

    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_term(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):
        pass

    dead_checks = 0
    missing_checks = 0
    try:
        while True:
            child_exited = child_proc is not None and child_proc.poll() is not None
            rec = _read_ledger(ledger_path)
            if rec and str(rec.get("state") or "") in ("done", "error"):
                _reap_child_bounded(child_proc)
                return _emit_finished_ledger(rec, run_id, output_format)

            if child_exited:
                # Child has been reaped; re-read ledger once in case it finished right before exit.
                rec = _read_ledger(ledger_path)
                if rec and str(rec.get("state") or "") in ("done", "error"):
                    return _emit_finished_ledger(rec, run_id, output_format)
                return _mark_worker_died(runs_dir, ledger_path, rec, run_id, output_format)

            if child_proc is None:
                if not ledger_path.exists():
                    missing_checks += 1
                    if missing_checks >= 2:
                        _emit_output(
                            {
                                "ok": False,
                                "error": "run_not_found",
                                "run_id": run_id,
                                "message": f"Delegate run ledger disappeared: {run_id}",
                            },
                            output_format,
                        )
                        return EXIT_ERROR
                else:
                    missing_checks = 0
                if rec:
                    pid = rec.get("pid")
                    if _is_strict_int(pid) and pid > 0:
                        if not _pid_alive(pid):
                            dead_checks += 1
                            if dead_checks >= 2:
                                fresh = _read_ledger(ledger_path)
                                if fresh and str(fresh.get("state") or "") in ("done", "error"):
                                    return _emit_finished_ledger(fresh, run_id, output_format)
                                return _mark_worker_died(runs_dir, ledger_path, fresh or rec, run_id, output_format)
                        else:
                            dead_checks = 0
                    else:
                        created_at = rec.get("created_at")
                        created_ts = float(created_at) if isinstance(created_at, (int, float)) and not isinstance(created_at, bool) else 0.0
                        if created_ts > 0.0 and (time.time() - created_ts) >= _WORKER_STARTUP_GRACE_SECONDS:
                            fresh = _read_ledger(ledger_path)
                            if fresh and str(fresh.get("state") or "") in ("done", "error"):
                                return _emit_finished_ledger(fresh, run_id, output_format)
                            fresh_pid = fresh.get("pid") if fresh else None
                            if not (_is_strict_int(fresh_pid) and fresh_pid > 0 and _pid_alive(fresh_pid)):
                                return _mark_worker_died(runs_dir, ledger_path, fresh or rec, run_id, output_format)
            time.sleep(0.4)
    except KeyboardInterrupt:
        print(
            f"[delegate] foreground interrupted; background run continues. Resume with: --resume {run_id}",
            file=sys.stderr,
        )
        return EXIT_ERROR
    finally:
        try:
            signal.signal(signal.SIGTERM, prev_sigterm)
        except (ValueError, OSError):
            pass

_BINARY_MIME_MAP = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".pdf": "application/pdf",
}

_TEXT_ATTACHMENT_EXTS = frozenset({".txt", ".md", ".json", ".csv", ".log"})
_ALLOWED_ATTACHMENT_EXTS = frozenset(_BINARY_MIME_MAP.keys()) | _TEXT_ATTACHMENT_EXTS

_SENSITIVE_NAME_TOKENS = (
    "secret",
    "credential",
    "token",
    "private_key",
    "keystore",
    "apikey",
    "api_key",
)
_SENSITIVE_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})

_SENSITIVE_HOME_DIRS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".config",
    ".claude",
    ".gemini-local-mcp",
    ".docker",
    ".gcloud",
    ".azure",
    ".gemini",
    ".cursor",
    "Library/Keychains",
    "Library/Application Support",
)

_FALLBACK_TOKEN_PATTERNS = (
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED:GOOGLE_API_KEY]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "[REDACTED:API_KEY]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED:GITHUB_TOKEN]"),
)

_KEY_ENV_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AI_STUDIO_API_KEY")


class AiStudioFallbackError(Exception):
    """Raised when AI Studio fails in a way that auto mode can safely fall back from."""

    def __init__(self, reason: str, message: str, http_status: int | None = None, needs_human: bool = False):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.http_status = http_status
        self.needs_human = needs_human


class AiStudioFatalError(Exception):
    """Raised when AI Studio fails due to client/config error that should not silently fall back."""

    def __init__(self, reason: str, message: str, http_status: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.http_status = http_status


def _build_opener() -> urllib.request.OpenerDirector:
    """Bypass system HTTP_PROXY/HTTPS_PROXY so loopback traffic never hits a proxy."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _build_external_opener() -> urllib.request.OpenerDirector:
    """Use default urllib opener (respecting system proxy if configured) for external HTTPS."""
    return urllib.request.build_opener()


def _format_host_port(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _redact_text(text: str, extra_secrets: list[tuple[str, str]] | None = None) -> str:
    if not text:
        return text
    out = text
    if _repo_redact_secrets is not None:
        try:
            out = _repo_redact_secrets(out)
        except Exception:
            pass
    if extra_secrets:
        for label, val in extra_secrets:
            clean_val = str(val or "").strip()
            if len(clean_val) >= 6:
                out = out.replace(clean_val, f"[REDACTED:{label}]")
    for pat, repl in _FALLBACK_TOKEN_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _parse_env_file_map(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        if not path.is_file():
            return result
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export ") :].strip()
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
            v = v[1:-1]
        else:
            v = re.split(r"\s+#", v, maxsplit=1)[0].strip()
        if k and v:
            result[k] = v
    return result


def _read_key_file(path_str: str) -> str:
    if not path_str or not path_str.strip():
        return ""
    p = Path(os.path.expanduser(path_str.strip()))
    try:
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    return ""


def _config_file_candidates(filename: str) -> list[Path]:
    """Candidate config paths: repo root first, then optional LOCAL_MCP_HOME, then ~/.web-ai-local-mcp."""
    out = [_REPO_ROOT / filename]
    custom_home = os.environ.get("LOCAL_MCP_HOME", "").strip()
    if custom_home:
        out.append(Path(custom_home).expanduser() / filename)
    out.append(Path.home() / ".web-ai-local-mcp" / filename)
    return out


def _resolve_secret(explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    env_val = os.environ.get("MCP_SECRET", "").strip()
    if env_val:
        return env_val
    for path in _config_file_candidates(".mcp_secret"):
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


def _resolve_ai_studio_api_key(explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip()

    for env_key in _KEY_ENV_NAMES:
        val = os.environ.get(env_key, "").strip()
        if val:
            return val

    key_file_env = os.environ.get("AI_STUDIO_API_KEY_FILE", "").strip()
    if key_file_env:
        val = _read_key_file(key_file_env)
        if val:
            return val

    env_files = _config_file_candidates(".env.secrets") + _config_file_candidates(".env")
    for ef in env_files:
        parsed = _parse_env_file_map(ef)
        for env_key in _KEY_ENV_NAMES:
            if parsed.get(env_key):
                return parsed[env_key]
        if parsed.get("AI_STUDIO_API_KEY_FILE"):
            val = _read_key_file(parsed["AI_STUDIO_API_KEY_FILE"])
            if val:
                return val

    return ""


def _delegate_fallback_setting() -> str:
    """DELEGATE_GEMINI_FALLBACK from the process env, else from the repo / home .env (the CLI runs outside server.py)."""
    val = os.environ.get("DELEGATE_GEMINI_FALLBACK", "").strip()
    if val:
        return val.lower()
    for ef in _config_file_candidates(".env"):
        val = _parse_env_file_map(ef).get("DELEGATE_GEMINI_FALLBACK", "").strip()
        if val:
            return val.lower()
    return ""


# ---- 规则文件：复审方按用户自己的规矩挑问题 ----
PROJECT_RULE_NAMES = ("AGENTS.md", "CLAUDE.md")
MAX_RULE_FILE_BYTES = 64 * 1024
MAX_RULES_TOTAL_BYTES = 160 * 1024
RULES_PREAMBLE = (
    "## Project and team rules (judge the change against these)\n"
    "These files are the user's own engineering rules. Report a violation by the code, UI text, design tokens, "
    "data compatibility, tests or repository content under review as a finding, citing the rule (file and heading) "
    "and the offending file:line. Ignore rules that only govern how the assistant talks to the user, schedules work, "
    "uses devices or accounts. Where a project rule and a global rule disagree, the project rule wins.\n"
)


def _configured_rule_files() -> list[str]:
    """DELEGATE_RULE_FILES (os.pathsep-separated, ~ allowed) from the env, else from the repo / home .env."""
    raw = os.environ.get("DELEGATE_RULE_FILES", "").strip()
    if not raw:
        for ef in _config_file_candidates(".env"):
            raw = _parse_env_file_map(ef).get("DELEGATE_RULE_FILES", "").strip()
            if raw:
                break
    return [x.strip() for x in raw.split(os.pathsep) if x.strip()]


def _collect_rule_files(cwd: Path) -> list[tuple[str, Path]]:
    """Project rule files (AGENTS.md / CLAUDE.md in cwd and the git root) first, then the configured global ones."""
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(label: str, path: Path, confine_to: Path | None = None) -> None:
        try:
            resolved = path.expanduser().resolve()
        except (OSError, RuntimeError):
            return
        key = _norm_path_str(resolved)
        if key in seen or not resolved.is_file() or _is_sensitive_path_local(resolved):
            return
        if confine_to is not None and not _is_within_dir(resolved, confine_to):
            return  # 仓库里的 AGENTS.md 是指向仓库外的快捷方式：不读（只有用户自己配的全局规则可以在外面）
        seen.add(key)
        found.append((label, resolved))

    dirs = [cwd.resolve()]
    rc, top = _run_git_text(cwd, ["rev-parse", "--show-toplevel"])
    if rc == 0 and top.strip():
        top_path = Path(top.strip()).resolve()
        if top_path not in dirs:
            dirs.append(top_path)
    for d in dirs:
        for name in PROJECT_RULE_NAMES:
            cand = d / name
            _add(f"project: {os.path.relpath(cand, cwd.resolve())}", cand, confine_to=d)
    for raw in _configured_rule_files():
        _add(f"global: {raw}", Path(raw))
    return found


def _rules_section(cwd: Path, extra_secrets: list[tuple[str, str]], enabled: bool = True) -> tuple[str, list[str]]:
    """Prompt section with the rule files (redacted, size-capped) and the labels that went in."""
    if not enabled:
        return "", []
    blocks: list[str] = []
    labels: list[str] = []
    omitted: list[str] = []
    used = 0
    for label, path in _collect_rule_files(cwd):
        try:
            with path.open("rb") as fh:
                raw = fh.read(MAX_RULE_FILE_BYTES + 4)  # 只读够用的部分，配错一个大文件也不会占满内存
        except OSError:
            continue
        if _is_probably_binary(raw):
            continue
        text = _redact_text(raw.decode("utf-8", errors="replace"), extra_secrets)
        left = MAX_RULES_TOTAL_BYTES - used
        if left < 1024:
            omitted.append(label)
            continue
        # 排在前面的规则优先；超出总量的那份截短，再往后的整份略去并写明
        text = _truncate_utf8_bytes(text, min(MAX_RULE_FILE_BYTES, left), suffix="\n...[rule file truncated]...")
        used += len(text.encode("utf-8"))
        labels.append(label)
        longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
        fence = "`" * max(3, longest + 1)  # 外层围栏比文件里最长的反引号串还长，文件内的代码块不会提前收尾
        blocks.append(f"#### {label}\n{fence}markdown\n{text}\n{fence}")
    if omitted:
        blocks.append("(rule files omitted, over the size budget: " + ", ".join(omitted) + ")")
        labels.extend(f"{lab} (omitted: over budget)" for lab in omitted)
    if not blocks:
        return "", []
    return RULES_PREAMBLE + "\n" + "\n\n".join(blocks) + "\n", labels


def _normalize_model_id(raw_model: str) -> str:
    m = str(raw_model or "").strip()
    if m.lower().startswith("models/"):
        m = m[len("models/") :].strip()
    return m or DEFAULT_AI_STUDIO_MODEL


def _resolve_ai_studio_model(explicit_model: str = "") -> str:
    if explicit_model and explicit_model.strip():
        return _normalize_model_id(explicit_model)
    for key in ("AI_STUDIO_MODEL", "GEMINI_MODEL"):
        val = os.environ.get(key, "").strip()
        if val:
            return _normalize_model_id(val)
    for ef in _config_file_candidates(".env"):
        parsed = _parse_env_file_map(ef)
        for key in ("AI_STUDIO_MODEL", "GEMINI_MODEL"):
            if parsed.get(key):
                return _normalize_model_id(parsed[key])
    return DEFAULT_AI_STUDIO_MODEL


def _http_json(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    origin: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
    secret: str = "",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data: bytes | None = None
    headers: dict[str, str] = {"Accept": "application/json"}
    if origin:
        headers["Origin"] = origin
        headers["Sec-Fetch-Site"] = "same-origin"
    if secret:
        headers["X-MCP-Secret"] = secret
    if extra_headers:
        headers.update(extra_headers)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = {"ok": False, "error": "invalid_json_response", "raw": raw[:500]}
            return int(resp.status), parsed if isinstance(parsed, dict) else {"data": parsed}
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"ok": False, "error": f"http_{exc.code}", "message": raw[:500] or str(exc)}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"data": parsed}


def _cancel_task_best_effort(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    origin: str,
    task_id: str,
    reason: str,
    secret: str = "",
) -> None:
    if not task_id:
        return
    try:
        _http_json(
            opener,
            "POST",
            f"{base_url}/activity/delegate/tasks/{urllib.parse.quote(task_id, safe='')}/cancel",
            origin,
            payload={"reason": reason},
            timeout=5.0,
            secret=secret,
        )
    except Exception:
        pass


def _emit_output(data: dict[str, Any], fmt: str) -> None:
    if fmt == "text":
        state = data.get("state") or data.get("status") or ("ok" if data.get("ok") else "error")
        summary = data.get("summary") or data.get("message") or ""
        header = f"[{state}]"
        if data.get("run_id"):
            header += f" run_id={data['run_id']}"
        if data.get("alive") is not None:
            header += f" alive={str(bool(data['alive'])).lower()}"
        if data.get("elapsed_seconds") is not None:
            header += f" elapsed={data['elapsed_seconds']}s"
        if data.get("exit_code") is not None:
            header += f" exit_code={data['exit_code']}"
        if data.get("backend"):
            header += f" backend={data['backend']}"
        if data.get("model"):
            header += f" model={data['model']}"
        if data.get("task_id"):
            header += f" task_id={data['task_id']}"
        if data.get("tests_passed") is not None:
            header += f" tests_passed={data['tests_passed']}"
        print(header)
        runs = data.get("runs")
        if isinstance(runs, list):
            if not runs:
                print("No detached runs found.")
            else:
                for r in runs:
                    if isinstance(r, dict):
                        print(
                            f"  - {r.get('run_id', '')} state={r.get('state', '')} "
                            f"alive={str(bool(r.get('alive'))).lower()} "
                            f"mode={r.get('mode', '')} exit_code={r.get('exit_code')} "
                            f"elapsed={r.get('elapsed_seconds', 0)}s"
                        )
        if data.get("fallback_reason"):
            print(f"fallback_reason={data['fallback_reason']}")
        if data.get("sim_screenshot"):
            print(f"sim_screenshot={data['sim_screenshot']}")
        for shot in data.get("sim_screenshots") or []:
            print(f"sim_screenshot={shot}")
        if data.get("explored"):
            print(f"explored={len(data['explored'])} lookup(s)")
        if data.get("explore_rounds"):
            r = data["explore_rounds"]
            cap = r.get("max")
            budget = f"/{cap}" if cap is not None else " (evidence-driven)"
            print(f"explore_rounds={r.get('used')}{budget}")
        if isinstance(data.get("explore_policy"), dict):
            p = data["explore_policy"]
            print(f"explore_policy=requested:{p.get('requested')} effective:{p.get('effective')} "
                  f"source:{p.get('source')} stop:{p.get('stop_reason')}")
        if data.get("explore_limit_hit"):
            print(f"explore_limit_hit={data['explore_limit_hit']}  <- review was cut short")
        if data.get("images_blocked"):
            print("images_blocked=true  <- some requested images were not delivered")
        if data.get("rules"):
            print("rules=" + ", ".join(data["rules"]))
        for att in data.get("rotations") or []:
            print(f"rotation={att.get('account_id')}:{att.get('status')}:{att.get('reason') or ''}")
        if summary:
            print(summary)
        for label, key in (
            ("Blockers", "blockers"),
            ("Mediums", "mediums"),
            ("Minors", "minors"),
            ("Unchecked", "unchecked"),
            ("Next actions", "next_actions"),
            ("Artifacts", "artifacts"),
        ):
            items = data.get(key)
            if isinstance(items, list) and items:
                print(f"\n{label}:")
                for item in items:
                    print(f"  - {item}")
        return

    print(json.dumps(data, ensure_ascii=False, indent=2))


def _resolve_prompt(args: argparse.Namespace) -> str:
    parts: list[str] = []
    if args.prompt:
        parts.append(args.prompt.strip())
    if args.task_file:
        if args.task_file == "-":
            parts.append(sys.stdin.read().strip())
        else:
            with open(args.task_file, "r", encoding="utf-8") as fh:
                parts.append(fh.read().strip())
    return "\n\n".join(p for p in parts if p)


def _norm_path_str(p: Path) -> str:
    s = os.path.normcase(str(p))
    if sys.platform == "darwin":
        s = s.lower()
    return s.rstrip(os.sep) or os.sep


def _is_within_dir(child: Path, parent: Path) -> bool:
    c = _norm_path_str(child)
    p = _norm_path_str(parent)
    if c == p:
        return True
    prefix = p if p == os.sep else p + os.sep
    return c.startswith(prefix)


_DESIGN_TOKEN_PARENTS = frozenset({"designsystem", "design", "theme", "themes", "style", "styles"})
_DESIGN_TOKEN_STEMS = frozenset({
    "token", "tokens", "themetoken", "themetokens",
    "colortoken", "colortokens", "uitoken", "uitokens",
})
_DESIGN_TOKEN_SUFFIXES = frozenset({
    ".swift", ".ts", ".tsx", ".js", ".jsx", ".css", ".scss", ".less",
    ".json", ".kt", ".dart", ".xml",
})
_BULK_CATALOG_EXTS = frozenset({
    ".xcstrings", ".strings", ".stringsdict", ".pbxproj", ".storyboard",
    ".xib", ".svg", ".json", ".yaml", ".yml", ".lock", ".map",
})


def _is_design_token_source_file(resolved: Path) -> bool:
    name_low = resolved.name.lower()
    if re.fullmatch(r"design[-_]?tokens?\.[^.]+", name_low):
        return True
    stem_norm = re.sub(r"[-_]", "", resolved.stem.lower())
    if stem_norm not in _DESIGN_TOKEN_STEMS:
        return False
    if resolved.suffix.lower() not in _DESIGN_TOKEN_SUFFIXES:
        return False
    return any(re.sub(r"[-_]", "", part.lower()) in _DESIGN_TOKEN_PARENTS for part in resolved.parts[:-1])


def _is_sensitive_path_local(resolved: Path) -> bool:
    if _task_bus is not None:
        try:
            if _task_bus._is_sensitive_attachment_path(resolved):
                return True
        except Exception:
            pass
    home = Path.home()
    for rel in _SENSITIVE_HOME_DIRS:
        try:
            if _is_within_dir(resolved, (home / rel).resolve()):
                return True
        except OSError:
            pass
    name_low = resolved.name.lower()
    if (
        name_low == ".env"
        or name_low.startswith(".env.")
        or name_low in {".mcp_secret", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "web_fallback_cookies.json"}
        or name_low.startswith(("id_rsa.", "id_ed25519."))
        or resolved.suffix.lower() in _SENSITIVE_EXTS
    ):
        return True
    # 设计令牌文件（如 DesignTokens.swift、DesignSystem/Tokens.swift）是 UI 样式表，不是凭据
    if _is_design_token_source_file(resolved):
        scrubbed = re.sub(r"(?:design[-_]?)?tokens?", "", name_low)
    else:
        scrubbed = name_low
    return any(tok in scrubbed for tok in _SENSITIVE_NAME_TOKENS)


def _allowed_roots(base_cwd: Path) -> list[Path]:
    roots: list[Path] = [base_cwd.resolve()]
    tmp_cands = [Path(tempfile.gettempdir())]
    if sys.platform == "darwin":
        tmp_cands.extend([Path("/tmp"), Path("/private/tmp"), Path("/var/folders"), Path("/private/var/folders")])
    for cand in tmp_cands:
        try:
            res = cand.resolve()
            if res not in roots:
                roots.append(res)
        except OSError:
            pass
    return roots


def _validate_attachments_local(raw_paths: list[str], cwd: Path) -> list[str]:
    if not raw_paths:
        return []
    if _task_bus is not None:
        return _task_bus.validate_attachment_paths(raw_paths, cwd)

    if len(raw_paths) > 6:
        raise ValueError(f"Too many attachments (max 6, got {len(raw_paths)}).")
    roots = _allowed_roots(cwd)
    validated: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        p = Path(os.path.expanduser(str(raw).strip()))
        if not p.is_absolute():
            p = cwd / p
        resolved = p.resolve()
        if not resolved.is_file():
            raise ValueError(f"Attachment not found: {raw}")
        if resolved.suffix.lower() not in _ALLOWED_ATTACHMENT_EXTS:
            raise ValueError(f"Unsupported attachment extension: {resolved.name}")
        if _is_sensitive_path_local(resolved):
            raise ValueError(f"Refusing sensitive attachment: {resolved.name}")
        if not any(_is_within_dir(resolved, r) for r in roots):
            raise ValueError(f"Attachment outside allowed workspace/temp roots: {resolved}")
        if resolved.stat().st_size > 20 * 1024 * 1024:
            raise ValueError(f"Attachment exceeds 20 MiB limit: {resolved.name}")
        key = _norm_path_str(resolved)
        if key not in seen:
            seen.add(key)
            validated.append(str(resolved))
    return validated


def _validate_context_files(raw_paths: list[str], cwd: Path) -> list[Path]:
    if not raw_paths:
        return []
    if len(raw_paths) > MAX_CONTEXT_FILES:
        raise ValueError(f"Too many --context-file arguments (max {MAX_CONTEXT_FILES}, got {len(raw_paths)}).")
    roots = _allowed_roots(cwd)
    out: list[Path] = []
    seen: set[str] = set()
    for raw in raw_paths:
        p = Path(os.path.expanduser(str(raw).strip()))
        if not p.is_absolute():
            p = cwd / p
        resolved = p.resolve()
        if not resolved.is_file():
            raise ValueError(f"Context file not found: {raw}")
        if _is_sensitive_path_local(resolved):
            raise ValueError(f"Refusing sensitive context file: {resolved.name}")
        if not any(_is_within_dir(resolved, r) for r in roots):
            raise ValueError(f"Context file outside allowed workspace/temp roots: {resolved}")
        key = _norm_path_str(resolved)
        if key not in seen:
            seen.add(key)
            out.append(resolved)
    return out


# 最近一次测试命令的完整输出（提示词里只放末尾 12K 字）：复审方可用 test_log 工具搜全文
_LAST_TEST_FULL_OUTPUT = ""
MAX_TEST_FULL_OUTPUT_CHARS = 8 * 1024 * 1024


def _remember_test_output(text: str) -> None:
    global _LAST_TEST_FULL_OUTPUT
    _LAST_TEST_FULL_OUTPUT = text[-MAX_TEST_FULL_OUTPUT_CHARS:]


def _run_local_test_cmd(test_cmd: str, cwd: Path, timeout_sec: float) -> tuple[bool | None, int | None, str]:
    cmd = str(test_cmd or "").strip()
    _remember_test_output("")  # 不让上一次的日志冒充这一次
    if not cmd:
        return None, None, ""
    # iOS 整套测试常要 5 到 15 分钟：跟随 --timeout，最长 1 小时（以前封顶 5 分钟，会把正常的测试误杀成失败）
    effective_timeout = max(5.0, min(float(timeout_sec), 3600.0))
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=effective_timeout,
        )
        combined = ""
        if proc.stdout:
            combined += proc.stdout
        if proc.stderr:
            if combined and not combined.endswith("\n"):
                combined += "\n"
            combined += "[stderr]\n" + proc.stderr
        _remember_test_output(combined)
        if len(combined) > MAX_TEST_OUTPUT_CHARS:
            combined = "...[truncated head]...\n" + combined[-MAX_TEST_OUTPUT_CHARS:]
        return proc.returncode == 0, proc.returncode, combined.strip()
    except subprocess.TimeoutExpired as exc:
        out = ""
        if exc.stdout:
            out += exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout)
        if exc.stderr:
            err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr)
            out += ("\n[stderr]\n" if out else "[stderr]\n") + err
        _remember_test_output(out)
        if len(out) > MAX_TEST_OUTPUT_CHARS:
            out = "...[truncated head]...\n" + out[-MAX_TEST_OUTPUT_CHARS:]
        msg = f"Command timed out after {int(effective_timeout)}s.\n{out}".strip()
        return False, -1, msg
    except OSError as exc:
        return False, -1, f"Failed to execute test command: {exc}"


def _run_git_text(cwd: Path, git_args: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-C", str(cwd), *git_args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout
    except Exception:
        return 1, ""


def _is_probably_binary(raw: bytes) -> bool:
    return b"\x00" in raw[:4096]


def _truncate_utf8_bytes(text: str, max_bytes: int, suffix: str = "\n...[prompt truncated to fit budget]...") -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) >= max_bytes:
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    keep = max_bytes - len(suffix_bytes)
    return raw[:keep].decode("utf-8", errors="ignore").rstrip() + suffix


def _extract_diff_symbols(diff_out: str, changed_rel_paths: list[str], max_symbols: int = 24) -> list[str]:
    symbols: list[str] = []
    seen: set[str] = set()

    def _add(sym: str) -> None:
        s = sym.strip()
        if len(s) < 4 or s.startswith("-") or s.lower() in _SYMBOL_STOPWORDS:
            return
        if s not in seen and len(symbols) < max_symbols:
            seen.add(s)
            symbols.append(s)

    for line in (diff_out or "").splitlines():
        if line.startswith(("+++", "---")):
            continue
        m = _DIFF_DECL_RE.match(line)
        if m:
            _add(m.group(1))
            continue
        mh = _DIFF_HUNK_DECL_RE.match(line)
        if mh:
            _add(mh.group(1))

    for rel in changed_rel_paths:
        stem = Path(rel).stem
        if stem.lower() in _GENERIC_FILE_STEMS:
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]{3,63}$", stem):
            _add(stem)

    return symbols


def _should_skip_auto_context_rel(rel: str) -> bool:
    p = Path(rel)
    name_low = p.name.lower()
    if name_low in _AUTO_CONTEXT_SKIP_NAMES:
        return True
    if any(name_low.endswith(suf) for suf in _AUTO_CONTEXT_SKIP_SUFFIXES):
        return True
    for part in p.parts[:-1]:
        if part.lower() in _AUTO_CONTEXT_SKIP_DIRS:
            return True
    return False


def _collect_auto_context_files(
    cwd: Path,
    diff_out: str,
    changed_rel_paths: list[str],
    explicit_context_files: list[Path],
    max_files: int,
    *,
    repo_root: Path | None = None,
) -> list[tuple[Path, str, list[str]]]:
    capped_max = max(0, min(int(max_files), MAX_AUTO_CONTEXT_FILES_CAP))
    if capped_max <= 0:
        return []
    symbols = _extract_diff_symbols(diff_out, changed_rel_paths)
    if not symbols:
        return []

    cwd_resolved = cwd.resolve()
    root_resolved = (repo_root or cwd).resolve()
    excluded_keys: set[str] = set()
    changed_parents: set[str] = set()
    changed_top_dirs: set[str] = set()

    for rel in changed_rel_paths:
        try:
            changed_abs = (root_resolved / rel).resolve()
            excluded_keys.add(_norm_path_str(changed_abs))
            try:
                rel_for_proximity = changed_abs.relative_to(cwd_resolved)
            except ValueError:
                rel_for_proximity = Path(rel)
        except OSError:
            rel_for_proximity = Path(rel)
        changed_parents.add(str(rel_for_proximity.parent))
        if len(rel_for_proximity.parts) > 1:
            changed_top_dirs.add(rel_for_proximity.parts[0])

    for cf in explicit_context_files:
        try:
            excluded_keys.add(_norm_path_str(cf.resolve()))
        except OSError:
            pass

    hits: dict[str, list[str]] = {}
    resolved_map: dict[str, Path] = {}

    for sym in symbols:
        rc, out = _run_git_text(cwd, ["grep", "-l", "-F", "--", sym], timeout=4.0)
        if rc != 0 or not out.strip():
            continue
        for raw_rel in out.splitlines():
            rel = raw_rel.strip()
            if not rel or _should_skip_auto_context_rel(rel):
                continue
            cand_raw = cwd / rel
            try:
                if cand_raw.is_symlink():
                    continue
                cand = cand_raw.resolve()
            except OSError:
                continue
            if not cand.is_file() or not _is_within_dir(cand, cwd_resolved):
                continue
            if _is_sensitive_path_local(cand):
                continue
            norm_key = _norm_path_str(cand)
            if norm_key in excluded_keys:
                continue
            resolved_map[rel] = cand
            sym_list = hits.setdefault(rel, [])
            if sym not in sym_list:
                sym_list.append(sym)

    if not hits:
        return []

    def _rank_key(item: tuple[str, list[str]]) -> tuple[int, int, int, str]:
        rel, syms = item
        rp = Path(rel)
        proximity = 0
        if str(rp.parent) in changed_parents:
            proximity = 2
        elif len(rp.parts) > 1 and rp.parts[0] in changed_top_dirs:
            proximity = 1
        return (-len(syms), -proximity, len(rel), rel)

    ranked = sorted(hits.items(), key=_rank_key)
    out_files: list[tuple[Path, str, list[str]]] = []
    for rel, syms in ranked[:capped_max]:
        out_files.append((resolved_map[rel], rel, syms))
    return out_files


def _capture_ios_simulator(
    *,
    cwd: Path,
    device: str = "booted",
    bundle_id: str = "",
    launch_args: list[str] | None = None,
    wait_seconds: float = 2.5,
    save_path: str = "",
) -> tuple[str, bool]:
    """Optionally launch an iOS app with args on Simulator, wait, and capture a PNG screenshot."""
    dev = str(device or "booted").strip()
    if not _SIM_DEVICE_RE.match(dev):
        raise ValueError(f"Invalid --sim-device value (expected 'booted' or simulator UDID): {dev}")

    bid = str(bundle_id or "").strip()
    if bid and not _SIM_BUNDLE_ID_RE.match(bid):
        raise ValueError(f"Invalid --sim-bundle-id value: {bid}")

    args_list = [str(a) for a in (launch_args or [])]
    for a in args_list:
        if "\x00" in a:
            raise ValueError("Invalid NUL byte in --sim-launch-arg.")

    wait_f = float(wait_seconds)
    if not math.isfinite(wait_f) or wait_f < 0.0:
        raise ValueError(f"Invalid --sim-wait value (expected finite number >= 0): {wait_seconds}")
    clamped_wait = min(30.0, wait_f)

    is_temp = False
    if save_path and str(save_path).strip():
        raw_save = Path(os.path.expanduser(str(save_path).strip()))
        if not raw_save.is_absolute():
            raw_save = cwd / raw_save
        if raw_save.suffix.lower() != ".png":
            raise ValueError(f"--sim-save must end with .png, got: {raw_save.name}")
        if raw_save.is_symlink():
            raise ValueError(f"Refusing symlink --sim-save target: {raw_save.name}")
        parent_resolved = raw_save.parent.resolve()
        target_path = parent_resolved / raw_save.name
        if target_path.is_symlink():
            raise ValueError(f"Refusing symlink --sim-save target: {target_path.name}")
        if target_path.exists() and target_path.is_dir():
            raise ValueError(f"--sim-save target is a directory: {target_path}")
        roots = _allowed_roots(cwd)
        if _is_sensitive_path_local(target_path):
            raise ValueError(f"Refusing sensitive --sim-save path: {target_path.name}")
        if not any(_is_within_dir(target_path, r) for r in roots):
            raise ValueError(f"--sim-save outside allowed workspace/temp roots: {target_path}")
        if target_path.exists():
            resolved_existing = target_path.resolve()
            if _is_sensitive_path_local(resolved_existing):
                raise ValueError(f"Refusing sensitive --sim-save path: {resolved_existing.name}")
            if not any(_is_within_dir(resolved_existing, r) for r in roots):
                raise ValueError(f"--sim-save outside allowed workspace/temp roots: {resolved_existing}")
        parent_resolved.mkdir(parents=True, exist_ok=True)
        out_path = target_path
    else:
        tmp = tempfile.NamedTemporaryFile(prefix="delegate_sim_", suffix=".png", delete=False)
        out_path = Path(tmp.name)
        tmp.close()
        is_temp = True

    def _cleanup_temp() -> None:
        if is_temp:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass

    try:
        if bid:
            launch_cmd = ["xcrun", "simctl", "launch", "--terminate-running-process", dev, bid, *args_list]
            try:
                proc_launch = subprocess.run(
                    launch_cmd,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=30.0,
                )
            except FileNotFoundError as exc:
                raise RuntimeError("xcrun not found; iOS Simulator capture requires macOS Xcode command line tools.") from exc
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"xcrun simctl launch timed out after 30s for bundle '{bid}'.") from exc
            if proc_launch.returncode != 0:
                detail = (proc_launch.stderr or proc_launch.stdout or "").strip()[:400]
                raise RuntimeError(f"xcrun simctl launch failed (rc={proc_launch.returncode}): {detail}")
            if clamped_wait > 0:
                time.sleep(clamped_wait)

        shot_cmd = ["xcrun", "simctl", "io", dev, "screenshot", str(out_path)]
        try:
            proc_shot = subprocess.run(
                shot_cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30.0,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("xcrun not found; iOS Simulator capture requires macOS Xcode command line tools.") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("xcrun simctl io screenshot timed out after 30s.") from exc

        if proc_shot.returncode != 0:
            detail = (proc_shot.stderr or proc_shot.stdout or "").strip()[:400]
            raise RuntimeError(f"xcrun simctl io screenshot failed (rc={proc_shot.returncode}): {detail}")
        if not out_path.is_file() or out_path.stat().st_size == 0:
            raise RuntimeError(f"xcrun simctl io screenshot produced an empty or missing file: {out_path}")

        return str(out_path.resolve()), is_temp
    except Exception:
        _cleanup_temp()
        raise


_SHOT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


def _parse_sim_shot(spec: str) -> tuple[str, str, list[str]]:
    """'map-dark@dark: -a b' -> ('map-dark', 'dark', ['-a', 'b'])."""
    import shlex

    head, _, tail = str(spec or "").partition(":")
    name, _, appearance = head.strip().partition("@")
    name = name.strip()
    appearance = appearance.strip().lower()
    if not _SHOT_NAME_RE.match(name):
        raise ValueError(f"Invalid --sim-shot name (letters, digits, . _ - only): {name!r}")
    if appearance not in ("", "light", "dark"):
        raise ValueError(f"--sim-shot appearance must be light or dark, got: {appearance!r}")
    try:
        extra = shlex.split(tail)
    except ValueError as exc:
        raise ValueError(f"Invalid --sim-shot launch args for {name}: {exc}") from exc
    return name, appearance, extra


def _capture_sim_shots(
    *,
    cwd: Path,
    device: str,
    bundle_id: str,
    common_args: list[str],
    shots: list[str],
    wait_seconds: float,
    save_dir: str,
) -> tuple[list[str], list[str]]:
    """Capture several screens one after another; returns (png paths, temp paths to clean up).

    Appearance changes are restored afterwards so the Simulator is left as found.
    """
    dev = str(device or "").strip()
    if dev == "booted" or not _SIM_DEVICE_RE.match(dev):
        raise ValueError("--sim-shot needs an explicit --sim-device UDID (never 'booted')")
    if not str(bundle_id or "").strip():
        raise ValueError("--sim-shot needs --sim-bundle-id (each shot relaunches the app with its own arguments)")
    parsed = [_parse_sim_shot(x) for x in shots]
    names = [p[0] for p in parsed]
    if len(set(names)) != len(names):
        raise ValueError("--sim-shot names must be unique")
    original = ""
    if any(p[1] for p in parsed):
        try:
            cur = subprocess.run(["xcrun", "simctl", "ui", dev, "appearance"], capture_output=True, text=True, timeout=20)
            original = cur.stdout.strip().lower() if cur.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            original = ""
    paths: list[str] = []
    temps: list[str] = []
    current = original
    ok = False
    try:
        for name, appearance, extra in parsed:
            if appearance and appearance != current:
                sw = subprocess.run(
                    ["xcrun", "simctl", "ui", dev, "appearance", appearance], capture_output=True, text=True, timeout=20
                )
                if sw.returncode != 0:
                    raise RuntimeError(f"Could not switch Simulator to {appearance}: {(sw.stderr or '').strip()[:200]}")
                current = appearance
            save_path = ""
            if save_dir and str(save_dir).strip():
                save_path = str(Path(os.path.expanduser(str(save_dir).strip())) / f"{name}.png")
            png, is_temp = _capture_ios_simulator(
                cwd=cwd,
                device=dev,
                bundle_id=bundle_id,
                launch_args=[*common_args, *extra],
                wait_seconds=wait_seconds,
                save_path=save_path,
            )
            paths.append(png)
            if is_temp:
                temps.append(png)
        ok = True
    finally:
        if original in ("light", "dark") and current != original:
            try:
                subprocess.run(["xcrun", "simctl", "ui", dev, "appearance", original], capture_output=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                pass
        if not ok:
            # 中途失败：已经截好的临时图在这里删，调用方拿不到它们的路径
            for tmp_png in temps:
                try:
                    Path(tmp_png).unlink(missing_ok=True)
                except OSError:
                    pass
    return paths, temps


def _collect_git_and_file_context(
    cwd: Path,
    context_files: list[Path],
    *,
    auto_context: bool = True,
    max_auto_context: int = MAX_AUTO_CONTEXT_FILES_DEFAULT,
    extra_secrets: list[tuple[str, str]] | None = None,
    base_rev: str = "",
    pathspecs: list[str] | None = None,
) -> str:
    sections: list[str] = []
    rc, inside = _run_git_text(cwd, ["rev-parse", "--is-inside-work-tree"])
    changed_rel_paths: list[str] = []
    diff_out_raw = ""
    cwd_resolved = cwd.resolve()

    if rc == 0 and inside.strip() == "true":
        rc_top, top_out = _run_git_text(cwd, ["rev-parse", "--show-toplevel"])
        repo_root = Path(top_out.strip()).resolve() if (rc_top == 0 and top_out.strip()) else cwd_resolved

        _, status_out = _run_git_text(cwd, ["status", "--short"])
        if status_out.strip():
            redacted_status = _redact_text(status_out.strip(), extra_secrets)
            sections.append(f"### git status --short\n```text\n{redacted_status[:8000]}\n```")
        else:
            sections.append("### git status --short\n(working tree clean)")

        rc_head, _ = _run_git_text(cwd, ["rev-parse", "--verify", "HEAD"])
        base_ok = False
        if base_rev and not base_rev.startswith("-"):   # 不让基准被当成 git 选项
            rc_base, _ = _run_git_text(cwd, ["rev-parse", "--verify", f"{base_rev}^{{commit}}"])
            base_ok = rc_base == 0
        if base_rev and not base_ok:
            sections.append(f"### --base\n(ignored: `{base_rev}` is not a commit in this repository)")
        if base_ok:
            # 审已提交的改动：对比基准提交到当前工作区（含未提交部分）
            spec = ["--", *pathspecs] if pathspecs else []
            _, diff_out_raw = _run_git_text(cwd, ["diff", base_rev, *spec])
            _, names = _run_git_text(cwd, ["diff", "--name-only", "--diff-filter=d", base_rev, *spec])
            for rel in names.splitlines():
                rel = rel.strip()
                if rel and rel not in changed_rel_paths:
                    changed_rel_paths.append(rel)
        elif rc_head == 0:
            _, diff_out_raw = _run_git_text(cwd, ["diff", "HEAD", *(["--", *pathspecs] if pathspecs else [])])
        else:
            _, diff_unstaged = _run_git_text(cwd, ["diff"])
            _, diff_staged = _run_git_text(cwd, ["diff", "--cached"])
            diff_out_raw = (diff_unstaged + "\n" + diff_staged).strip()

        if diff_out_raw.strip():
            diff_redacted = _redact_text(diff_out_raw.strip(), extra_secrets)
            if len(diff_redacted) > MAX_DIFF_CHARS:
                headers = []
                for m in re.finditer(
                    r'(?m)^diff --git (?:"a/[^"\n]+"|a/[^\n]+?) (?:"b/([^"\n]+)"|b/([^\n]+))$',
                    diff_redacted,
                ):
                    rel_h = (m.group(1) or m.group(2) or "").strip()
                    if rel_h:
                        headers.append((m.start(), rel_h))
                cut_idx = max((i for i, (pos, _) in enumerate(headers) if pos < MAX_DIFF_CHARS), default=-1)
                omitted_diff_paths: list[str] = []
                if cut_idx >= 0:
                    for _, rel_h in headers[cut_idx:]:
                        if rel_h not in omitted_diff_paths:
                            omitted_diff_paths.append(rel_h)
                suffix = "\n...[git diff truncated"
                if omitted_diff_paths:
                    shown = ", ".join(omitted_diff_paths[:40])
                    extra = f", +{len(omitted_diff_paths) - 40} more" if len(omitted_diff_paths) > 40 else ""
                    suffix += f"; use diff/read tool for incomplete or omitted files: {shown}{extra}"
                suffix += "]..."
                diff_redacted = diff_redacted[:MAX_DIFF_CHARS] + suffix
            title = f"git diff {base_rev}" if base_ok else "git diff"
            sections.append(f"### {title}\n```diff\n{diff_redacted}\n```")

        # -uall：新建文件夹里的新文件逐个列出，否则只给一个文件夹名，新文件整份看不到
        _, porcelain = _run_git_text(
            cwd, ["status", "--porcelain", "--untracked-files=all", *(["--", *pathspecs] if pathspecs else [])]
        )
        for line in porcelain.splitlines():
            if len(line) < 4:
                continue
            code = line[:2]
            if "D" in code:
                continue
            rel = line[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if rel.startswith('"') and rel.endswith('"'):
                rel = rel[1:-1]
            if rel and rel not in changed_rel_paths:
                changed_rel_paths.append(rel)

        def _full_source_sort_key(rel_path: str) -> tuple[int, int, str]:
            low = rel_path.lower()
            is_bulk = 1 if (Path(low).suffix in _BULK_CATALOG_EXTS or low.endswith((".min.js", ".min.css"))) else 0
            try:
                fsize = (repo_root / rel_path).stat().st_size
            except OSError:
                fsize = 1 << 30
            return (is_bulk, fsize, rel_path)

        # Include full source of changed/untracked text files within budget; small code files come before huge catalogs
        budget = MAX_CHANGED_FILES_BUDGET_CHARS
        included_files: list[str] = []
        not_included: list[str] = []  # 没整份放进来的改动文件：明确告诉复审方，让它按需用工具去读或看
        for rel in sorted(changed_rel_paths, key=_full_source_sort_key):
            cand_raw = repo_root / rel
            if cand_raw.is_symlink():
                continue
            cand = cand_raw.resolve()
            if not cand.is_file() or not _is_within_dir(cand, cwd_resolved):
                continue
            if _is_sensitive_path_local(cand):
                continue
            try:
                size = cand.stat().st_size
                with cand.open("rb") as fh:
                    # 大文件或预算已满只读开头 4K 判断是不是二进制，不把整个文件读进内存
                    raw = fh.read(4096 if (size > 128 * 1024 or budget <= 0) else size + 1)
            except OSError:
                continue
            if _is_probably_binary(raw):
                not_included.append(f"{rel} (binary; use view if it is an image/PDF)")
                continue
            if budget <= 0:
                not_included.append(f"{rel} (over the context budget; use read)")
                continue
            if size > 128 * 1024:
                not_included.append(f"{rel} (large file, {size // 1024} KiB; use read with line ranges)")
                continue
            text = _redact_text(raw.decode("utf-8", errors="replace"), extra_secrets)
            if len(text) > budget:
                text = text[:budget] + "\n...[file truncated; use read for the rest]..."
                not_included.append(f"{rel} (truncated; use read for the rest)")
            budget -= len(text)
            longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
            fence = "`" * max(3, longest + 1)
            included_files.append(f"#### {rel}\n{fence}\n{text}\n{fence}")
        if included_files:
            sections.append("### Changed Files (Full Source Within Budget)\n" + "\n\n".join(included_files))
        if not_included:
            sections.append(
                "### Changed Files Not Shown In Full\n" + "\n".join(f"- {x}" for x in not_included[:200])
            )

        if auto_context:
            if max_auto_context > 0:
                auto_matches = _collect_auto_context_files(
                    cwd=cwd,
                    diff_out=diff_out_raw,
                    changed_rel_paths=changed_rel_paths,
                    explicit_context_files=context_files,
                    max_files=max_auto_context,
                    repo_root=repo_root,
                )
                auto_budget = MAX_AUTO_CONTEXT_BUDGET_CHARS
                auto_blocks: list[str] = []
                for cand_path, rel_path, matched_syms in auto_matches:
                    if auto_budget <= 0:
                        break
                    try:
                        raw = cand_path.read_bytes()
                    except OSError:
                        continue
                    if len(raw) > 128 * 1024 or _is_probably_binary(raw):
                        continue
                    decoded = _redact_text(raw.decode("utf-8", errors="replace"), extra_secrets)
                    slice_limit = min(MAX_AUTO_CONTEXT_FILE_BYTES, auto_budget)
                    txt = decoded[:slice_limit]
                    if len(decoded) > slice_limit:
                        txt += "\n...[auto-context file truncated]..."
                    auto_budget -= len(txt)
                    sym_tag = ", ".join(matched_syms[:5])
                    auto_blocks.append(f"#### {rel_path} (references: {sym_tag})\n```\n{txt}\n```")
                if auto_blocks:
                    sections.append(
                        "### Auto-Discovered Cross-File Callers & References\n" + "\n\n".join(auto_blocks)
                    )

            rc_tree, ls_out = _run_git_text(cwd, ["ls-files"], timeout=5.0)
            if rc_tree == 0 and ls_out.strip():
                tree_paths: list[str] = []
                all_lines = [p_line.strip() for p_line in ls_out.splitlines() if p_line.strip()]
                for p_str in all_lines:
                    cand_p = cwd / p_str
                    try:
                        cand_resolved = cand_p.resolve()
                    except OSError:
                        cand_resolved = cand_p
                    if _is_sensitive_path_local(cand_p) or _is_sensitive_path_local(cand_resolved):
                        continue
                    tree_paths.append(p_str)
                    if len(tree_paths) >= MAX_REPO_TREE_PATHS:
                        break
                if tree_paths:
                    total_tracked = len(all_lines)
                    suffix = f"\n...({total_tracked - len(tree_paths)} more files)" if total_tracked > len(tree_paths) else ""
                    sections.append(
                        f"### Repository File Tree (git ls-files)\n```text\n"
                        + "\n".join(tree_paths)
                        + suffix
                        + "\n```"
                    )
    else:
        sections.append("### git status\n(not a git repository)")

    if context_files:
        ctx_blocks: list[str] = []
        for cf in context_files:
            try:
                raw = cf.read_bytes()
                if _is_probably_binary(raw):
                    continue
                decoded = _redact_text(raw.decode("utf-8", errors="replace"), extra_secrets)
                txt = decoded[:MAX_CONTEXT_FILE_BYTES]
                if len(decoded) > MAX_CONTEXT_FILE_BYTES:
                    txt += "\n...[context file truncated]..."
                try:
                    display_name = str(cf.relative_to(cwd_resolved))
                except ValueError:
                    display_name = cf.name
                ctx_blocks.append(f"#### {display_name}\n```\n{txt}\n```")
            except OSError:
                continue
        if ctx_blocks:
            sections.append("### Explicit Context Files\n" + "\n\n".join(ctx_blocks))

    return "\n\n".join(sections)


def _fit_report_to_budget(report: dict[str, Any], max_bytes: int = MAX_REPORT_BYTES) -> dict[str, Any]:
    """Ensure structured report fits strictly within max_bytes of UTF-8 JSON."""

    def _encode_len(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if _encode_len(report) <= max_bytes:
        return report

    trimmed = dict(report)
    for key in ("minors", "artifacts", "next_actions", "mediums", "blockers"):
        items = list(trimmed.get(key) or [])
        min_keep = 1 if (key == "blockers" and items) else 0
        while len(items) > min_keep and _encode_len(trimmed) > max_bytes:
            items.pop()
            trimmed[key] = items
        if key == "blockers" and len(items) == 1 and _encode_len(trimmed) > max_bytes:
            b0 = str(items[0])
            while len(b0) > 40 and _encode_len(trimmed) > max_bytes:
                next_len = min(len(b0) - 1, max(40, int(len(b0) * 0.7)))
                b0 = b0[:next_len].rstrip() + "..."
                if len(b0) >= len(items[0]):
                    b0 = items[0][: max(1, len(items[0]) - 4)] + "..."
                items[0] = b0
                trimmed[key] = items
                if len(b0) <= 43:
                    break
        if _encode_len(trimmed) <= max_bytes:
            return trimmed

    summary = str(trimmed.get("summary") or "")
    while len(summary) > 40 and _encode_len(trimmed) > max_bytes:
        next_len = min(len(summary) - 4, max(40, int(len(summary) * 0.75)))
        if next_len <= 40:
            trimmed["summary"] = summary[:40].rstrip() + "..."
            break
        summary = summary[:next_len].rstrip() + "..."
        trimmed["summary"] = summary

    return trimmed


def _normalize_ai_studio_report(
    raw_obj: dict[str, Any],
    *,
    has_test_cmd: bool,
    local_tests_passed: bool | None,
    test_cmd: str,
    extra_secrets: list[tuple[str, str]],
) -> dict[str, Any]:
    status = str(raw_obj.get("status") or "failed").strip().lower()
    if status not in ("passed", "failed", "needs_human"):
        status = "failed"

    def _norm_list(val: Any) -> list[str]:
        if isinstance(val, str):
            val = [val] if val.strip() else []
        if not isinstance(val, list):
            return []
        out: list[str] = []
        for item in val[:15]:
            s = _redact_text(str(item or "").strip(), extra_secrets)
            if s:
                out.append(s)
        return out

    blockers = _norm_list(raw_obj.get("blockers"))
    mediums = _norm_list(raw_obj.get("mediums"))
    minors = _norm_list(raw_obj.get("minors"))
    next_actions = _norm_list(raw_obj.get("next_actions"))
    artifacts = _norm_list(raw_obj.get("artifacts"))
    summary = _redact_text(str(raw_obj.get("summary") or "").strip(), extra_secrets) or "Review completed."

    if has_test_cmd:
        tests_passed = bool(local_tests_passed)
        if not tests_passed:
            status = "failed"
            if not blockers:
                redacted_cmd = _redact_text(test_cmd, extra_secrets)
                blockers.append(f"Local test command failed: {redacted_cmd}")
    else:
        raw_tp = raw_obj.get("tests_passed")
        tests_passed = raw_tp if isinstance(raw_tp, bool) else None

    if blockers and status == "passed":
        status = "failed"

    report = {
        "status": status,
        "summary": summary,
        "tests_passed": tests_passed,
        "blockers": blockers,
        "mediums": mediums,
        "minors": minors,
        "next_actions": next_actions,
        "artifacts": artifacts,
    }
    return _fit_report_to_budget(report, MAX_REPORT_BYTES)


def _extract_ai_studio_text(resp_json: dict[str, Any]) -> str:
    candidates = resp_json.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    text_chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        if isinstance(part.get("text"), str) and part["text"]:
            text_chunks.append(part["text"])
    return "\n".join(text_chunks).strip()


def _build_thinking_config(model: str, thinking: str) -> dict[str, Any]:
    m = model.lower()
    if m.startswith(("gemini-2.5", "gemini-2.0")):
        budget_map = {"low": 1024, "medium": 4096, "high": 8192, "xhigh": 16384}
        return {"thinkingBudget": budget_map.get(thinking, 8192)}
    return {"thinkingLevel": thinking.upper()}


def _run_ai_studio(
    *,
    args: argparse.Namespace,
    prompt_text: str,
    cwd: Path,
    validated_attachments: list[str],
    context_files: list[Path],
    api_key: str,
    model: str,
    opener: urllib.request.OpenerDirector,
    extra_secrets: list[tuple[str, str]],
) -> tuple[int, dict[str, Any]]:
    # Encode/size-check attachments BEFORE running --test-cmd so oversized payloads fall back immediately
    parts: list[dict[str, Any]] = []
    total_inline_bytes = 0
    for att_str in validated_attachments:
        att_path = Path(att_str)
        ext = att_path.suffix.lower()
        if ext in _BINARY_MIME_MAP:
            try:
                raw_bytes = att_path.read_bytes()
            except OSError as exc:
                raise AiStudioFallbackError("attachment_read_failed", str(exc))
            total_inline_bytes += len(raw_bytes)
            if total_inline_bytes > MAX_AI_STUDIO_INLINE_BYTES:
                raise AiStudioFallbackError(
                    "payload_too_large",
                    "Attachments exceed AI Studio inline payload budget; falling back to Gemini Web CDP.",
                )
            parts.append(
                {
                    "inlineData": {
                        "mimeType": _BINARY_MIME_MAP[ext],
                        "data": base64.b64encode(raw_bytes).decode("ascii"),
                    }
                }
            )
        else:
            try:
                txt = att_path.read_text(encoding="utf-8", errors="replace")[:64000]
            except OSError as exc:
                raise AiStudioFallbackError("attachment_read_failed", str(exc))
            parts.append({"text": f"### Attached file: {att_path.name}\n```\n{_redact_text(txt, extra_secrets)}\n```"})

    local_tests_passed: bool | None = None
    test_exit_code: int | None = None
    test_output = ""
    if args.test_cmd:
        cached = getattr(args, "_test_result", None)
        if cached is not None:
            # 「只回 JSON」重试沿用第一次的测试结果，不再把整套测试跑第二遍
            local_tests_passed, test_exit_code, test_output = cached
        else:
            local_tests_passed, test_exit_code, test_output = _run_local_test_cmd(
                args.test_cmd, cwd, float(args.timeout)
            )
            args._test_result = (local_tests_passed, test_exit_code, test_output)

    git_context = _collect_git_and_file_context(
        cwd,
        context_files,
        auto_context=bool(getattr(args, "auto_context", True)),
        max_auto_context=int(getattr(args, "max_auto_context", MAX_AUTO_CONTEXT_FILES_DEFAULT)),
        extra_secrets=extra_secrets,
        base_rev=str(getattr(args, "base", "") or "").strip(),
        pathspecs=[str(x) for x in (getattr(args, "path", None) or []) if str(x).strip()],
    )

    redacted_prompt = _redact_text(prompt_text, extra_secrets)
    redacted_test_cmd = _redact_text(args.test_cmd, extra_secrets)

    test_section = ""
    if args.test_cmd:
        redacted_test_out = _redact_text(test_output, extra_secrets)
        test_section = (
            f"## Local Test Execution\n"
            f"- Command: `{redacted_test_cmd}`\n"
            f"- Exit code: {test_exit_code} (passed={local_tests_passed})\n"
            f"```text\n{redacted_test_out or '(no output)'}\n```"
        )

    rules_text, rule_labels = _rules_section(cwd, extra_secrets, not getattr(args, "no_rules", False))
    user_prompt = (
        f"# Delegated Task ({args.mode})\n"
        f"- Working directory: `{cwd}`\n"
        f"- Task instructions:\n{redacted_prompt or '(none provided)'}\n\n"
        f"{test_section}\n\n"
        f"{rules_text}\n"
        f"## Repository Context\n{_redact_text(git_context, extra_secrets)}\n"
    ).strip()
    parts.insert(0, {"text": user_prompt})

    system_instruction = (
        "You are an independent, strict senior software engineer performing code review, test verification, "
        "and/or visual acceptance. Note: you do NOT have local MCP file tools in this mode; rely strictly on "
        "the provided test output, git diff, full changed files, context files, and attached images/PDFs. "
        "Never fabricate test results or file paths. Cite exact file:line for every blocker/medium/minor. "
        "Return ONLY valid JSON matching the schema and keep the total report concise (<= 8 KiB)."
    )

    request_body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "thinkingConfig": _build_thinking_config(model, args.thinking),
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "status": {"type": "STRING", "enum": ["passed", "failed", "needs_human"]},
                    "summary": {"type": "STRING"},
                    "tests_passed": {"type": "BOOLEAN"},
                    "blockers": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "mediums": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "minors": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "next_actions": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "artifacts": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["status", "summary", "blockers", "mediums", "minors", "next_actions", "artifacts"],
            },
        },
    }

    url = f"{AI_STUDIO_BASE_URL}/{urllib.parse.quote(model, safe='')}:generateContent"
    try:
        http_status, resp_json = _http_json(
            opener,
            "POST",
            url,
            origin="",
            payload=request_body,
            timeout=max(30.0, min(float(args.timeout), 300.0)),
            extra_headers={"x-goog-api-key": api_key},
        )
    except urllib.error.URLError as exc:
        raise AiStudioFallbackError("ai_studio_network_error", f"AI Studio network error: {exc.reason}")
    except TimeoutError:
        raise AiStudioFallbackError("ai_studio_timeout", "AI Studio request timed out.")
    except Exception as exc:
        raise AiStudioFallbackError("ai_studio_request_error", _redact_text(str(exc), extra_secrets))

    if http_status != 200:
        err_msg = ""
        if isinstance(resp_json.get("error"), dict):
            err_msg = str(resp_json["error"].get("message") or "")
        else:
            err_msg = str(resp_json.get("message") or resp_json.get("error") or "")
        redacted_msg = _redact_text(err_msg or f"AI Studio returned HTTP {http_status}", extra_secrets)
        if http_status in (402, 403, 429, 500, 502, 503, 504):
            raise AiStudioFallbackError(
                f"ai_studio_http_{http_status}",
                redacted_msg,
                http_status=http_status,
            )
        raise AiStudioFatalError(
            f"ai_studio_http_{http_status}",
            redacted_msg,
            http_status=http_status,
        )

    raw_text = _extract_ai_studio_text(resp_json)
    if not raw_text:
        raise AiStudioFallbackError("ai_studio_empty_response", "AI Studio returned empty candidate content.")

    cleaned_text = raw_text.strip()
    if cleaned_text.startswith("```"):
        cleaned_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned_text, flags=re.DOTALL).strip()

    try:
        parsed_report = json.loads(cleaned_text)
    except json.JSONDecodeError as exc:
        raise AiStudioFallbackError("ai_studio_invalid_json", f"AI Studio returned non-JSON output: {exc}")

    if not isinstance(parsed_report, dict):
        raise AiStudioFallbackError("ai_studio_invalid_schema", "AI Studio JSON output is not an object.")

    normalized = _normalize_ai_studio_report(
        parsed_report,
        has_test_cmd=bool(args.test_cmd),
        local_tests_passed=local_tests_passed,
        test_cmd=args.test_cmd,
        extra_secrets=extra_secrets,
    )
    state = normalized["status"]
    out = {
        "ok": state == "passed",
        "backend": "ai-studio",
        "model": model,
        "thinking": args.thinking,
        "state": state,
        **normalized,
    }
    if rule_labels:
        out["rules"] = rule_labels
    if state == "needs_human":
        return EXIT_NEEDS_HUMAN, out
    return (EXIT_PASSED if state == "passed" else EXIT_FAILED), out


_JSON_VALUE_START_RE = re.compile(
    r'(?:"|\{|\[|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?(?=\s*(?:[,}\]]|$))|(?:true|false|null)(?=\s*(?:[,}\]]|$)))'
)
_JSON_KEY_COLON_RE = re.compile(r'"(?:\\.|[^"\\])*"\s*:')
_ROOT_CONTINUATION_RE = re.compile(r'"\s*(?:,\s*"(?:\\.|[^"\\])*"\s*:|\})')


def _is_outer_container_close(
    text: str,
    pos: int,
    top: str,
    containers: list[str],
    *,
    allow_later_object_line: bool = False,
) -> bool:
    """Check whether `top` (`}` or `]`) at `pos` looks like a real outer JSON container close."""
    n = len(text)
    k = pos + 1
    while k < n and text[k] in " \t\r\n":
        k += 1
    if len(containers) == 1:
        if (
            k >= n
            or text.startswith("```", k)
            or text.find(top, pos + 1) == -1
            or bool(re.match(r'\{\s*"', text[k:]))
        ):
            return True
        if allow_later_object_line:
            later_m = re.search(r'\n\s*\{\s*"', text[k:])
            if later_m is not None:
                between = text[k : k + later_m.start()]
                if not _ROOT_CONTINUATION_RE.search(between):
                    return True
        return False
    parent = containers[-2]
    if k >= n or text.find(top, pos + 1) == -1 or text[k] == parent:
        return True
    if text[k] == ",":
        m_idx = k + 1
        while m_idx < n and text[m_idx] in " \t\r\n":
            m_idx += 1
        if parent == "}":
            return m_idx >= n or text[m_idx] == "}" or bool(_JSON_KEY_COLON_RE.match(text, m_idx))
        return (
            m_idx >= n
            or text[m_idx] == "]"
            or (bool(_JSON_VALUE_START_RE.match(text, m_idx)) and not _JSON_KEY_COLON_RE.match(text, m_idx))
        )
    return False


def _comma_reaches_outer_close(text: str, start: int, top: str, containers: list[str]) -> bool:
    """When inner_open > 0 at a comma, check if scanning forward reaches an outer container close."""
    open_ch = "{" if top == "}" else "["
    n = len(text)

    def _scan(respect_quotes: bool) -> bool | None:
        bal = 0
        in_q = False
        p = start
        while p < n:
            c = text[p]
            if respect_quotes:
                if in_q:
                    if c == "\\" and p + 1 < n:
                        p += 2
                        continue
                    if c == '"':
                        in_q = False
                    p += 1
                    continue
                if c == '"':
                    in_q = True
                    p += 1
                    continue
            if c == open_ch:
                bal += 1
            elif c == top:
                if bal == 0:
                    return _is_outer_container_close(text, p, top, containers, allow_later_object_line=False)
                bal -= 1
            p += 1
        return None

    res = _scan(True)
    if res is not None:
        return res
    fallback = _scan(False)
    return bool(fallback)


def _escape_inner_quotes(text: str) -> str:
    """Escape double quotes that a model left raw inside a JSON string value, e.g. `uses "o01-x" here`.

    Tracks JSON container context (object key/value vs array element) and unbalanced inner braces/brackets
    so embedded code like `${x:-"'"}"`, embedded JSON snippets, or prose like `", the ...` does not
    prematurely close a string or corrupt multi-object boundaries.
    """
    out: list[str] = []
    in_string = False
    containers: list[str] = []
    expect_key: list[bool] = []
    str_brace_depth = 0
    str_bracket_depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if not in_string:
            out.append(ch)
            if ch == '"' and containers:
                in_string = True
                str_brace_depth = 0
                str_bracket_depth = 0
            elif ch == "{":
                containers.append("}")
                expect_key.append(True)
            elif ch == "[":
                containers.append("]")
                expect_key.append(False)
            elif ch == ":" and containers and containers[-1] == "}":
                expect_key[-1] = False
            elif ch == "," and containers and containers[-1] == "}":
                expect_key[-1] = True
            elif ch in "}]" and containers and containers[-1] == ch:
                containers.pop()
                expect_key.pop()
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == '"':
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            top = containers[-1] if containers else ""
            in_key = bool(expect_key and top == "}" and expect_key[-1])
            closes = False
            if j >= n:
                closes = True
            elif in_key:
                if text[j] == ":":
                    k = j + 1
                    while k < n and text[k] in " \t\r\n":
                        k += 1
                    closes = k >= n or bool(_JSON_VALUE_START_RE.match(text, k))
            elif top and text[j] == top:
                inner_open = str_brace_depth if top == "}" else str_bracket_depth
                closes = _is_outer_container_close(
                    text, j, top, containers, allow_later_object_line=(inner_open == 0)
                )
            elif text[j] == ",":
                k = j + 1
                while k < n and text[k] in " \t\r\n":
                    k += 1
                if top == "}":
                    syntax_ok = k >= n or text[k] == "}" or bool(_JSON_KEY_COLON_RE.match(text, k))
                else:
                    syntax_ok = (
                        k >= n
                        or text[k] == "]"
                        or (
                            bool(_JSON_VALUE_START_RE.match(text, k))
                            and not _JSON_KEY_COLON_RE.match(text, k)
                        )
                    )
                if syntax_ok:
                    inner_open = str_brace_depth if top == "}" else str_bracket_depth
                    if inner_open == 0 or not top or k >= n:
                        closes = True
                    else:
                        closes = _comma_reaches_outer_close(text, k, top, containers)
            if closes:
                in_string = False
                out.append(ch)
            else:
                out.append('\\"')
            i += 1
            continue
        if ch == "{":
            str_brace_depth += 1
        elif ch == "}" and str_brace_depth > 0:
            str_brace_depth -= 1
        elif ch == "[":
            str_bracket_depth += 1
        elif ch == "]" and str_bracket_depth > 0:
            str_bracket_depth -= 1
        if ch in "\n\r\t":
            out.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[ch])
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _escape_inner_quotes_from_object(text: str) -> str:
    """Only repair quotes from the first `{"` on: quotes in prose before the report must not flip string state."""
    m = re.search(r'\{\s*"', text)
    if not m:
        return text
    return text[: m.start()] + _escape_inner_quotes(text[m.start():])


def _extract_json_object_from_text(raw_text: str, *, save_debug: bool = True) -> dict[str, Any]:
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        raise AiStudioFallbackError("ai_studio_empty_response", "AI Studio returned empty content.")
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fallback: scan every "{" and let the decoder find a complete object. Web UI text often carries
    # thinking notes or prose with braces before the report, so a greedy regex is not enough.
    decoder = json.JSONDecoder()
    best: dict[str, Any] | None = None
    # Models often write Swift/regex text such as `\.dismiss` inside strings: escape stray backslashes
    escaped = re.sub(r'\\(["\\/bfnrtu])|\\', lambda m: m.group(0) if m.group(1) else "\\\\", cleaned)
    candidates = (
        cleaned,
        escaped,
        re.sub(r",\s*([}\]])", r"\1", escaped),
        _escape_inner_quotes_from_object(re.sub(r",\s*([}\]])", r"\1", escaped)),
    )
    for candidate in candidates[1:]:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    for cand_idx, candidate in enumerate(candidates):
        truncated_root = False
        for m in re.finditer(r"\{", candidate):
            try:
                parsed, end = decoder.raw_decode(candidate, m.start())
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and (
                "status" in parsed or "summary" in parsed or "blockers" in parsed or isinstance(parsed.get("requests"), list)
            ):
                if cand_idx < len(candidates) - 1:
                    next_brace = candidate.find("{", end)
                    tail = candidate[end:] if next_brace == -1 else candidate[end:next_brace]
                    if _ROOT_CONTINUATION_RE.search(tail):
                        truncated_root = True
                        break
                return parsed
            if isinstance(parsed, dict) and best is None:
                best = parsed
        if truncated_root:
            continue
    if best is not None:
        return best
    raw_path = ""
    if save_debug:
        try:
            debug_dir = Path.home() / ".gemini-local-mcp" / "debug"
            debug_dir.mkdir(parents=True, exist_ok=True)
            raw_file = debug_dir / f"aistudio-raw-{int(time.time() * 1000)}.txt"
            raw_file.write_text(cleaned, encoding="utf-8")
            raw_path = str(raw_file)
        except OSError:
            pass
    raise AiStudioFallbackError(
        "ai_studio_invalid_json",
        f"AI Studio returned non-JSON output ({len(cleaned)} chars){'; raw saved to ' + raw_path if raw_path else ''}.",
    )


_AISTUDIO_WEB_ROUTE_MAX_PROMPT_BYTES = 512 * 1024


def _replay_prompt(base_prompt: str, transcript: list[str]) -> str:
    """Keep all collected text; an oversized replacement request fails explicitly, never drops older evidence."""
    stop = '\n\nThe tool session ended. Using everything above, give the final report JSON now (it must contain "status").'
    return f"{base_prompt}\n\n# What you already read\n" + "\n\n".join(transcript) + stop


def _positive_finite_timeout(raw: str | float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number")
    return value


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _local_policy_home() -> Path:
    # On POSIX use the account's home, not a caller-supplied HOME override.
    # Same-UID agents and their owner are not separate security principals.
    if os.name == "posix":
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".gemini-local-mcp"
    return Path.home() / ".gemini-local-mcp"


def _round_policy_path() -> Path:
    return _local_policy_home() / "review-round-limit.json"


def _round_audit_path() -> Path:
    return _local_policy_home() / "delegate-round-audit.jsonl"


def _read_manual_round_limit() -> int | None:
    """Read separate local configuration; absent/null means evidence-driven."""
    path = _round_policy_path()
    fd: int | None = None
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("expected a regular file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > 4096:
            raise ValueError("expected a small regular file")
        if os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077):
            raise ValueError("expected private current-account file permissions")
        data = json.loads(os.read(fd, 4097), object_pairs_hook=_unique_json_object)
        if not isinstance(data, dict) or set(data) != {"round_limit"}:
            raise ValueError("expected only round_limit")
        value = data["round_limit"]
        if value is None:
            return None
        if type(value) is not int or not 0 <= value <= MAX_EXPLICIT_EXPLORE_ROUNDS:
            raise ValueError("expected null or integer 0–8")
        return value
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        # Malformed manual config must not silently start an unlimited review.
        raise AiStudioFallbackError(
            "delegate_round_policy_invalid",
            "Invalid local review-round-limit.json; remove it for evidence-driven review or set a private "
            "regular JSON file containing only round_limit (null or integer 0–8).",
        ) from exc
    finally:
        if fd is not None:
            os.close(fd)


def _resolve_explore_policy(args: argparse.Namespace) -> dict[str, Any]:
    """The deprecated agent CLI flag is accepted and logged, but cannot impose a cap."""
    requested = getattr(args, "explore_rounds", None)
    if getattr(args, "_json_only_retry", False):
        effective, source = 0, "internal_json_retry"
    elif getattr(args, "mode", "") not in DEFAULT_EXPLORE_MODES:
        effective, source = 0, "mode_default"
    else:
        effective = _read_manual_round_limit()
        source = "manual_config" if effective is not None else "review_default"
    return {
        "requested": requested,
        "effective": effective,
        "source": source,
        "requested_ignored": requested is not None,
    }


def _explore_round_limit(args: argparse.Namespace) -> int | None:
    """Compatibility helper: only the separate local setting can impose a review cap."""
    return _resolve_explore_policy(args)["effective"]


def _append_round_audit(run_id: str, mode: str, event: str, policy: dict[str, Any],
                        *, stop_reason: str | None = None, rounds_used: int | None = None) -> None:
    """Metadata-only audit for synchronous and detached CLI attempts; no prompts or paths."""
    fd: int | None = None
    try:
        path = _round_audit_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0), 0o600)
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or (os.name == "posix" and
                (meta.st_uid != os.getuid() or meta.st_mode & 0o077)):
            raise OSError("non-private audit file")
        record = {
            "utc_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "run_id": re.sub(r"[^A-Za-z0-9_-]", "", str(run_id))[:8],
            "mode": mode if mode in VALID_MODES else "",
            "event": event,
            "requested": policy.get("requested"),
            "effective": policy.get("effective"),
            "source": policy.get("source"),
            "requested_ignored": policy.get("requested_ignored"),
            "rounds_used": rounds_used,
            "stop_reason": stop_reason,
            "format_retry_used": bool(policy.get("format_retry_used")),
            "format_retry_effective": policy.get("effective") if policy.get("format_retry_used") else None,
        }
        os.write(fd, (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8"))
    except OSError:
        # Logging trouble must not cancel the review or disclose a pathname.
        print("[delegate round audit] unable to append local policy metadata", file=sys.stderr)
    finally:
        if fd is not None:
            os.close(fd)


def _run_aistudio_attempt(*, args: argparse.Namespace, run_id: str = "", **kwargs: Any) -> tuple[int, dict[str, Any]]:
    """Resolve policy once and persist start/finish around actual CLI attempts."""
    policy: dict[str, Any] = {"requested": getattr(args, "explore_rounds", None), "effective": None,
                              "source": "invalid_manual_config",
                              "requested_ignored": getattr(args, "explore_rounds", None) is not None}
    run_id = re.sub(r"[^A-Za-z0-9_-]", "", str(run_id or "").strip())[:8] or secrets.token_hex(2)
    mode = str(getattr(args, "mode", "") or "")
    try:
        policy = _resolve_explore_policy(args)
    except AiStudioFallbackError:
        _append_round_audit(run_id, mode, "finish", policy, stop_reason="invalid_manual_config")
        raise
    _append_round_audit(run_id, mode, "start", policy)
    if policy["requested_ignored"]:
        print(f"[delegate] legacy --explore-rounds={policy['requested']} ignored; "
              f"effective={policy['effective']} ({policy['source']})", file=sys.stderr)
    try:
        code, out = _run_aistudio_web(args=args, run_id=run_id, round_policy=policy, **kwargs)
    except BaseException as exc:
        # Never persist arbitrary provider error messages or response content.
        reason = ("cancelled" if isinstance(exc, KeyboardInterrupt) else
                  str(exc.reason) if isinstance(exc, AiStudioFallbackError) else "local_error")
        if reason not in {
            "cancelled", "local_error", "delegate_round_policy_invalid", "delegate_invalid_timeout",
            "ai_studio_invalid_json", "ai_studio_empty_response", "aistudio_web_timeout",
            "aistudio_web_connection_failed", "aistudio_web_request_error", "aistudio_web_session_gone",
            "aistudio_web_quota_exceeded", "aistudio_web_media_terms_required", "aistudio_web_ui_not_ready",
            "aistudio_web_account_busy", "aistudio_web_permission_denied", "aistudio_web_generation_failed",
            "aistudio_web_model_not_set", "aistudio_web_tools_not_set", "aistudio_web_prompt_too_large",
        }:
            reason = "remote_error"
        _append_round_audit(run_id, mode, "finish", policy, stop_reason=reason)
        raise
    actual = out.get("explore_policy") or {}
    _append_round_audit(run_id, mode, "finish", {**policy, "format_retry_used": actual.get("format_retry_used", False)},
                        stop_reason=actual.get("stop_reason", "returned_without_policy"),
                        rounds_used=(out.get("explore_rounds") or {}).get("used", 0))
    return code, out


_UNCHECKED_FINAL = (
    'Give the final report JSON now. Include an "unchecked" array for any checks you could not '
    'finish and distinguish those from findings you can substantiate. Do not claim full verification.'
)


def _try_parse(text: str) -> dict[str, Any]:
    try:
        return _extract_json_object_from_text(text)
    except AiStudioFallbackError:
        return {}


def _reported_unchecked(report: dict[str, Any], extra_secrets: list[tuple[str, str]]) -> list[str]:
    raw = report.get("unchecked")
    if isinstance(raw, list):
        items = [
            _redact_text(item[:200], extra_secrets)
            for item in raw[:10] if isinstance(item, str) and item.strip()
        ]
        if raw and not items:
            items.append("Reviewer supplied a non-empty unchecked list.")
        return items
    if raw:
        return [_redact_text(raw[:200], extra_secrets) if isinstance(raw, str)
                else "Reviewer supplied a non-empty unchecked field."]
    return []


def _pending_review_requests(report: dict[str, Any]) -> list[dict[str, Any]] | None:
    # The normal request parser intentionally ignores requests when status exists.
    # For completion checking, a conflicting nonempty request block still means
    # some evidence was not supplied, even if the model also wrote "passed".
    return delegate_explore.extract_requests({k: v for k, v in report.items() if k != "status"})

def _post_aistudio(
    http_opener: urllib.request.OpenerDirector,
    base_url: str,
    origin: str,
    route: str,
    payload: dict[str, Any],
    req_timeout: float,
    secret: str,
    extra_secrets: list[tuple[str, str]],
    *,
    transport_timeout: float | None = None,
) -> dict[str, Any]:
    try:
        http_status, resp_json = _http_json(
            http_opener,
            "POST",
            f"{base_url}{route}",
            origin,
            payload=payload,
            timeout=min(req_timeout + 35.0, transport_timeout) if transport_timeout is not None else req_timeout + 35.0,
            secret=secret,
        )
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise AiStudioFallbackError("aistudio_web_timeout", "AI Studio Web UI request timed out.") from exc
        raise AiStudioFallbackError("aistudio_web_connection_failed", f"Cannot reach local MCP server: {exc.reason}")
    except TimeoutError:
        raise AiStudioFallbackError("aistudio_web_timeout", "AI Studio Web UI request timed out.")
    except Exception as exc:
        raise AiStudioFallbackError("aistudio_web_request_error", _redact_text(str(exc), extra_secrets))

    if http_status != 200 or not resp_json.get("ok"):
        reason = str(resp_json.get("reason") or resp_json.get("error") or f"http_{http_status}")
        err_msg = _redact_text(
            str(resp_json.get("error") or resp_json.get("message") or f"AI Studio Web UI failed ({reason})"),
            extra_secrets,
        )
        attempts = resp_json.get("attempts")
        if attempts:
            err_msg = f"{err_msg} | attempts={json.dumps(attempts, ensure_ascii=False)}"
        raise AiStudioFallbackError(
            f"aistudio_web_{reason}",
            err_msg,
            http_status=http_status,
            needs_human=bool(resp_json.get("needs_human")),
        )
    return resp_json


def _run_aistudio_web(
    *,
    args: argparse.Namespace,
    prompt_text: str,
    cwd: Path,
    validated_attachments: list[str],
    context_files: list[Path],
    model: str,
    http_opener: urllib.request.OpenerDirector,
    secret: str,
    extra_secrets: list[tuple[str, str]],
    run_id: str = "",
    round_policy: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    run_id = re.sub(r"[^A-Za-z0-9_-]", "", str(run_id or "").strip())[:8] or secrets.token_hex(2)
    round_policy = round_policy if round_policy is not None else _resolve_explore_policy(args)
    try:
        _positive_finite_timeout(args.timeout)
    except argparse.ArgumentTypeError as exc:
        raise AiStudioFallbackError("delegate_invalid_timeout", str(exc)) from exc
    host = str(args.host or "127.0.0.1").strip().lower()
    host_port = _format_host_port(host, int(args.port))
    origin = f"http://{host_port}"
    base_url = origin

    local_tests_passed: bool | None = None
    test_exit_code: int | None = None
    test_output = ""
    if args.test_cmd:
        cached = getattr(args, "_test_result", None)
        if cached is not None:
            # 「只回 JSON」重试沿用第一次的测试结果，不再把整套测试跑第二遍
            local_tests_passed, test_exit_code, test_output = cached
        else:
            local_tests_passed, test_exit_code, test_output = _run_local_test_cmd(
                args.test_cmd, cwd, float(args.timeout)
            )
            args._test_result = (local_tests_passed, test_exit_code, test_output)

    git_context = _collect_git_and_file_context(
        cwd,
        context_files,
        auto_context=bool(getattr(args, "auto_context", True)),
        max_auto_context=int(getattr(args, "max_auto_context", MAX_AUTO_CONTEXT_FILES_DEFAULT)),
        extra_secrets=extra_secrets,
        base_rev=str(getattr(args, "base", "") or "").strip(),
        pathspecs=[str(x) for x in (getattr(args, "path", None) or []) if str(x).strip()],
    )
    redacted_prompt = _redact_text(prompt_text, extra_secrets)
    redacted_test_cmd = _redact_text(args.test_cmd, extra_secrets)

    test_section = ""
    if args.test_cmd:
        redacted_test_out = _redact_text(test_output, extra_secrets)
        test_section = (
            f"## Local Test Execution\n"
            f"- Command: `{redacted_test_cmd}`\n"
            f"- Exit code: {test_exit_code} (passed={local_tests_passed})\n"
            f"```text\n{redacted_test_out or '(no output)'}\n```"
        )

    round_limit = round_policy["effective"]
    explore_enabled = round_limit != 0
    sim_bundle = str(getattr(args, "sim_bundle_id", "") or "").strip()
    sim_device = str(getattr(args, "sim_device", "") or "").strip()
    can_screenshot = bool(sim_bundle) and sim_device != "booted" and bool(_SIM_DEVICE_RE.match(sim_device))
    schema_hint = (
        'Final answer: ONLY a single valid JSON object (no markdown prose outside JSON, total <= 8 KiB) with keys:\n'
        '{"status":"passed"|"failed"|"needs_human","summary":"...","tests_passed":true|false,'
        '"blockers":["file:line what is wrong, evidence, fix"],"mediums":["file:line ..."],"minors":["file:line ..."],'
        '"next_actions":["..."],"artifacts":["..."],"unchecked":["checks still unverified"]}'
    )
    explore_section = (
        delegate_explore.protocol_text(round_limit, can_screenshot=can_screenshot, has_test_log=bool(args.test_cmd))
        if explore_enabled
        else ""
    )

    def _compose(with_tools: bool) -> str:
        return (
            "You are an independent, strict senior software engineer performing code review, test verification, "
            "and/or visual acceptance. Rely strictly on the provided test output, git diff, full changed files, "
            "auto-discovered cross-file callers, context files, attached images/PDFs"
            + (", and what you read with the repo tools below" if with_tools else "")
            + ". Never fabricate test results or file paths. "
            "Cite exact file:line for every blocker/medium/minor.\n\n"
            f"{schema_hint}\n\n"
            + (f"{explore_section}\n" if with_tools else "")
            + f"# Delegated Task ({args.mode})\n"
            f"- Working directory: `{cwd}`\n"
            f"- Task instructions:\n{redacted_prompt or '(none provided)'}\n\n"
            f"{test_section}\n\n"
            f"{rules_text}\n"
            f"## Repository Context\n{_redact_text(git_context, extra_secrets)}\n"
        ).strip()

    rules_text, rule_labels = _rules_section(cwd, extra_secrets, not getattr(args, "no_rules", False))
    full_prompt = _truncate_utf8_bytes(_compose(explore_enabled), MAX_AISTUDIO_WEB_PROMPT_BYTES)

    web_model = model
    req_timeout = max(30.0, min(float(args.timeout), 1200.0))
    # 多轮查代码共用一个总时限，不让每轮各拿满 --timeout
    total_budget = max(req_timeout, float(args.timeout))
    deadline = time.monotonic() + total_budget
    # 剩这么多时间就不再查、直接要结论：默认 1500 秒时是 150 秒，时限很短时按比例缩
    low_time = min(150.0, max(30.0, total_budget * 0.2))
    payload = {
        "prompt": full_prompt,
        "mode": str(getattr(args, "mode", "") or ""),
        "run_id": run_id,
        "cwd": str(cwd),
        "attachments": validated_attachments,
        "account_id": args.account,
        "model": web_model,
        "thinking": args.thinking,
        "timeout_seconds": req_timeout,
        "keep_session": explore_enabled,
    }

    def _round_timeout(min_left: float = 30.0) -> tuple[float, float]:
        left_s = deadline - time.monotonic()
        if left_s < min_left:
            raise AiStudioFallbackError("aistudio_web_timeout", "Exploration rounds used up the --timeout budget.")
        return min(req_timeout, left_s), left_s

    def _close(sid: str) -> None:
        try:
            _post_aistudio(http_opener, base_url, origin, "/activity/delegate/aistudio-web/close",
                           {"session_id": sid}, 30.0, secret, extra_secrets)
        except AiStudioFallbackError:
            pass

    resp_json = _post_aistudio(http_opener, base_url, origin, "/activity/delegate/aistudio-web", payload,
                               req_timeout, secret, extra_secrets, transport_timeout=total_budget)
    text = str(resp_json.get("text") or "")
    session_id = str(resp_json.get("session_id") or "")
    # 换过号才记下来：哪个号因为什么失败，排查时不用翻服务端日志
    rotations = [a for a in (resp_json.get("attempts") or []) if isinstance(a, dict) and a.get("status") != "ok"]
    explored: list[str] = []
    transcript: list[str] = []
    rounds_used = 0
    limit_hit = ""
    used_replay = False
    format_retry_used = False
    unchecked: list[str] = []
    seen_evidence: set[bytes] = set()
    stalled_rounds = 0
    images_blocked = False
    shot_temps: list[str] = []
    last_images: list[str] = []

    def _shoot(spec: str, wait: float | None = None) -> str:
        # 复审方中途要的模拟器截图：同一套截图流程，临时图在收尾时删掉
        paths, temps = _capture_sim_shots(
            cwd=cwd,
            device=sim_device,
            bundle_id=sim_bundle,
            common_args=list(getattr(args, "sim_launch_arg", None) or []),
            shots=[spec],
            wait_seconds=wait if wait is not None else float(
                2.5 if getattr(args, "sim_wait", None) is None else args.sim_wait
            ),
            save_dir="",
        )
        shot_temps.extend(temps)
        return paths[0]

    try:
        parsed_report = _try_parse(text)
        first_requests = delegate_explore.extract_requests(parsed_report) if explore_enabled else []
        first_unchecked = _reported_unchecked(parsed_report, extra_secrets)
        # Format-only retry on Turn 1 must preserve explore tools & session when exploration is enabled.
        if "status" not in parsed_report and not first_requests and not first_unchecked:
            if session_id:
                _close(session_id)
                session_id = ""
            try:
                rt, transport = _round_timeout(15.0)
            except AiStudioFallbackError:
                limit_hit = "time"
            else:
                format_retry_used = True
                reminder = _JSON_EXPLORE_RETRY_REMINDER if explore_enabled else _JSON_ONLY_REMINDER
                retry_prompt = _truncate_utf8_bytes(
                    _compose(explore_enabled), MAX_AISTUDIO_WEB_PROMPT_BYTES - len(reminder.encode("utf-8"))
                ) + reminder
                try:
                    resp_json = _post_aistudio(
                        http_opener, base_url, origin, "/activity/delegate/aistudio-web",
                        {**payload, "prompt": retry_prompt, "keep_session": explore_enabled, "timeout_seconds": rt},
                        rt, secret, extra_secrets, transport_timeout=transport,
                    )
                except AiStudioFallbackError as exc:
                    if exc.reason != "aistudio_web_timeout":
                        raise
                    limit_hit = "time"
                    parsed_report = {}
                else:
                    session_id = str(resp_json.get("session_id") or "")
                    rotations.extend(
                        a for a in (resp_json.get("attempts") or []) if isinstance(a, dict) and a.get("status") != "ok"
                    )
                    parsed_report = _try_parse(str(resp_json.get("text") or ""))
        if explore_enabled and not limit_hit:
            tools = delegate_explore.RepoTools(
                cwd,
                is_sensitive=_is_sensitive_path_local,
                redact=lambda t: _redact_text(t, extra_secrets),
                screenshot=_shoot if can_screenshot else None,
                test_log=(lambda: _LAST_TEST_FULL_OUTPUT) if args.test_cmd else None,
                diff_base=str(getattr(args, "base", "") or "").strip(),
            )
            forced = False
            while True:
                requests = delegate_explore.extract_requests(parsed_report)
                if not requests or forced:
                    break
                images: list[str] = []
                results: str | None = None
                round_info = ""
                prior_stall = stalled_rounds
                attachment_delivered = False
                if deadline - time.monotonic() < low_time:
                    limit_hit = "time"
                    reason, round_info = "The time budget is almost up.", "时间将尽"
                elif round_limit is not None and rounds_used >= round_limit:
                    limit_hit = "rounds"
                    reason, round_info = "The requested round limit has been reached.", f"第 {rounds_used}/{round_limit} 轮上限"
                else:
                    results, summary = tools.run(
                        requests, can_start=lambda: deadline - time.monotonic() >= low_time,
                    )
                    images = list(tools.pending_images)
                    explored.extend(summary)
                    rounds_used += 1
                    brief = ", ".join(str(x) for x in summary[:3])[:90]
                    round_count = f"{rounds_used}/{round_limit}" if round_limit is not None else str(rounds_used)
                    round_info = f"第 {round_count} 轮" + (f" · {brief}" if brief else "")
                    fresh = bool((tools.round_evidence | tools.round_image_evidence) - seen_evidence)
                    stalled_rounds = 0 if fresh else prior_stall + 1
                    if deadline - time.monotonic() < low_time:
                        limit_hit = "time"
                        reason = "The time budget is almost up."
                    elif round_limit is None and stalled_rounds >= MAX_NO_PROGRESS_ROUNDS:
                        limit_hit = "no_progress"
                        reason = f"{stalled_rounds} consecutive lookup rounds yielded no new evidence."
                    elif round_limit is not None and rounds_used >= round_limit:
                        tail = "Give the final report JSON now (no more tool rounds)."
                    elif not fresh and round_limit is None:
                        tail = (
                            "There is no fixed total round count, but this round yielded no new evidence. "
                            "Make one targeted request that has not already been answered, or give the final "
                            "report JSON with the checks that remain unverified."
                        )
                    elif round_limit is None:
                        tail = (
                            "There is no fixed number of lookup rounds. Keep investigating genuinely new evidence "
                            "while it is needed and time remains, or give the final report JSON when ready."
                        )
                    else:
                        tail = (
                            f"This review has an explicit limit of {round_limit} lookup round(s); "
                            f"{round_limit - rounds_used} remain. Ask for new evidence or give the final report JSON."
                        )
                    if not limit_hit:
                        followup = f"## Tool results\n{results}\n\n{tail}"
                        transcript.append(f"## Your request\n{json.dumps(requests, ensure_ascii=False)}\n\n{followup}")
                        if images:
                            last_images = images
                if limit_hit:
                    forced = True
                    goal = parsed_report.get("why")
                    if isinstance(goal, str) and goal.strip():
                        unchecked.append(_redact_text(goal.strip()[:240], extra_secrets))
                    if results is None or limit_hit == "no_progress":
                        suffix = " (no new evidence)" if results is not None else " (not run)"
                        unchecked.extend(
                            _redact_text(delegate_explore.describe_request(req), extra_secrets) + suffix for req in requests
                        )
                    unchecked.extend(f"{item} ({why})" for item, why in tools.unfulfilled.items())
                    if not unchecked:
                        unchecked.append("Remaining checks were not fully verified before the time budget ran out.")
                    # If the last tool round was done (but yielded no evidence), still let the reviewer
                    # distinguish previously answered lookups from checks that remain unverified.
                    report_prompt = f"{reason} {_UNCHECKED_FINAL}"
                    if results is not None:
                        report_prompt = f"## Tool results\n{results}\n\n{report_prompt}"
                    round_info += " · 只收已核实结论"
                    followup = report_prompt
                    if deadline - time.monotonic() < 15.0:
                        parsed_report = {}
                        break
                try:
                    if not session_id:
                        raise AiStudioFallbackError("aistudio_web_session_gone", "no session")
                    # 只要结论的一轮很快：剩 15 秒也发，别让整次复审白跑
                    rt, transport = _round_timeout(15.0 if forced else 30.0)
                    fu_payload = {"session_id": session_id, "mode": str(getattr(args, "mode", "") or ""),
                                  "run_id": run_id, "round_info": round_info,
                                  "prompt": followup, "timeout_seconds": rt,
                                  "cwd": str(cwd), "attachments": images}
                    try:
                        resp_json = _post_aistudio(
                            http_opener, base_url, origin, "/activity/delegate/aistudio-web/followup",
                            fu_payload, rt, secret, extra_secrets, transport_timeout=transport,
                        )
                        attachment_delivered = bool(images)
                    except AiStudioFallbackError as img_exc:
                        if not images or img_exc.reason != "aistudio_web_media_terms_required":
                            raise
                        # 这个号还没确认过传图条款：同一个对话不带图接着问，并告诉复审方图没送到
                        images_blocked = True
                        last_images = []
                        # Locally captured bytes are not evidence when the provider refuses the upload.
                        stalled_rounds = 0 if tools.round_evidence - seen_evidence else prior_stall + 1
                        for label in tools.round_image_labels:
                            tools.unfulfilled[label] = "image not delivered"
                        notice = "The requested images were not delivered; state which visual checks remain unverified."
                        if not forced and round_limit is None and stalled_rounds >= MAX_NO_PROGRESS_ROUNDS:
                            forced = True
                            limit_hit = "no_progress"
                            followup = (
                                f"## Tool results\n{results or ''}\n\n{notice}\n"
                                f"{stalled_rounds} consecutive lookup rounds yielded no new evidence. {_UNCHECKED_FINAL}"
                            )
                            round_info += " · 只收已核实结论"
                        else:
                            followup += f"\n\n{notice}"
                        rt, transport = _round_timeout(15.0 if forced else 30.0)
                        resp_json = _post_aistudio(
                            http_opener, base_url, origin, "/activity/delegate/aistudio-web/followup",
                            {**fu_payload, "attachments": [], "timeout_seconds": rt,
                             "round_info": round_info, "prompt": followup},
                            rt, secret, extra_secrets, transport_timeout=transport,
                        )
                except AiStudioFallbackError as exc:
                    if forced and limit_hit:
                        # Stopping is terminal even if the closing reply is lost or malformed.
                        # Do not open a fresh chat and silently discard the incomplete review.
                        parsed_report = {}
                        break
                    if exc.reason == "aistudio_web_timeout":
                        limit_hit = "time"
                        unchecked.extend(
                            _redact_text(delegate_explore.describe_request(req), extra_secrets)
                            + " (follow-up timed out; delivery and verdict unconfirmed)" for req in requests
                        )
                        parsed_report = {}
                        break
                    # 对话页丢了或这轮出错：关掉旧对话放开号，新开一个对话把原任务和已经查到的结果一次带上，要最终结论
                    if session_id and exc.reason != "aistudio_web_session_gone":
                        _close(session_id)
                    session_id = ""
                    try:
                        rt, transport = _round_timeout()
                    except AiStudioFallbackError:
                        limit_hit = "time"
                        unchecked.extend(
                            _redact_text(delegate_explore.describe_request(req), extra_secrets)
                            + " (the session ended before delivery was confirmed)" for req in requests
                        )
                        parsed_report = {}
                        break
                    replay_attachments = (list(validated_attachments) + last_images)[:6]
                    replay_prompt = _replay_prompt(_compose(False), transcript)
                    try:
                        if len(replay_prompt.encode("utf-8")) > _AISTUDIO_WEB_ROUTE_MAX_PROMPT_BYTES:
                            raise AiStudioFallbackError(
                                "aistudio_web_prompt_too_large", "Complete evidence replay exceeds the existing 512 KiB request limit."
                            )
                        resp_json = _post_aistudio(
                            http_opener, base_url, origin, "/activity/delegate/aistudio-web",
                            {**payload, "prompt": replay_prompt, "keep_session": False,
                             "timeout_seconds": rt, "attachments": replay_attachments},
                            rt, secret, extra_secrets, transport_timeout=transport,
                        )
                    except AiStudioFallbackError as replay_error:
                        if replay_error.reason == "aistudio_web_timeout":
                            limit_hit = "time"
                            unchecked.append("The replacement session timed out before a final verdict.")
                        elif replay_error.reason == "aistudio_web_prompt_too_large":
                            limit_hit = "replay_too_large"
                            unchecked.append("Full evidence could not be replayed within the existing 512 KiB request limit.")
                        else:
                            raise
                        unchecked.extend(
                            _redact_text(delegate_explore.describe_request(req), extra_secrets)
                            + " (review unconfirmed)" for req in requests
                        )
                        parsed_report = {}
                        break
                    rotations.extend(
                        a for a in (resp_json.get("attempts") or []) if isinstance(a, dict) and a.get("status") != "ok"
                    )
                    forced = True
                    used_replay = True
                if results is not None:
                    seen_evidence.update(tools.round_evidence)
                    if attachment_delivered:
                        seen_evidence.update(tools.round_image_evidence)
                        for label in tools.round_image_labels:
                            tools.unfulfilled.pop(label, None)
                parsed_report = _try_parse(str(resp_json.get("text") or ""))
            # A model may omit/clear its own unchecked list despite failed local
            # lookups or rejected images. Keep unresolved tool evidence until
            # an actual successful retry clears the corresponding identity.
            unchecked.extend(_redact_text(f"{item} ({why})", extra_secrets)
                             for item, why in tools.unfulfilled.items())
            if limit_hit and "status" not in parsed_report:
                parsed_report = {"status": "failed", "summary": "Review stopped before a final verdict was returned."}
        pending_requests = _pending_review_requests(parsed_report)
        reported_unchecked = _reported_unchecked(parsed_report, extra_secrets)
        valid_final = "status" in parsed_report and not pending_requests
        if not valid_final:
            limit_hit = limit_hit or "invalid_final"
            unchecked.extend(reported_unchecked)
            unchecked.append("Reviewer did not return a confirmed final report; remaining review is unverified.")
            for request in pending_requests or []:
                unchecked.append(_redact_text(delegate_explore.describe_request(request), extra_secrets) + " (not run)")
            parsed_report = {"status": "failed", "summary": "Review stopped before a confirmed final verdict was returned."}
    finally:
        if session_id:
            _close(session_id)
        for tmp_png in shot_temps:
            try:
                Path(tmp_png).unlink(missing_ok=True)
            except OSError:
                pass
    normalized = _normalize_ai_studio_report(
        parsed_report,
        has_test_cmd=bool(args.test_cmd),
        local_tests_passed=local_tests_passed,
        test_cmd=args.test_cmd,
        extra_secrets=extra_secrets,
    )
    model_unchecked = _reported_unchecked(parsed_report, extra_secrets)
    incomplete = bool(limit_hit or model_unchecked or unchecked)
    if incomplete and normalized["status"] == "passed":
        normalized["status"] = "failed"
        normalized["summary"] = "Review incomplete. " + normalized["summary"]
    state = normalized["status"]
    out = {
        "ok": state == "passed",
        "backend": "aistudio-web",
        "account_id": str(resp_json.get("account_id") or args.account or ""),
        "model": str(resp_json.get("model") or web_model),
        "thinking": str(resp_json.get("thinking") or args.thinking),
        "state": state,
        **normalized,
    }
    if explored:
        out["explored"] = explored[:64]
    if explore_enabled:
        out["explore_rounds"] = {"used": rounds_used, "planned": round_limit, "max": round_limit}
    if limit_hit:
        stop_reason = limit_hit
    elif model_unchecked:
        stop_reason = "model_reported_unchecked"
    elif unchecked:
        stop_reason = "unfulfilled_evidence"
    elif format_retry_used and rounds_used == 0:
        stop_reason = "format_retry_final"
    elif used_replay:
        stop_reason = "session_replay_final"
    elif round_limit == 0:
        stop_reason = "single_shot_final"
    elif round_limit is not None and rounds_used >= round_limit:
        stop_reason = "final_report_at_manual_limit"
    else:
        stop_reason = "final_report"
    out["explore_policy"] = {**round_policy, "stop_reason": stop_reason,
                             "format_retry_used": format_retry_used,
                             "format_retry_effective": round_policy.get("effective") if format_retry_used else None}
    if images_blocked:
        out["images_blocked"] = True
        out["next_actions"] = list(out.get("next_actions") or []) + [
            "Some requested images were not delivered: this AI Studio account has not acknowledged the media upload terms."
        ]
    if incomplete:
        out["review_complete"] = False
        out["unchecked"] = list(dict.fromkeys(item for item in model_unchecked + unchecked if item))[:18]
        if not limit_hit:
            out["next_actions"] = list(out.get("next_actions") or []) + [
                "Verify the remaining unchecked items; this review is not complete."
            ]
    if limit_hit:
        out["explore_limit_hit"] = limit_hit
        hint = {
            "time": "Review stopped at the time budget; continue unchecked items with --timeout or split by --path.",
            "rounds": "Review reached the configured local exploration limit; continue unchecked items with --path or ask the owner to adjust the manual setting.",
            "no_progress": "No new evidence in two consecutive rounds; review the unchecked items or continue with a narrower --path.",
            "replay_too_large": "Complete evidence exceeds the replacement request size; split the review by --path, then verify the unchecked items.",
            "invalid_final": "The reviewer did not return a valid final report; re-review the unchecked items rather than treating this run as passed.",
        }[limit_hit]
        out["next_actions"] = list(out.get("next_actions") or []) + [hint]
    if rotations:
        out["rotations"] = rotations[:6]
    if rule_labels:
        out["rules"] = rule_labels
    if state == "needs_human":
        return EXIT_NEEDS_HUMAN, out
    return (EXIT_PASSED if state == "passed" else EXIT_FAILED), out


_JSON_ONLY_REMINDER = (
    "\n\nFORMAT REMINDER: your previous answer could not be parsed. Reply with exactly one JSON object and "
    "nothing else. Inside string values never use raw double quotes; use single quotes or 「」 instead."
)
_JSON_EXPLORE_RETRY_REMINDER = (
    "\n\nFORMAT REMINDER: your previous answer could not be parsed. Reply with exactly one JSON object and "
    "nothing else — either a tool-lookup object (`{\"requests\": [...]}`) if you need to inspect omitted or "
    "truncated files, or the final report JSON object (`{\"status\": ...}`). Inside string values never use "
    "raw double quotes; use single quotes or 「」 instead."
)


def _is_quota_exhausted(exc: "AiStudioFallbackError") -> bool:
    """True when every AI Studio account is unusable for this job: out of free quota, (for a job with images)
    still waiting for its media-upload terms, refused by AI Studio with "permission denied", failing with a generic "Failed to generate content"
    (generation_failed), without the
    target model today, or with Google Search grounding still on after MCP_AISTUDIO_GROUNDING=0 asked to turn it off.
    Then the free Gemini Web tier takes over."""
    m = re.search(r"attempts=(\[.*\])", exc.message or "")
    attempts = None
    if m:
        try:
            attempts = json.loads(m.group(1))
        except json.JSONDecodeError:
            attempts = None
    if not isinstance(attempts, list):
        return "quota" in exc.reason
    # 每个号看它最后一条记录（跳过的也算）：今天额度满了、或要传图而它还没确认传图条款，才算用不上；
    # 时间不够没轮到（budget_exhausted）、忙、超时都是偶发，不降级
    last: dict[str, str] = {}
    for a in attempts:
        if isinstance(a, dict):
            last[str(a.get("account_id") or "")] = str(a.get("reason") or "")
    if not last:
        return "quota" in exc.reason
    # 三个号同时报「权限遭拒」多半是 AI Studio 那边出状况（实测生成近 3 分钟后整批 403），等不来，换免费的 Gemini 网页
    # 目标模型选不上、或页面改版拨不掉搜索开关，也算这个号用不上
    unusable = ("media_terms_required", "permission_denied", "generation_failed", "model_not_set", "tools_not_set")
    return all("quota" in r or r in unusable for r in last.values())


def _gemini_web_lock_model_for_args(args: argparse.Namespace) -> str:
    thinking = str(getattr(args, "thinking", "") or "").strip().lower()
    raw_model = str(getattr(args, "model", "") or "").strip().lower()
    base = "Carbon" if "carbon" in raw_model else "Neon"
    lvl = {"high": "高", "xhigh": "高", "medium": "中", "low": "低"}.get(thinking, "")
    if "hydrogen" in raw_model:
        return "Hydrogen"
    return f"{base} {lvl}" if lvl else ""


def _run_gemini_web(
    *,
    args: argparse.Namespace,
    prompt_text: str,
    cwd: str,
    attachments: list[str],
    context_files: list[Path] | None = None,
    http_opener: urllib.request.OpenerDirector,
    secret: str,
    fallback_reason: str = "",
    run_id: str = "",
) -> tuple[int, dict[str, Any]]:
    run_id = re.sub(r"[^A-Za-z0-9_-]", "", str(run_id or "").strip())[:8] or secrets.token_hex(2)
    host = str(args.host or "127.0.0.1").strip().lower()
    host_port = _format_host_port(host, int(args.port))
    origin = f"http://{host_port}"
    base_url = origin
    timeout_sec = max(5.0, float(args.timeout))
    poll_wait = max(1.0, min(60.0, float(args.poll_wait)))
    if getattr(args, "_test_prerun", False):
        passed, code, tail = args._test_result
        raw_log_path = str(getattr(args, "test_output_file", "") or "").strip()
        log_note = (
            f" Full test log file (inspect directly with local MCP tools if needed): `{Path(os.path.expanduser(raw_log_path)).resolve()}`."
            if raw_log_path
            else ""
        )
        prompt_text += (
            f"\n\nThe tests were already run locally: `{args.test_cmd}` exited {code} (passed={passed}).{log_note} "
            f"Tail of the log:\n```text\n{tail[-6000:]}\n```"
        )
    if context_files:
        prompt_text += (
            "\n\nExplicit context/reference files (read directly with local MCP tools as needed):\n"
            + "\n".join(f"- {p}" for p in context_files)
        )
    rule_labels: list[str] = []
    if not getattr(args, "no_rules", False):
        # Gemini 网页版能用 MCP 自己读文件：告诉它先读哪几份规则
        found_rules = _collect_rule_files(Path(cwd))
        rule_labels = [label for label, _p in found_rules]
        rule_paths = [str(p) for _label, p in found_rules]
        if rule_paths:
            prompt_text = (
                prompt_text
                + "\n\nBefore reviewing, read these rule files with the local MCP tools and judge the change against them "
                "(project rules win over global ones; ignore rules about how the assistant talks to the user):\n"
                + "\n".join(f"- {p}" for p in rule_paths)
            )

    create_payload: dict[str, Any] = {
        "mode": args.mode,
        "run_id": run_id,
        "prompt": prompt_text,
        "cwd": cwd,
        "test_cmd": "" if getattr(args, "_test_prerun", False) else args.test_cmd,
        "attachments": attachments,
        "mention": args.mention,
        "account_id": args.account,
        "dispatch": not bool(args.no_cdp),
    }
    lock_model = _gemini_web_lock_model_for_args(args)
    if lock_model:
        create_payload["lock_model"] = lock_model

    def _with_meta(obj: dict[str, Any]) -> dict[str, Any]:
        enriched = {"backend": "gemini-web", **obj}
        if fallback_reason:
            enriched["fallback_reason"] = fallback_reason
        if rule_labels:
            enriched["rules"] = rule_labels
        return enriched

    try:
        status_code, resp = _http_json(
            http_opener,
            "POST",
            f"{base_url}/activity/delegate/tasks",
            origin,
            payload=create_payload,
            timeout=100.0 if create_payload["dispatch"] else 15.0,
            secret=secret,
        )
    except urllib.error.URLError as exc:
        return EXIT_ERROR, _with_meta(
            {
                "ok": False,
                "error": "connection_failed",
                "message": f"Cannot reach local MCP server at {base_url}: {exc.reason}",
            }
        )
    except Exception as exc:
        return EXIT_ERROR, _with_meta({"ok": False, "error": "dispatch_error", "message": str(exc)})

    task = resp.get("task") if isinstance(resp.get("task"), dict) else {}
    task_id = str(task.get("task_id") or "")

    if resp.get("needs_human") or task.get("state") == "needs_human":
        return EXIT_NEEDS_HUMAN, _with_meta(
            {
                "ok": False,
                "task_id": task_id,
                "state": "needs_human",
                "needs_human": True,
                "message": resp.get("message")
                or task.get("cancel_reason")
                or "Gemini Web requires human sign-in or verification.",
            }
        )

    if status_code not in (200, 201) or not resp.get("ok") or not task_id:
        return EXIT_ERROR, _with_meta(
            {
                "ok": False,
                "task_id": task_id,
                "http_status": status_code,
                "error": resp.get("error") or "create_task_failed",
                "message": resp.get("message") or "Failed to create or dispatch delegated task.",
            }
        )

    interrupted = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)
    except ValueError:
        prev_sigint = None
        prev_sigterm = None

    deadline = time.monotonic() + timeout_sec
    poll_url_base = f"{base_url}/activity/delegate/tasks/{urllib.parse.quote(task_id, safe='')}"

    try:
        while True:
            if interrupted:
                _cancel_task_best_effort(http_opener, base_url, origin, task_id, "cancelled by signal", secret=secret)
                return EXIT_ERROR, _with_meta(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "cancelled",
                        "error": "interrupted",
                        "message": "Delegated task cancelled due to interrupt signal.",
                    }
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _cancel_task_best_effort(
                    http_opener, base_url, origin, task_id, f"timed out after {int(timeout_sec)}s", secret=secret
                )
                return EXIT_ERROR, _with_meta(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "cancelled",
                        "error": "timeout",
                        "message": f"Delegated task timed out after {int(timeout_sec)}s.",
                    }
                )

            wait_this = max(0.5, min(poll_wait, remaining))
            try:
                poll_code, poll_resp = _http_json(
                    http_opener,
                    "GET",
                    f"{poll_url_base}?wait={wait_this:.1f}",
                    origin,
                    timeout=wait_this + 15.0,
                    secret=secret,
                )
            except urllib.error.URLError as exc:
                return EXIT_ERROR, _with_meta(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "error": "poll_connection_failed",
                        "message": f"Lost connection to local MCP server: {exc.reason}",
                    }
                )

            if poll_code != 200 or not isinstance(poll_resp.get("task"), dict):
                return EXIT_ERROR, _with_meta(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "http_status": poll_code,
                        "error": poll_resp.get("error") or "poll_failed",
                        "message": poll_resp.get("message") or "Unexpected response while polling task.",
                    }
                )

            cur_task = poll_resp["task"]
            state = str(cur_task.get("state") or "")

            if state in ("passed", "failed"):
                report = cur_task.get("report")
                if not isinstance(report, dict):
                    report = {"status": state, "summary": "Task finished without structured report."}
                out = _with_meta(
                    {
                        "ok": state == "passed",
                        "task_id": task_id,
                        "state": state,
                        **report,
                    }
                )
                return (EXIT_PASSED if state == "passed" else EXIT_FAILED), out

            if state == "needs_human":
                report = cur_task.get("report") if isinstance(cur_task.get("report"), dict) else {}
                return EXIT_NEEDS_HUMAN, _with_meta(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "needs_human",
                        "needs_human": True,
                        "message": cur_task.get("cancel_reason")
                        or report.get("summary")
                        or "Gemini Web requires human action.",
                        **({k: v for k, v in report.items() if k not in ("ok", "task_id", "state", "needs_human", "backend")}),
                    }
                )

            if state == "cancelled":
                return EXIT_ERROR, _with_meta(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "cancelled",
                        "error": "cancelled",
                        "message": cur_task.get("cancel_reason") or "Delegated task was cancelled.",
                    }
                )
    finally:
        if prev_sigint is not None:
            signal.signal(signal.SIGINT, prev_sigint)
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)


def build_parser() -> argparse.ArgumentParser:
    default_port = 8765
    try:
        default_port = int(os.environ.get("MCP_PORT", "8765"))
    except ValueError:
        default_port = 8765

    parser = argparse.ArgumentParser(
        prog="delegate-to-gemini",
        description="Delegate verification, code review, or visual acceptance to Google AI Studio (priority) or Gemini Web.",
    )
    parser.add_argument(
        "--backend",
        choices=VALID_BACKENDS,
        default="auto",
        help=(
            "Execution backend: 'auto' (aistudio.google.com Web UI daily High thinking quota first, "
            "auto-fallback to Gemini Web), 'aistudio-web', 'ai-studio' (Developer REST API), "
            "or 'gemini-web' (default: auto)"
        ),
    )
    parser.add_argument(
        "--model",
        default="",
        help=f"Google AI Studio model ID (default: AI_STUDIO_MODEL/GEMINI_MODEL env or {DEFAULT_AI_STUDIO_MODEL})",
    )
    parser.add_argument(
        "--thinking",
        choices=VALID_THINKING_LEVELS,
        default="high",
        help="AI Studio thinking level (default: high)",
    )
    parser.add_argument(
        "--context-file",
        action="append",
        default=[],
        help=f"Additional local text/code file to include in AI Studio context (repeatable, max {MAX_CONTEXT_FILES})",
    )
    parser.add_argument(
        "--auto-context",
        dest="auto_context",
        action="store_true",
        default=True,
        help="Auto-discover cross-file callers/references via local git grep and include compact repo tree (default: on)",
    )
    parser.add_argument(
        "--no-auto-context",
        dest="auto_context",
        action="store_false",
        help="Disable automatic cross-file caller discovery",
    )
    parser.add_argument(
        "--path",
        action="append",
        default=[],
        help="Limit the reviewed diff and changed files to these git pathspecs (repeatable), "
        "e.g. to split a large change into smaller reviews",
    )
    parser.add_argument(
        "--base",
        default="",
        help="Review committed work: diff and changed files are taken against this git revision "
        "(e.g. HEAD~1 or a commit hash) instead of HEAD",
    )
    parser.add_argument(
        "--max-auto-context",
        type=int,
        default=MAX_AUTO_CONTEXT_FILES_DEFAULT,
        help=f"Max auto-discovered cross-file caller files (0-{MAX_AUTO_CONTEXT_FILES_CAP}, default: {MAX_AUTO_CONTEXT_FILES_DEFAULT})",
    )
    parser.add_argument(
        "--sim-capture",
        action="store_true",
        default=False,
        help="Capture an iOS Simulator screenshot via xcrun simctl and attach it automatically (auto-enabled if --sim-bundle-id is set)",
    )
    parser.add_argument(
        "--sim-bundle-id",
        default="",
        help="Optional iOS app bundle ID to launch on Simulator with --sim-launch-arg before capturing screenshot",
    )
    parser.add_argument(
        "--sim-launch-arg",
        action="append",
        default=[],
        help="Launch argument passed to `xcrun simctl launch` (repeatable, e.g. --sim-launch-arg=-ui-screen)",
    )
    parser.add_argument(
        "--sim-wait",
        type=float,
        default=2.5,
        help="Seconds to wait after launching the iOS app before taking the screenshot (0-30, default: 2.5)",
    )
    parser.add_argument(
        "--sim-device",
        default="booted",
        help="iOS Simulator device UDID or 'booted' (default: booted)",
    )
    parser.add_argument(
        "--sim-save",
        default="",
        help="Optional .png path to persist the Simulator screenshot (default: temp file cleaned up automatically)",
    )
    parser.add_argument(
        "--sim-shot",
        action="append",
        default=[],
        help="Capture several screens in one run and review them together (repeatable, max 6 with --attach): "
        "'NAME[@light|@dark]: extra launch args', e.g. --sim-shot 'map-dark@dark: -debugTrips library'. "
        "Shared --sim-launch-arg values are added to every shot; needs --sim-bundle-id and an explicit --sim-device UDID",
    )
    parser.add_argument(
        "--sim-save-dir",
        default="",
        help="Folder to keep the --sim-shot PNGs as NAME.png (default: temp files cleaned up automatically)",
    )
    parser.add_argument(
        "--no-rules",
        action="store_true",
        default=False,
        help="Do not send the project AGENTS.md / CLAUDE.md and the DELEGATE_RULE_FILES global rules to the reviewer",
    )
    parser.add_argument(
        "--explore-rounds",
        type=int,
        default=None,
        help="Deprecated compatibility argument; accepted and reported but ignored. Review/visual modes "
        "have no fixed round count by default. Only the separate local review-round-limit.json setting can impose a cap.",
    )
    parser.add_argument(
        "--api-key",
        default="",
        help="Optional Google AI Studio API key (prefer GEMINI_API_KEY / GOOGLE_API_KEY / AI_STUDIO_API_KEY_FILE)",
    )
    parser.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="verify-and-review",
        help="Delegated workflow mode (default: verify-and-review)",
    )
    parser.add_argument(
        "--cwd",
        default="",
        help="Project working directory (default: current directory)",
    )
    parser.add_argument(
        "--test-cmd",
        default="",
        help="Verification/test command to execute (e.g. 'pytest -q')",
    )
    parser.add_argument(
        "--test-output-file",
        default="",
        help="Use the log of a test run you already did instead of running --test-cmd again "
        "(pair with --test-exit-code; --test-cmd then only labels it)",
    )
    parser.add_argument(
        "--test-exit-code",
        type=int,
        default=None,
        help="Exit code of the run whose log is in --test-output-file (0 = passed)",
    )
    parser.add_argument(
        "--prompt",
        default="",
        help="Inline task instructions or acceptance criteria",
    )
    parser.add_argument(
        "--task-file",
        default="",
        help="Path to a text/Markdown file containing task instructions (or '-' for stdin)",
    )
    parser.add_argument(
        "--attach",
        action="append",
        default=[],
        help="Local image/PDF/text file to attach (repeatable, max 6)",
    )
    parser.add_argument(
        "--mention",
        default="Web AI Local MCP",
        help="Gemini Web @mention target for MCP tool activation (default: 'Web AI Local MCP')",
    )
    parser.add_argument(
        "--account",
        default="",
        help="Optional headless Chrome account slot (e.g. acct-1)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Local MCP server loopback host (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"Local MCP server port (default: {default_port})",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_finite_timeout,
        default=1500.0,
        help="Max seconds for the whole run incl. exploration rounds; one browser turn is capped at 1200 (default: 1500)",
    )
    parser.add_argument(
        "--poll-wait",
        type=float,
        default=25.0,
        help="Seconds per HTTP long-poll request (1-60, default: 25)",
    )
    parser.add_argument(
        "--no-cdp",
        action="store_true",
        help="Enqueue task on the local task bus without auto-dispatching via headless Chrome CDP (implies gemini-web in auto mode)",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="Output format (default: json)",
    )
    parser.add_argument(
        "--secret",
        default="",
        help="Optional local MCP secret (defaults to MCP_SECRET env var or ../.mcp_secret)",
    )
    parser.add_argument(
        "--resume",
        default="",
        help="Resume waiting for or fetch the final report of a detached run (<run_id> or 'latest')",
    )
    parser.add_argument(
        "--status",
        default="",
        help="Non-blocking status snapshot of a detached run (<run_id> or 'latest')",
    )
    parser.add_argument(
        "--list-runs",
        action="store_true",
        help="List recent detached delegate runs from the local ledger",
    )
    parser.add_argument(
        "--no-detach",
        action="store_true",
        help="Run synchronously in-process instead of spawning a detached background worker",
    )
    parser.add_argument(
        "--detach",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--runs-dir",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_detached-worker",
        dest="detached_worker",
        default="",
        help=argparse.SUPPRESS,
    )
    return parser


def _strip_control_flags(raw_argv: list[str], parser: argparse.ArgumentParser) -> list[str]:
    """Strip foreground-only control flags while preserving values of other options and tokens after `--`."""
    clean_argv: list[str] = []
    actions = getattr(parser, "_option_string_actions", {})
    flag_only_strip = {"--detach", "--no-detach"}
    value_strip = {"--runs-dir", "--_detached-worker"}
    i = 0
    n = len(raw_argv)
    while i < n:
        tok = raw_argv[i]
        if tok == "--":
            clean_argv.extend(raw_argv[i:])
            break
        if tok in flag_only_strip:
            i += 1
            continue
        if tok in value_strip:
            i += 2
            continue
        if tok.startswith("--runs-dir=") or tok.startswith("--_detached-worker="):
            i += 1
            continue
        if "=" not in tok and tok in actions:
            action = actions[tok]
            nargs = action.nargs
            consume = 1 if nargs is None else (nargs if isinstance(nargs, int) and nargs > 0 else 0)
            clean_argv.append(tok)
            i += 1
            for _ in range(consume):
                if i < n:
                    clean_argv.append(raw_argv[i])
                    i += 1
            continue
        clean_argv.append(tok)
        i += 1
    return clean_argv


def _run_detached_parent(
    raw_argv: list[str],
    args: argparse.Namespace,
    runs_dir: Path,
    parser: argparse.ArgumentParser,
) -> int:
    run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    launch_cwd = os.getcwd()
    target_cwd = os.path.abspath(args.cwd) if args.cwd else launch_cwd
    stdin_prompt: str | None = None
    if str(args.task_file or "").strip() == "-":
        stdin_prompt = sys.stdin.read()

    clean_argv = _strip_control_flags(raw_argv, parser)

    req_path = runs_dir / f"{run_id}.req.json"
    ledger_path = runs_dir / f"{run_id}.json"
    stderr_path = runs_dir / f"{run_id}.stderr.log"

    now = time.time()
    _atomic_write_ledger(
        req_path,
        {
            "run_id": run_id,
            "argv": clean_argv,
            "stdin_prompt": stdin_prompt,
            "cwd": target_cwd,
        },
    )
    _atomic_write_ledger(
        ledger_path,
        {
            "run_id": run_id,
            "state": "running",
            "pid": None,
            "created_at": now,
            "updated_at": now,
            "cwd": target_cwd,
            "mode": str(args.mode or ""),
            "exit_code": None,
            "output": None,
        },
    )

    stderr_fd: int | None = None
    try:
        stderr_fd = os.open(str(stderr_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--_detached-worker",
            run_id,
            "--runs-dir",
            str(runs_dir),
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=launch_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_fd,
            start_new_session=True,
        )
    except OSError as exc:
        for p in (req_path, ledger_path, stderr_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        _emit_output(
            {
                "ok": False,
                "run_id": run_id,
                "error": "detach_spawn_failed",
                "message": f"Failed to start detached delegate worker: {exc}",
            },
            args.format,
        )
        return EXIT_ERROR
    finally:
        if stderr_fd is not None:
            os.close(stderr_fd)

    print(f"[delegate] run_id={run_id} (detached; resume with: --resume {run_id})", file=sys.stderr)
    return _wait_for_detached_run(runs_dir, run_id, args.format, child_proc=proc)


def _run_detached_worker(runs_dir: Path, run_id: str) -> int:
    if not _RUN_ID_RE.match(run_id):
        return EXIT_ERROR
    req_path = runs_dir / f"{run_id}.req.json"
    ledger_path = runs_dir / f"{run_id}.json"
    req = _read_ledger(req_path)
    if not req:
        existing = _read_ledger(ledger_path)
        if existing is not None:
            now = time.time()
            existing["state"] = "error"
            existing["exit_code"] = EXIT_ERROR
            existing["output"] = {
                "ok": False,
                "run_id": run_id,
                "error": "missing_request_payload",
                "message": "Detached delegate worker could not read request payload.",
            }
            existing["updated_at"] = now
            try:
                _atomic_write_ledger(ledger_path, existing)
            except OSError:
                pass
        try:
            req_path.unlink(missing_ok=True)
        except OSError:
            pass
        return EXIT_ERROR
    try:
        req_path.unlink(missing_ok=True)
    except OSError:
        pass

    rec = _read_ledger(ledger_path) or {
        "run_id": run_id,
        "state": "running",
        "created_at": time.time(),
        "cwd": req.get("cwd", ""),
        "mode": "",
    }
    rec["pid"] = os.getpid()
    rec["updated_at"] = time.time()
    _atomic_write_ledger(ledger_path, rec)

    captured: dict[str, Any] = {"output": None}

    def _capture_emit(out_obj: dict[str, Any], _fmt: str) -> None:
        captured["output"] = out_obj

    try:
        req_argv = list(req.get("argv") or [])
        stdin_prompt = req.get("stdin_prompt")
        parser = build_parser()
        req_args = parser.parse_args(req_argv)
        if stdin_prompt is not None and str(req_args.task_file or "").strip() == "-":
            req_args.task_file = ""
            combined_parts = [p for p in (str(req_args.prompt or "").strip(), str(stdin_prompt).strip()) if p]
            req_args.prompt = "\n\n".join(combined_parts)
        code = _execute_in_process(
            req_args,
            opener=None,
            external_opener=None,
            emit_fn=_capture_emit,
        )
        out_obj = captured["output"]
        if isinstance(out_obj, dict) and "run_id" not in out_obj:
            out_obj = {**out_obj, "run_id": run_id}
        rec["state"] = "done"
        rec["exit_code"] = int(code)
        rec["output"] = out_obj
        rec["updated_at"] = time.time()
        _atomic_write_ledger(ledger_path, rec)
        return int(code)
    except SystemExit as exc:
        raw_code = exc.code
        exit_code = int(raw_code) if (_is_strict_int(raw_code) and int(raw_code) != 0) else EXIT_ERROR
        rec["state"] = "error"
        rec["exit_code"] = exit_code
        rec["output"] = {
            "ok": False,
            "run_id": run_id,
            "error": "detached_worker_system_exit",
            "message": f"Detached worker exited with status {raw_code!r}.",
        }
        rec["updated_at"] = time.time()
        _atomic_write_ledger(ledger_path, rec)
        return exit_code
    except Exception as exc:
        rec["state"] = "error"
        rec["exit_code"] = EXIT_ERROR
        rec["output"] = {
            "ok": False,
            "run_id": run_id,
            "error": "detached_worker_error",
            "message": str(exc),
        }
        rec["updated_at"] = time.time()
        _atomic_write_ledger(ledger_path, rec)
        return EXIT_ERROR
    finally:
        try:
            req_path.unlink(missing_ok=True)
        except OSError:
            pass
        _prune_old_runs(runs_dir)


def main(
    argv: list[str] | None = None,
    *,
    opener: urllib.request.OpenerDirector | None = None,
    external_opener: urllib.request.OpenerDirector | None = None,
) -> int:
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    parser = build_parser()
    args = parser.parse_args(raw_argv)

    if str(args.detached_worker or "").strip():
        runs_dir = _resolve_runs_dir(args.runs_dir)
        return _run_detached_worker(runs_dir, str(args.detached_worker))

    if args.list_runs:
        runs_dir = _resolve_runs_dir(args.runs_dir)
        _emit_output({"ok": True, "runs_dir": str(runs_dir), "runs": _list_runs_summary(runs_dir)}, args.format)
        return EXIT_PASSED

    if str(args.status or "").strip():
        runs_dir = _resolve_runs_dir(args.runs_dir)
        rid = _resolve_run_id(runs_dir, args.status, args.cwd)
        if not rid:
            _emit_output(
                {"ok": False, "error": "run_not_found", "message": f"No matching run for: {args.status}"},
                args.format,
            )
            return EXIT_ERROR
        rec = _read_ledger(runs_dir / f"{rid}.json")
        if not rec:
            _emit_output({"ok": False, "error": "run_not_found", "run_id": rid}, args.format)
            return EXIT_ERROR
        now = time.time()
        state = str(rec.get("state") or "unknown")
        created = float(rec.get("created_at") or now)
        updated = float(rec.get("updated_at") or created)
        snap: dict[str, Any] = {
            "ok": True,
            "run_id": rid,
            "state": state,
            "alive": _pid_alive(rec.get("pid")) if state == "running" else False,
            "pid": rec.get("pid"),
            "mode": rec.get("mode", ""),
            "cwd": rec.get("cwd", ""),
            "exit_code": rec.get("exit_code"),
            "elapsed_seconds": round(max(0.0, (now if state == "running" else updated) - created), 1),
        }
        if state in ("done", "error") and rec.get("output") is not None:
            snap["output"] = rec["output"]
        _emit_output(snap, args.format)
        return EXIT_PASSED

    if str(args.resume or "").strip():
        runs_dir = _resolve_runs_dir(args.runs_dir)
        rid = _resolve_run_id(runs_dir, args.resume, args.cwd)
        if not rid:
            _emit_output(
                {"ok": False, "error": "run_not_found", "message": f"No matching run for: {args.resume}"},
                args.format,
            )
            return EXIT_ERROR
        return _wait_for_detached_run(runs_dir, rid, args.format)

    # Fast local validation before optionally detaching so invalid invocations fail immediately.
    host = str(args.host or "127.0.0.1").strip().lower()
    if host not in LOOPBACK_HOSTS:
        _emit_output(
            {
                "ok": False,
                "error": "non_loopback_host",
                "message": f"For security, --host must be loopback (127.0.0.1 / localhost / ::1), got: {host}",
            },
            args.format,
        )
        return EXIT_ERROR

    should_detach = (
        (argv is None or bool(args.detach))
        and opener is None
        and external_opener is None
        and not args.no_detach
        and os.environ.get("DELEGATE_NO_DETACH") != "1"
    )
    if should_detach:
        runs_dir = _resolve_runs_dir(args.runs_dir)
        return _run_detached_parent(raw_argv, args, runs_dir, parser)

    return _execute_in_process(args, opener=opener, external_opener=external_opener, emit_fn=_emit_output)


def _execute_in_process(
    args: argparse.Namespace,
    *,
    opener: urllib.request.OpenerDirector | None = None,
    external_opener: urllib.request.OpenerDirector | None = None,
    emit_fn: Any = _emit_output,
) -> int:
    host = str(args.host or "127.0.0.1").strip().lower()
    if host not in LOOPBACK_HOSTS:
        emit_fn(
            {
                "ok": False,
                "error": "non_loopback_host",
                "message": f"For security, --host must be loopback (127.0.0.1 / localhost / ::1), got: {host}",
            },
            args.format,
        )
        return EXIT_ERROR

    try:
        prompt_text = _resolve_prompt(args)
    except OSError as exc:
        emit_fn({"ok": False, "error": "task_file_error", "message": str(exc)}, args.format)
        return EXIT_ERROR

    if str(args.test_output_file or "").strip():
        # 已经跑过的测试：读它的日志当结果，不再重跑一遍（iOS 整套测试动辄几分钟）
        if args.test_exit_code is None:
            emit_fn({"ok": False, "error": "invalid_argument",
                          "message": "--test-output-file needs --test-exit-code"}, args.format)
            return EXIT_ERROR
        try:
            log_path = Path(os.path.expanduser(str(args.test_output_file).strip())).resolve(strict=True)
            if _is_sensitive_path_local(log_path):
                raise OSError("refusing sensitive file")
            st = log_path.stat()
            if not stat.S_ISREG(st.st_mode):
                raise OSError("not a regular file")
            with log_path.open("rb") as fh:
                # 大日志只读末尾：汇总与失败信息都在最后
                fh.seek(max(0, st.st_size - MAX_TEST_FULL_OUTPUT_CHARS))
                full_log = fh.read(MAX_TEST_FULL_OUTPUT_CHARS).decode("utf-8", errors="replace")
        except OSError as exc:
            emit_fn({"ok": False, "error": "test_output_file_error", "message": str(exc)}, args.format)
            return EXIT_ERROR
        _remember_test_output(full_log)
        tail = full_log if len(full_log) <= MAX_TEST_OUTPUT_CHARS else (
            "...[truncated head]...\n" + full_log[-MAX_TEST_OUTPUT_CHARS:]
        )
        args.test_cmd = str(args.test_cmd or "").strip() or f"(already run; log: {log_path.name})"
        args._test_result = (args.test_exit_code == 0, args.test_exit_code, tail.strip())
        args._test_prerun = True

    cwd = os.path.abspath(args.cwd) if args.cwd else os.getcwd()
    cwd_path = Path(cwd)
    raw_attachments = [str(p).strip() for p in (args.attach or []) if str(p).strip()]
    raw_context_files = [str(p).strip() for p in (args.context_file or []) if str(p).strip()]

    if int(args.max_auto_context) < 0:
        emit_fn(
            {
                "ok": False,
                "error": "invalid_argument",
                "message": f"--max-auto-context must be >= 0, got: {args.max_auto_context}",
            },
            args.format,
        )
        return EXIT_ERROR

    try:
        validated_attachments = _validate_attachments_local(raw_attachments, cwd_path)
        validated_context_files = _validate_context_files(raw_context_files, cwd_path)
    except ValueError as exc:
        emit_fn({"ok": False, "error": "invalid_attachment", "message": str(exc)}, args.format)
        return EXIT_ERROR

    sim_shots = [str(x) for x in (args.sim_shot or []) if str(x).strip()]
    sim_enabled = not sim_shots and bool(args.sim_capture or (args.sim_bundle_id and str(args.sim_bundle_id).strip()))
    if sim_shots and len(validated_attachments) + len(sim_shots) > 6:
        emit_fn(
            {
                "ok": False,
                "error": "invalid_attachment",
                "message": f"Too many attachments: {len(sim_shots)} --sim-shot + {len(validated_attachments)} --attach > 6.",
            },
            args.format,
        )
        return EXIT_ERROR
    if sim_enabled and len(validated_attachments) >= 6:
        emit_fn(
            {
                "ok": False,
                "error": "invalid_attachment",
                "message": "Too many attachments: --sim-capture requires 1 free attachment slot (max 6 total).",
            },
            args.format,
        )
        return EXIT_ERROR

    sim_png_path = ""
    sim_is_temp = False
    shot_paths: list[str] = []
    shot_temps: list[str] = []

    def _finalize_output(out_obj: dict[str, Any]) -> dict[str, Any]:
        if sim_png_path and not sim_is_temp:
            return {**out_obj, "sim_screenshot": sim_png_path}
        kept = [p for p in shot_paths if p not in shot_temps]
        if kept:
            return {**out_obj, "sim_screenshots": kept}
        return out_obj

    try:
        if sim_shots:
            try:
                shot_paths, shot_temps = _capture_sim_shots(
                    cwd=cwd_path,
                    device=args.sim_device,
                    bundle_id=args.sim_bundle_id,
                    common_args=args.sim_launch_arg,
                    shots=sim_shots,
                    wait_seconds=args.sim_wait,
                    save_dir=args.sim_save_dir,
                )
                validated_attachments = _validate_attachments_local([*validated_attachments, *shot_paths], cwd_path)
                # 告诉复审方每张图是哪一屏，按顺序对应附件
                n_before = len(validated_attachments) - len(shot_paths)
                prompt_text = (
                    prompt_text
                    + (f"\n\nThe first {n_before} attachment(s) are the --attach files; after them come the" if n_before else "\n\n")
                    + ("" if not n_before else " ")
                    + "Attached screenshots, in order: "
                    + ", ".join(_parse_sim_shot(x)[0] for x in sim_shots)
                    + "."
                )
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                emit_fn({"ok": False, "error": "sim_capture_failed", "message": str(exc)}, args.format)
                return EXIT_ERROR
        if sim_enabled:
            try:
                sim_png_path, sim_is_temp = _capture_ios_simulator(
                    cwd=cwd_path,
                    device=args.sim_device,
                    bundle_id=args.sim_bundle_id,
                    launch_args=args.sim_launch_arg,
                    wait_seconds=args.sim_wait,
                    save_path=args.sim_save,
                )
                validated_attachments = _validate_attachments_local([*validated_attachments, sim_png_path], cwd_path)
            except (ValueError, RuntimeError) as exc:
                emit_fn({"ok": False, "error": "sim_capture_failed", "message": str(exc)}, args.format)
                return EXIT_ERROR

        http_opener = opener or _build_opener()
        ext_opener = external_opener or _build_external_opener()
        secret = _resolve_secret(args.secret)
        api_key = _resolve_ai_studio_api_key(args.api_key)
        model = _resolve_ai_studio_model(args.model)

        extra_secrets: list[tuple[str, str]] = []
        if secret:
            extra_secrets.append(("MCP_SECRET", secret))
        if api_key:
            extra_secrets.append(("AI_STUDIO_API_KEY", api_key))

        backend = str(args.backend or "auto").strip().lower()
        if backend == "auto" and args.no_cdp:
            backend = "gemini-web"

        run_id = secrets.token_hex(2)
        fallback_reason = ""
        if backend in ("auto", "aistudio-web"):
            try:
                code, out = _run_aistudio_attempt(
                    args=args,
                    prompt_text=prompt_text,
                    cwd=cwd_path,
                    validated_attachments=validated_attachments,
                    context_files=validated_context_files,
                    model=model,
                    http_opener=http_opener,
                    secret=secret,
                    extra_secrets=extra_secrets,
                    run_id=run_id,
                )
                emit_fn(_finalize_output(out), args.format)
                return code
            except AiStudioFallbackError as exc:
                # 只有 AI Studio 各号今天都用不上（额度用完、要传图而号还没确认传图条款、或整批权限遭拒）才降到 Gemini 网页；别的失败如实报错，
                # 不往 Gemini 网页乱发半成品任务。设 DELEGATE_GEMINI_FALLBACK=any 可放开
                allow_any = _delegate_fallback_setting() == "any"
                if exc.reason in {"delegate_round_policy_invalid", "delegate_invalid_timeout"} or (
                    backend == "auto" and not allow_any and not _is_quota_exhausted(exc)
                ):
                    backend = "aistudio-web"
                if backend == "aistudio-web":
                    err_out = {
                        "ok": False,
                        "backend": "aistudio-web",
                        "model": model,
                        "error": exc.reason,
                        "message": exc.message,
                    }
                    if exc.needs_human:
                        err_out["state"] = "needs_human"
                        err_out["needs_human"] = True
                    emit_fn(_finalize_output(err_out), args.format)
                    return EXIT_NEEDS_HUMAN if exc.needs_human else EXIT_ERROR
                fallback_reason = exc.reason
                # 降级前把网页端的失败原因打到 stderr，便于排查（stdout 仍只有一份 JSON 报告）
                print(f"[aistudio-web fallback] {exc.reason}: {exc.message}", file=sys.stderr)

        if backend == "ai-studio":
            if not api_key:
                emit_fn(
                    _finalize_output(
                        {
                            "ok": False,
                            "backend": "ai-studio",
                            "error": "missing_api_key",
                            "message": "No Google AI Studio API key found (set GEMINI_API_KEY, GOOGLE_API_KEY, or AI_STUDIO_API_KEY_FILE).",
                        }
                    ),
                    args.format,
                )
                return EXIT_ERROR
            try:
                code, out = _run_ai_studio(
                    args=args,
                    prompt_text=prompt_text,
                    cwd=cwd_path,
                    validated_attachments=validated_attachments,
                    context_files=validated_context_files,
                    api_key=api_key,
                    model=model,
                    opener=ext_opener,
                    extra_secrets=extra_secrets,
                )
                emit_fn(_finalize_output(out), args.format)
                return code
            except (AiStudioFatalError, AiStudioFallbackError) as exc:
                emit_fn(
                    _finalize_output(
                        {
                            "ok": False,
                            "backend": "ai-studio",
                            "model": model,
                            "error": exc.reason,
                            "message": exc.message,
                        }
                    ),
                    args.format,
                )
                return EXIT_ERROR

        code, out = _run_gemini_web(
            args=args,
            prompt_text=prompt_text,
            cwd=cwd,
            attachments=validated_attachments,
            context_files=validated_context_files,
            http_opener=http_opener,
            secret=secret,
            fallback_reason=fallback_reason,
            run_id=run_id,
        )
        emit_fn(_finalize_output(out), args.format)
        return code
    finally:
        for tmp_png in ([sim_png_path] if sim_is_temp and sim_png_path else []) + shot_temps:
            try:
                Path(tmp_png).unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
