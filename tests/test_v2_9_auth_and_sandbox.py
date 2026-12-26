"""Unit and live macOS Seatbelt adversarial tests for Bearer/read-only auth and workspace sandbox (Batch 5)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import sandbox_mac
import server


async def _invoke_asgi(
    app,
    *,
    method: str = "POST",
    path: str = "/mcp",
    headers: list[tuple[bytes, bytes]] | None = None,
    body: bytes = b"",
    client: tuple[str, int] = ("127.0.0.1", 12345),
) -> tuple[int, dict[bytes, bytes], bytes]:
    sent_req = False

    async def receive():
        nonlocal sent_req
        if not sent_req:
            sent_req = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status = 0
    resp_headers: dict[bytes, bytes] = {}
    resp_chunks: list[bytes] = []

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            resp_headers.update({bytes(k).lower(): bytes(v) for k, v in msg.get("headers") or ()})
        elif msg["type"] == "http.response.body":
            resp_chunks.append(msg.get("body") or b"")

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("utf-8"),
        "headers": headers or [],
        "client": client,
    }
    await app(scope, receive, send)
    return status, resp_headers, b"".join(resp_chunks)


class TestBearerAndReadOnlyAuthMiddleware(unittest.TestCase):
    def setUp(self) -> None:
        self.received_scopes: list[dict] = []
        self.received_bodies: list[bytes] = []

        async def echo_app(scope, receive, send):
            self.received_scopes.append(dict(scope))
            chunks = []
            while True:
                msg = await receive()
                if msg.get("type") == "http.request":
                    chunks.append(msg.get("body") or b"")
                    if not msg.get("more_body", False):
                        break
                else:
                    break
            self.received_bodies.append(b"".join(chunks))
            payload = b'{"ok":true}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())],
                }
            )
            await send({"type": "http.response.body", "body": payload, "more_body": False})

        self.secret = "full_secret_token_1234567890"
        self.ro_secret = "readonly_secret_token_987654"
        self.middleware = server._LanReadOnlyGateMiddleware(
            echo_app,
            mcp_path=f"/mcp/{self.secret}",
            secret=self.secret,
            readonly_secret=self.ro_secret,
        )

    def test_mcp_bearer_full_secret_rewrites_and_forwards_for_loopback_and_tunnel(self):
        for hdrs in (
            [(b"authorization", f"Bearer {self.secret}".encode())],
            [
                (b"authorization", f"bearer {self.secret}".encode()),
                (b"cf-connecting-ip", b"203.0.113.10"),
            ],
        ):
            status, _, body = asyncio.run(
                _invoke_asgi(self.middleware, path="/mcp", headers=hdrs, body=b'{"jsonrpc":"2.0","method":"ping"}')
            )
            self.assertEqual(status, 200)
            self.assertEqual(body, b'{"ok":true}')
            self.assertEqual(self.received_scopes[-1]["path"], f"/mcp/{self.secret}")

    def test_mcp_missing_or_wrong_bearer_returns_401(self):
        for hdrs in ([], [(b"authorization", b"Bearer wrong_token")], [(b"authorization", b"Basic abc")]):
            status, resp_hdrs, _ = asyncio.run(_invoke_asgi(self.middleware, path="/mcp", headers=hdrs))
            self.assertEqual(status, 401)
            self.assertIn(b"www-authenticate", resp_hdrs)

    def test_legacy_secret_url_still_works_and_wrong_url_keeps_404_403(self):
        status, _, _ = asyncio.run(_invoke_asgi(self.middleware, path=f"/mcp/{self.secret}"))
        self.assertEqual(status, 200)

        s_local, _, _ = asyncio.run(_invoke_asgi(self.middleware, path="/mcp/wrong_secret"))
        self.assertEqual(s_local, 404)

        s_tunnel, _, _ = asyncio.run(
            _invoke_asgi(self.middleware, path="/mcp/wrong_secret", headers=[(b"cf-connecting-ip", b"203.0.113.10")])
        )
        self.assertEqual(s_tunnel, 403)

    def test_readonly_token_allows_readonly_tools_and_blocks_mutating_tools_fail_closed(self):
        ro_headers = [(b"authorization", f"Bearer {self.ro_secret}".encode())]

        # Allowed: tools/list and read_file
        for payload in (
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_file", "arguments": {}}},
        ):
            status, _, _ = asyncio.run(
                _invoke_asgi(self.middleware, path="/mcp", headers=ro_headers, body=json.dumps(payload).encode())
            )
            self.assertEqual(status, 200)

        # Blocked: write_file, run_command, malformed JSON, mixed batch with 1 forbidden call
        for bad_body in (
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "write_file"}}).encode(),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "run_command"}}).encode(),
            json.dumps(
                [
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "read_file"}},
                    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "edit_file"}},
                ]
            ).encode(),
            b"not-valid-json",
        ):
            before = len(self.received_scopes)
            status, _, body = asyncio.run(
                _invoke_asgi(self.middleware, path="/mcp", headers=ro_headers, body=bad_body)
            )
            self.assertEqual(status, 403)
            self.assertEqual(len(self.received_scopes), before, "Forbidden read-only call must never reach app")
            err = json.loads(body.decode("utf-8"))
            self.assertEqual(err["error"]["code"], -32003)


class TestMacSandboxEnvPriorityAndWorkspaceMode(unittest.TestCase):
    def test_env_var_takes_precedence_over_sandbox_config_json(self):
        orig_enabled, orig_loaded = sandbox_mac._ENABLED, sandbox_mac._LOADED
        try:
            with (
                patch.object(sandbox_mac, "_read_config_safe", return_value={"enabled": False}),
                patch.dict(os.environ, {"MCP_MAC_SANDBOX": "1"}, clear=False),
            ):
                sandbox_mac._ENABLED = False
                sandbox_mac._LOADED = False
                sandbox_mac._load_config_locked()
                self.assertTrue(sandbox_mac._ENABLED)

            with (
                patch.object(sandbox_mac, "_read_config_safe", return_value={"enabled": True}),
                patch.dict(os.environ, {"MCP_MAC_SANDBOX": "0"}, clear=False),
            ):
                sandbox_mac._ENABLED = True
                sandbox_mac._LOADED = False
                sandbox_mac._load_config_locked()
                self.assertFalse(sandbox_mac._ENABLED)
        finally:
            sandbox_mac._ENABLED, sandbox_mac._LOADED = orig_enabled, orig_loaded

    def test_workspace_profile_rejects_empty_or_root_workspace(self):
        with self.assertRaises(ValueError):
            sandbox_mac.build_seatbelt_profile(mode="workspace", workspace_dir="")
        with self.assertRaises(ValueError):
            sandbox_mac.build_seatbelt_profile(mode="workspace", workspace_dir="/")

    @unittest.skipUnless(sys.platform == "darwin" and sandbox_mac.is_sandbox_supported(), "macOS sandbox-exec required")
    def test_live_seatbelt_workspace_mode_blocks_outside_writes_and_git_hooks(self):
        with (
            tempfile.TemporaryDirectory(prefix="sb-ws-inside-") as ws_dir,
            tempfile.TemporaryDirectory(prefix="sb-ws-outside-") as outside_dir,
        ):
            # Place outside_dir under $HOME to ensure it isn't under /tmp or /var/folders
            home_outside = Path.home() / f".sb_adversarial_test_{os.getpid()}"
            home_outside.mkdir(exist_ok=True)
            try:
                git_hooks = Path(ws_dir) / ".git" / "hooks"
                git_hooks.mkdir(parents=True, exist_ok=True)

                profile = sandbox_mac.build_seatbelt_profile(mode="workspace", workspace_dir=ws_dir)

                # 1) Write INSIDE workspace MUST succeed
                inside_file = Path(ws_dir) / "allowed.txt"
                r_ok = subprocess.run(
                    [sandbox_mac._SANDBOX_EXEC_BIN, "-p", profile, "--", "/bin/sh", "-c", f'echo ok > "{inside_file}"'],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(r_ok.returncode, 0, msg=f"Write inside workspace failed: {r_ok.stderr}")
                self.assertEqual(inside_file.read_text(encoding="utf-8").strip(), "ok")

                # 2) Write OUTSIDE workspace (under $HOME) MUST be kernel-blocked (EPERM)
                outside_file = home_outside / "escaped.txt"
                r_escape = subprocess.run(
                    [
                        sandbox_mac._SANDBOX_EXEC_BIN,
                        "-p",
                        profile,
                        "--",
                        "/bin/sh",
                        "-c",
                        f'echo pwned > "{outside_file}"',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertNotEqual(r_escape.returncode, 0, msg="Write outside workspace must be blocked by Seatbelt")
                self.assertFalse(outside_file.exists())

                # 3) Write to .git/hooks INSIDE workspace MUST STILL be kernel-blocked
                hook_file = git_hooks / "pre-commit"
                r_hook = subprocess.run(
                    [
                        sandbox_mac._SANDBOX_EXEC_BIN,
                        "-p",
                        profile,
                        "--",
                        "/bin/sh",
                        "-c",
                        f'echo evil > "{hook_file}"',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertNotEqual(r_hook.returncode, 0, msg="Write to .git/hooks inside workspace must be blocked")
                self.assertFalse(hook_file.exists())
            finally:
                try:
                    for child in home_outside.iterdir():
                        child.unlink(missing_ok=True)
                    home_outside.rmdir()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
