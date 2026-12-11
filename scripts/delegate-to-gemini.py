#!/usr/bin/env python3
"""
delegate-to-gemini.py — Zero-token blocking CLI for web-ai-local-mcp Delegate Mode.

Dispatches a verification, code-review, or visual-acceptance task (optionally with
local screenshots/PDFs via --attach) to Gemini Web through the local MCP control plane,
waits via HTTP long-polling with zero external LLM tokens consumed while waiting, and
prints the compact (<= 3 KiB) structured JSON report to stdout.

Exit codes:
  0 — Task completed with verdict == "passed"
  1 — Task completed with verdict != "passed" (e.g., "failed" or "blocked")
  4 — Human intervention required (e.g., Gemini Web login / CAPTCHA / 2FA)
  2 — Configuration, network, HTTP, timeout, or cancellation error
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

VALID_MODES = ("verify", "review", "verify-and-review", "visual-acceptance", "custom")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_ERROR = 2
EXIT_NEEDS_HUMAN = 4


def _build_opener() -> urllib.request.OpenerDirector:
    """Bypass system HTTP_PROXY/HTTPS_PROXY so loopback traffic never hits a proxy."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _format_host_port(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _resolve_secret(explicit: str = "") -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    env_val = os.environ.get("MCP_SECRET", "").strip()
    if env_val:
        return env_val
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".mcp_secret"),
        os.path.expanduser("/path/to/web-ai-local-mcp/.mcp_secret"),
    ]
    for path in candidates:
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as fh:
                    val = fh.read().strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


def _http_json(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    origin: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
    secret: str = "",
) -> tuple[int, dict[str, Any]]:
    data: bytes | None = None
    headers = {
        "Origin": origin,
        "Sec-Fetch-Site": "same-origin",
        "Accept": "application/json",
    }
    if secret:
        headers["X-MCP-Secret"] = secret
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
        if data.get("task_id"):
            header += f" task_id={data['task_id']}"
        if data.get("tests_passed") is not None:
            header += f" tests_passed={data['tests_passed']}"
        print(header)
        if summary:
            print(summary)
        for label, key in (
            ("Blockers", "blockers"),
            ("Mediums", "mediums"),
            ("Minors", "minors"),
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


def build_parser() -> argparse.ArgumentParser:
    default_port = 8765
    try:
        default_port = int(os.environ.get("MCP_PORT", "8765"))
    except ValueError:
        default_port = 8765

    parser = argparse.ArgumentParser(
        prog="delegate-to-gemini",
        description="Delegate verification, code review, or visual acceptance to Gemini Web via web-ai-local-mcp.",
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
        help="Project working directory for Gemini Web (default: current directory)",
    )
    parser.add_argument(
        "--test-cmd",
        default="",
        help="Verification/test command for Gemini Web to execute (e.g. 'pytest -q')",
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
        help="Local image/PDF/text file to attach natively into Gemini Web via CDP (repeatable, max 6)",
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
        type=float,
        default=600.0,
        help="Max seconds to wait for Gemini Web completion (default: 600)",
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
        help="Enqueue task on the local task bus without auto-dispatching via headless Chrome CDP",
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
    return parser


def main(
    argv: list[str] | None = None,
    *,
    opener: urllib.request.OpenerDirector | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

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

    try:
        prompt_text = _resolve_prompt(args)
    except OSError as exc:
        _emit_output({"ok": False, "error": "task_file_error", "message": str(exc)}, args.format)
        return EXIT_ERROR

    cwd = os.path.abspath(args.cwd) if args.cwd else os.getcwd()
    attachments = [os.path.abspath(p) for p in (args.attach or []) if str(p).strip()]
    timeout_sec = max(5.0, float(args.timeout))
    poll_wait = max(1.0, min(60.0, float(args.poll_wait)))

    host_port = _format_host_port(host, int(args.port))
    origin = f"http://{host_port}"
    base_url = origin
    http_opener = opener or _build_opener()
    secret = _resolve_secret(args.secret)

    create_payload: dict[str, Any] = {
        "mode": args.mode,
        "prompt": prompt_text,
        "cwd": cwd,
        "test_cmd": args.test_cmd,
        "attachments": attachments,
        "mention": args.mention,
        "account_id": args.account,
        "dispatch": not bool(args.no_cdp),
    }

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
        _emit_output(
            {
                "ok": False,
                "error": "connection_failed",
                "message": f"Cannot reach local MCP server at {base_url}: {exc.reason}",
            },
            args.format,
        )
        return EXIT_ERROR
    except Exception as exc:
        _emit_output({"ok": False, "error": "dispatch_error", "message": str(exc)}, args.format)
        return EXIT_ERROR

    task = resp.get("task") if isinstance(resp.get("task"), dict) else {}
    task_id = str(task.get("task_id") or "")

    if resp.get("needs_human") or task.get("state") == "needs_human":
        _emit_output(
            {
                "ok": False,
                "task_id": task_id,
                "state": "needs_human",
                "needs_human": True,
                "message": resp.get("message") or task.get("cancel_reason") or "Gemini Web requires human sign-in or verification.",
            },
            args.format,
        )
        return EXIT_NEEDS_HUMAN

    if status_code not in (200, 201) or not resp.get("ok") or not task_id:
        _emit_output(
            {
                "ok": False,
                "task_id": task_id,
                "http_status": status_code,
                "error": resp.get("error") or "create_task_failed",
                "message": resp.get("message") or "Failed to create or dispatch delegated task.",
            },
            args.format,
        )
        return EXIT_ERROR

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
        # Running inside a non-main thread (e.g. unit tests)
        prev_sigint = None
        prev_sigterm = None

    deadline = time.monotonic() + timeout_sec
    poll_url_base = f"{base_url}/activity/delegate/tasks/{urllib.parse.quote(task_id, safe='')}"

    try:
        while True:
            if interrupted:
                _cancel_task_best_effort(http_opener, base_url, origin, task_id, "cancelled by signal", secret=secret)
                _emit_output(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "cancelled",
                        "error": "interrupted",
                        "message": "Delegated task cancelled due to interrupt signal.",
                    },
                    args.format,
                )
                return EXIT_ERROR

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _cancel_task_best_effort(
                    http_opener, base_url, origin, task_id, f"timed out after {int(timeout_sec)}s", secret=secret
                )
                _emit_output(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "cancelled",
                        "error": "timeout",
                        "message": f"Delegated task timed out after {int(timeout_sec)}s.",
                    },
                    args.format,
                )
                return EXIT_ERROR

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
                _emit_output(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "error": "poll_connection_failed",
                        "message": f"Lost connection to local MCP server: {exc.reason}",
                    },
                    args.format,
                )
                return EXIT_ERROR

            if poll_code != 200 or not isinstance(poll_resp.get("task"), dict):
                _emit_output(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "http_status": poll_code,
                        "error": poll_resp.get("error") or "poll_failed",
                        "message": poll_resp.get("message") or "Unexpected response while polling task.",
                    },
                    args.format,
                )
                return EXIT_ERROR

            cur_task = poll_resp["task"]
            state = str(cur_task.get("state") or "")

            if state in ("passed", "failed"):
                report = cur_task.get("report")
                if not isinstance(report, dict):
                    report = {"status": state, "summary": "Task finished without structured report."}
                out = {
                    "ok": state == "passed",
                    "task_id": task_id,
                    "state": state,
                    **report,
                }
                _emit_output(out, args.format)
                return EXIT_PASSED if state == "passed" else EXIT_FAILED

            if state == "needs_human":
                report = cur_task.get("report") if isinstance(cur_task.get("report"), dict) else {}
                _emit_output(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "needs_human",
                        "needs_human": True,
                        "message": cur_task.get("cancel_reason")
                        or report.get("summary")
                        or "Gemini Web requires human action.",
                        **({k: v for k, v in report.items() if k not in ("ok", "task_id", "state", "needs_human")}),
                    },
                    args.format,
                )
                return EXIT_NEEDS_HUMAN

            if state == "cancelled":
                _emit_output(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "state": "cancelled",
                        "error": "cancelled",
                        "message": cur_task.get("cancel_reason") or "Delegated task was cancelled.",
                    },
                    args.format,
                )
                return EXIT_ERROR
    finally:
        if prev_sigint is not None:
            signal.signal(signal.SIGINT, prev_sigint)
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)


if __name__ == "__main__":
    sys.exit(main())
