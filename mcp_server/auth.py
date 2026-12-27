"""ASGI authentication, read-only token gating, body-size limiting, and log redaction middleware.

Extracted from server.py in v2.10 Batch 4 to keep HTTP security boundaries modular
while server.py re-exports all symbols verbatim for full backward compatibility.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
from typing import Any

from remote_view import is_loopback_host

_LAN_ALLOWED_PATHS = frozenset(
    {
        "/activity",
        "/activity/events",
        "/activity/checkpoints/diff",
        "/activity/artifact-preview",
        "/favicon.ico",
        "/favicon.png",
        "/apple-touch-icon.png",
    }
)
_SECRET_PATH_LOG_RE = re.compile(r"(/(?:m|mcp)/)[^/\s?]+")
_MASK_REPL = "\\1" + "[" + "REDACTED" + "]"


class _RedactSecretPathFilter(logging.Filter):
    """Mask /m/<token> and /mcp/<secret> segments in uvicorn access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple) and record.args:
                record.args = tuple(
                    _SECRET_PATH_LOG_RE.sub(_MASK_REPL, a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.msg, str) and ("/m/" in record.msg or "/mcp/" in record.msg):
                record.msg = _SECRET_PATH_LOG_RE.sub(_MASK_REPL, record.msg)
        except Exception:
            pass
        return True


_PROXY_HEADER_NAMES = frozenset(
    {
        b"cf-connecting-ip",
        b"cf-ray",
        b"cf-visitor",
        b"tailscale-user-login",
        b"tailscale-user-name",
        b"tailscale-user-profile-pic",
        b"x-forwarded-for",
        b"x-forwarded-host",
        b"x-forwarded-proto",
        b"x-real-ip",
        b"true-client-ip",
        b"forwarded",
        b"via",
    }
)


_MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB hard cap on HTTP request bodies


class _BodyTooLargeError(Exception):
    pass


async def _send_plain_response(
    send: Any,
    status: int,
    body: bytes,
    *,
    head_only: bool = False,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
    content_type: bytes = b"text/plain; charset=utf-8",
) -> None:
    headers = [
        (b"content-type", content_type),
        (b"cache-control", b"no-store"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": b"" if head_only else body, "more_body": False})


_READONLY_ALLOWED_RPC_METHODS = frozenset(
    {
        "initialize",
        "ping",
        "tools/list",
        "resources/list",
        "prompts/list",
    }
)


class _LanReadOnlyGateMiddleware:
    """Enforce ASGI allowlists, constant-time /mcp/<secret> or Bearer auth, read-only token gating, and 16 MiB body cap."""

    def __init__(
        self,
        app: Any,
        *,
        mcp_path: str = "",
        secret: str = "",
        readonly_secret: str = "",
        max_body_bytes: int = _MAX_HTTP_BODY_BYTES,
    ) -> None:
        self.app = app
        self.mcp_path = str(mcp_path or "")
        self._mcp_path_bytes = self.mcp_path.encode("utf-8")
        derived_secret = self.mcp_path[len("/mcp/") :] if self.mcp_path.startswith("/mcp/") else ""
        eff_secret = str(secret or derived_secret).strip()
        self._secret_bytes = eff_secret.encode("utf-8") if eff_secret else b""
        eff_ro = str(readonly_secret or "").strip()
        # Prevent accidental collision if readonly_secret equals full secret
        if eff_ro and self._secret_bytes and hmac.compare_digest(eff_ro.encode("utf-8"), self._secret_bytes):
            eff_ro = ""
        self._readonly_secret_bytes = eff_ro.encode("utf-8") if eff_ro else b""
        self._readonly_mcp_path_bytes = f"/mcp/{eff_ro}".encode("utf-8") if eff_ro else b""
        self.max_body_bytes = max(1024, int(max_body_bytes))
        self._too_large_body = (
            f"413 Payload Too Large: request body exceeds {self.max_body_bytes} bytes limit"
        ).encode("utf-8")

    def _matches_mcp_path(self, path: str) -> bool:
        if not self._mcp_path_bytes:
            return False
        return hmac.compare_digest(path.encode("utf-8"), self._mcp_path_bytes)

    @staticmethod
    def _extract_bearer_token(raw_headers: Any) -> bytes | None:
        found: list[bytes] = []
        for k, v in raw_headers or ():
            if isinstance(k, (bytes, bytearray)) and bytes(k).lower() == b"authorization":
                found.append(bytes(v).strip())
        if len(found) != 1:
            return None
        val = found[0]
        parts = val.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            return None
        tok = parts[1].strip()
        return tok if tok else None

    def _classify_mcp_auth(self, path: str, raw_headers: Any) -> tuple[str, bool]:
        """Classify /mcp* request into (role, rewrite_to_mcp_path)."""
        if self._matches_mcp_path(path):
            return ("full", False)
        path_bytes = path.encode("utf-8")
        if self._readonly_mcp_path_bytes and hmac.compare_digest(path_bytes, self._readonly_mcp_path_bytes):
            return ("readonly", True)
        if path in ("/mcp", "/mcp/"):
            tok = self._extract_bearer_token(raw_headers)
            if tok and self._secret_bytes and hmac.compare_digest(tok, self._secret_bytes):
                return ("full", True)
            if tok and self._readonly_secret_bytes and hmac.compare_digest(tok, self._readonly_secret_bytes):
                return ("readonly", True)
            return ("unauthorized", False)
        return ("forbidden", False)

    @staticmethod
    def _check_readonly_rpc_payload(body: bytes) -> tuple[bool, Any, str]:
        """Validate JSON-RPC payload for read-only token (fail-closed)."""
        from mcp_server.toolsets import READONLY_TOOLS

        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False, None, "Forbidden: invalid JSON-RPC body for read-only token"

        items = parsed if isinstance(parsed, list) else [parsed]
        if not items:
            return False, None, "Forbidden: empty JSON-RPC batch for read-only token"

        for item in items:
            if not isinstance(item, dict):
                return False, None, "Forbidden: malformed JSON-RPC entry for read-only token"
            rpc_id = item.get("id")
            method = item.get("method")
            if not isinstance(method, str) or not method:
                return False, rpc_id, "Forbidden: missing JSON-RPC method for read-only token"
            if method in _READONLY_ALLOWED_RPC_METHODS or method.startswith("notifications/"):
                continue
            if method == "tools/call":
                params = item.get("params")
                tool_name = params.get("name") if isinstance(params, dict) else None
                if isinstance(tool_name, str) and tool_name in READONLY_TOOLS:
                    continue
                return (
                    False,
                    rpc_id,
                    f"Forbidden: read-only token cannot invoke tool '{tool_name or ''}'",
                )
            return False, rpc_id, f"Forbidden: read-only token cannot invoke method '{method}'"
        return True, None, ""

    async def _call_readonly_mcp(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        method = str(scope.get("method") or "").upper()
        head_only = method == "HEAD"
        if method != "POST":
            await self._call_with_body_limit(scope, receive, send)
            return

        raw_headers = scope.get("headers") or ()
        seen_cl: int | None = None
        for k, v in raw_headers:
            if isinstance(k, (bytes, bytearray)) and bytes(k).lower() == b"content-length":
                try:
                    cl_val = int(bytes(v).strip())
                except ValueError:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if cl_val < 0:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if seen_cl is not None and seen_cl != cl_val:
                    await _send_plain_response(
                        send, 400, b"400 Bad Request: conflicting Content-Length headers", head_only=head_only
                    )
                    return
                seen_cl = cl_val
                if cl_val > self.max_body_bytes:
                    await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)
                    return

        chunks: list[bytes] = []
        total = 0
        while True:
            msg = await receive()
            if msg.get("type") == "http.disconnect":
                return
            if msg.get("type") == "http.request":
                chunk = msg.get("body") or b""
                total += len(chunk)
                if total > self.max_body_bytes:
                    await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)
                    return
                chunks.append(chunk)
                if not msg.get("more_body", False):
                    break
        full_body = b"".join(chunks)

        allowed, rpc_id, reason = self._check_readonly_rpc_payload(full_body)
        if not allowed:
            err_payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32003, "message": reason},
                },
                ensure_ascii=False,
            ).encode("utf-8")
            await _send_plain_response(
                send,
                403,
                err_payload,
                head_only=head_only,
                content_type=b"application/json; charset=utf-8",
            )
            return

        sent_body = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": full_body, "more_body": False}
            return {"type": "http.disconnect"}

        await self.app(scope, replay_receive, send)

    async def _call_with_body_limit(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        head_only = str(scope.get("method") or "").upper() == "HEAD"
        raw_headers = scope.get("headers") or ()
        seen_cl: int | None = None
        for k, v in raw_headers:
            if isinstance(k, (bytes, bytearray)) and bytes(k).lower() == b"content-length":
                try:
                    cl_val = int(bytes(v).strip())
                except ValueError:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if cl_val < 0:
                    await _send_plain_response(send, 400, b"400 Bad Request: invalid Content-Length", head_only=head_only)
                    return
                if seen_cl is not None and seen_cl != cl_val:
                    await _send_plain_response(
                        send, 400, b"400 Bad Request: conflicting Content-Length headers", head_only=head_only
                    )
                    return
                seen_cl = cl_val
                if cl_val > self.max_body_bytes:
                    await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)
                    return

        received_bytes = 0
        body_too_large = False
        response_started = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal received_bytes, body_too_large
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                received_bytes += len(chunk)
                if received_bytes > self.max_body_bytes:
                    body_too_large = True
                    raise _BodyTooLargeError()
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if body_too_large and not response_started:
                # Suppress downstream 500 if Starlette caught _BodyTooLargeError internally
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _BodyTooLargeError:
            body_too_large = True
            if response_started:
                raise

        if body_too_large and not response_started:
            await _send_plain_response(send, 413, self._too_large_body, head_only=head_only)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        client_host = client[0] if isinstance(client, (list, tuple)) and client else ""
        is_loopback = is_loopback_host(client_host)
        raw_headers = scope.get("headers") or ()
        has_proxy_hdr = any(
            isinstance(k, (bytes, bytearray)) and bytes(k).lower() in _PROXY_HEADER_NAMES and bool(v)
            for k, v in raw_headers
        )
        path = str(scope.get("path") or "")

        # Constant-time secret verification for any /mcp or /mcp/... route (both loopback and tunnel)
        mcp_role = ""
        if scope_type == "http" and self._mcp_path_bytes and (path == "/mcp" or path.startswith("/mcp/")):
            mcp_role, rewrite_path = self._classify_mcp_auth(path, raw_headers)
            if mcp_role == "unauthorized":
                await _send_plain_response(
                    send,
                    401,
                    b"401 Unauthorized: valid Bearer token required",
                    extra_headers=[(b"www-authenticate", b'Bearer realm="mcp"')],
                )
                return
            if mcp_role not in ("full", "readonly"):
                status = 404 if (is_loopback and not has_proxy_hdr) else 403
                msg = b"404 Not Found" if status == 404 else b"403 Forbidden: remote access is restricted"
                await _send_plain_response(send, status, msg)
                return
            if rewrite_path:
                scope = dict(scope, path=self.mcp_path, raw_path=self._mcp_path_bytes)

        if is_loopback and not has_proxy_hdr:
            if scope_type == "http":
                if mcp_role == "readonly":
                    await self._call_readonly_mcp(scope, receive, send)
                else:
                    await self._call_with_body_limit(scope, receive, send)
            else:
                await self.app(scope, receive, send)
            return
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 4403})
            return
        method = str(scope.get("method") or "").upper()
        # Cloudflare Tunnel (loopback + proxy headers) may also reach the authenticated MCP endpoint
        if is_loopback and has_proxy_hdr and mcp_role in ("full", "readonly"):
            if mcp_role == "readonly":
                await self._call_readonly_mcp(scope, receive, send)
            else:
                await self._call_with_body_limit(scope, receive, send)
            return
        is_mobile_login = path.startswith("/m/") and len(path) > 3 and "/" not in path[3:]
        if method in ("GET", "HEAD") and (path in _LAN_ALLOWED_PATHS or is_mobile_login):
            await self._call_with_body_limit(scope, receive, send)
            return
        await _send_plain_response(send, 403, b"403 Forbidden: remote access is restricted")


__all__ = [
    "_BodyTooLargeError",
    "_LAN_ALLOWED_PATHS",
    "_LanReadOnlyGateMiddleware",
    "_MAX_HTTP_BODY_BYTES",
    "_PROXY_HEADER_NAMES",
    "_READONLY_ALLOWED_RPC_METHODS",
    "_RedactSecretPathFilter",
    "_SECRET_PATH_LOG_RE",
    "_send_plain_response",
]
