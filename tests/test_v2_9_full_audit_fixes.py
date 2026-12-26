"""Adversarial regression tests for full-codebase audit fixes (Round 1)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import project_memory
import remote_view
import safety
import server
import web_capture
from mcp_server import context_pack, read_cache, session_budget


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCaptureWebPageSsrf(unittest.TestCase):
    def test_ipv4_mapped_ipv6_hex_and_special_ranges_blocked(self) -> None:
        script = (
            "import { isIpDisallowed, isRequestUrlAllowed } from './scripts/capture-web-page.mjs';\n"
            "const checks = [\n"
            "  ['url_mapped_meta', await isRequestUrlAllowed('http://[::ffff:169.254.169.254]/latest/meta-data/', false), false],\n"
            "  ['url_mapped_hex', await isRequestUrlAllowed('http://[::ffff:a9fe:a9fe]/', false), false],\n"
            "  ['url_mapped_loopback_off', await isRequestUrlAllowed('http://[::ffff:127.0.0.1]/', false), false],\n"
            "  ['url_mapped_loopback_on', await isRequestUrlAllowed('http://[::ffff:127.0.0.1]/', true), true],\n"
            "  ['url_mapped_full_zero', await isRequestUrlAllowed('http://[0:0:0:0:0:ffff:7f00:1]/', false), false],\n"
            "  ['url_mapped_rfc1918', await isRequestUrlAllowed('http://[::ffff:10.0.0.1]/', false), false],\n"
            "  ['url_mapped_cgnat', await isRequestUrlAllowed('http://[::ffff:100.64.0.1]/', false), false],\n"
            "  ['url_nat64', await isRequestUrlAllowed('http://[64:ff9b::169.254.169.254]/', false), false],\n"
            "  ['url_6to4', await isRequestUrlAllowed('http://[2002:7f00:0001::]/', false), false],\n"
            "  ['url_v4compat', await isRequestUrlAllowed('http://[::169.254.169.254]/', false), false],\n"
            "  ['url_public_v6', await isRequestUrlAllowed('http://[2606:2800:220:1:248:1893:25c8:1946]/', false), true],\n"
            "  ['ip_mapped_hex_direct', isIpDisallowed('::ffff:a9fe:a9fe', false), true],\n"
            "  ['ip_link_local_zone', isIpDisallowed('fe80::1%en0', false), true],\n"
            "];\n"
            "console.log(JSON.stringify(checks));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        results = json.loads(proc.stdout.strip())
        for name, actual, expected in results:
            self.assertEqual(actual, expected, f"Failed SSRF check: {name}")


class TestWebCaptureDnsValidation(unittest.TestCase):
    def test_dual_record_dns_with_loopback_rejected(self) -> None:
        fake_infos = [
            (2, 1, 6, "", ("93.184.216.34", 80)),
            (2, 1, 6, "", ("127.0.0.1", 80)),
        ]
        with mock.patch("web_capture.socket.getaddrinfo", return_value=fake_infos):
            ok, msg, allow_loopback = web_capture.validate_capture_url("http://dual-record.example/")
        self.assertFalse(ok)
        self.assertFalse(allow_loopback)
        self.assertIn("安全拦截", msg)

    def test_non_loopback_hostname_resolving_only_to_loopback_rejected(self) -> None:
        fake_infos = [(2, 1, 6, "", ("127.0.0.1", 80))]
        with mock.patch("web_capture.socket.getaddrinfo", return_value=fake_infos):
            ok, msg, allow_loopback = web_capture.validate_capture_url("http://127.0.0.1.nip.io/")
        self.assertFalse(ok)
        self.assertFalse(allow_loopback)
        self.assertIn("安全拦截", msg)

    def test_explicit_loopback_still_allowed(self) -> None:
        ok, _, allow_loopback = web_capture.validate_capture_url("http://127.0.0.1:8080/health")
        self.assertTrue(ok)
        self.assertTrue(allow_loopback)


class TestProxyHeadersAlignment(unittest.TestCase):
    def test_tailscale_and_proxy_headers_present_everywhere(self) -> None:
        required = {
            "tailscale-user-login",
            "tailscale-user-name",
            "tailscale-user-profile-pic",
            "x-forwarded-proto",
            "true-client-ip",
            "via",
        }
        self.assertTrue(required.issubset(set(remote_view._FORBIDDEN_DIRECT_PROXY_HEADERS)))
        self.assertTrue(
            {h.encode("ascii") for h in required}.issubset(set(server._PROXY_HEADER_NAMES))
        )


class TestSafetyRmAndWindowsBypasses(unittest.TestCase):
    def test_posix_wrapper_and_shell_bypasses_blocked(self) -> None:
        cwd = Path(tempfile.gettempdir())
        dangerous = [
            "env -i rm -rf /",
            "env -u HOME rm -rf /",
            "timeout 10 rm -rf /",
            "timeout -s KILL 5 rm -rf /",
            "nice -n 5 rm -rf /",
            "exec rm -rf /",
            'sh -c "rm -rf /"',
            'bash -lc "env -i rm -rf /"',
            'eval "rm -rf /"',
            "find / -exec rm -rf {} +",
            "xargs -0 rm -rf /",
        ]
        for cmd in dangerous:
            err = safety._check_rm_segments(cmd, cwd)
            self.assertIsNotNone(err, f"Expected command to be blocked: {cmd}")

    def test_posix_safe_relative_rm_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            err = safety._check_rm_segments("env -i rm -rf ./build_cache", Path(td))
            self.assertIsNone(err)

    def test_windows_powershell_flag_and_quoted_command_bypasses_blocked(self) -> None:
        dangerous = [
            'powershell -NoProfile -NonInteractive -Command "Remove-Item -Recurse -Force C:\\"',
            'pwsh -ExecutionPolicy Bypass -WindowStyle Hidden -c "Remove-Item -Recurse C:\\Windows"',
            'cmd /d /c "rmdir /s /q C:\\Windows"',
            "powershell -NoProfile -Command Remove-Item -Recurse C:\\Windows\\System32",
        ]
        for cmd in dangerous:
            err = safety._check_windows_delete_segments(cmd)
            self.assertIsNotNone(err, f"Expected Windows command to be blocked: {cmd}")

    def test_windows_safe_project_delete_allowed(self) -> None:
        err = safety._check_windows_delete_segments(
            'powershell -NoProfile -Command "Remove-Item -Recurse C:\\Users\\dev\\myproj\\dist"'
        )
        self.assertIsNone(err)


class TestContextPackTraversal(unittest.TestCase):
    def test_codegraph_caller_outside_project_root_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            secret_file = base / "outside_secret.py"
            secret_file.write_text("TOP_SECRET_OUTSIDE_VALUE = 'do_not_leak'\n", encoding="utf-8")
            proj = base / "proj"
            proj.mkdir()
            (proj / "app.py").write_text("def target_fn():\n    return 1\n", encoding="utf-8")

            with mock.patch.object(context_pack, "has_codegraph_index", return_value=True), \
                 mock.patch.object(context_pack, "query_codegraph_callers", return_value=["../outside_secret.py:1"]):
                pack = context_pack.build_context_pack(
                    proj,
                    symbols=["target_fn"],
                    entry_files=[proj / "app.py"],
                    include_callers=True,
                    auto_init_graph=False,
                )
            self.assertNotIn("TOP_SECRET_OUTSIDE_VALUE", pack.get("text", ""))


class TestProjectMemoryFdDoubleClose(unittest.TestCase):
    def test_fd_not_double_closed_when_read_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "mem.md"
            f.write_text("# Memory\nhello\n", encoding="utf-8")
            entry = project_memory.MemoryEntry(
                memory_id="web-ai-memory:mem",
                title="mem",
                summary="",
                source="web-ai-memory",
                tags=(),
                updated_at="2026-01-01",
                file_path=f,
            )

            closed_fds: list[int] = []
            real_close = os.close

            class FailingReader:
                def __init__(self, owned_fd: int) -> None:
                    self._fd = owned_fd

                def __enter__(self) -> "FailingReader":
                    return self

                def __exit__(self, *args: object) -> None:
                    real_close(self._fd)

                def read(self, _n: int = -1) -> bytes:
                    raise OSError("simulated read failure")

            def tracking_close(fd: int) -> None:
                closed_fds.append(fd)
                real_close(fd)

            with mock.patch("project_memory.os.fdopen", side_effect=lambda fd, mode: FailingReader(fd)), \
                 mock.patch("project_memory.os.close", side_effect=tracking_close):
                with self.assertRaises(OSError):
                    project_memory.read_memory_content(entry)

            self.assertEqual(closed_fds, [], "os.close(fd) must not be called after os.fdopen took ownership")


class TestServerHandoffAndReadonly(unittest.TestCase):
    def test_handoff_prepare_scopes_reset_to_target_session(self) -> None:
        session_budget.reset_session_budget()
        read_cache.reset_read_cache()
        try:
            session_budget.record_session_tool_output("sess-A", output_bytes=1024, gate_sid="sess-A")
            session_budget.record_session_tool_output("sess-B", output_bytes=2048, gate_sid="sess-B")

            class FakeRequest:
                headers = {}

                async def json(self) -> dict[str, str]:
                    return {"title": "test", "session_id": "sess-A"}

            with mock.patch.object(server, "_is_allowed_watcher_bridge_request", return_value=True), \
                 mock.patch.object(server, "auto_save_compact_handoff", return_value=True):
                resp = asyncio.run(server.activity_watcher_handoff_prepare(FakeRequest()))  # type: ignore[arg-type]

            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("sess-A", session_budget._SESSIONS)
            self.assertIn("sess-B", session_budget._SESSIONS)
            self.assertEqual(session_budget._SESSIONS["sess-B"]["bytes"], 2048)
        finally:
            session_budget.reset_session_budget()
            read_cache.reset_read_cache()

    def test_activity_events_readonly_redacts_sensitive_fields(self) -> None:
        class FakeRequest:
            headers = {}
            query_params = {"only_mutations": "1", "only_errors": "0", "session_id": "all"}

        with mock.patch.object(server, "is_local_only_request", return_value=False), \
             mock.patch.object(server, "is_authorized_lan_editor", return_value=False), \
             mock.patch.object(server, "is_authorized_readonly_viewer", return_value=True), \
             mock.patch.object(server, "_get_running_bg_jobs_summary", return_value=[{"job_id": "bg-1", "command": "secret_cmd"}]), \
             mock.patch.object(server, "_get_pending_approvals_summary", return_value=[{"id": "ap-1", "command": "sudo x"}]), \
             mock.patch.object(server, "get_watcher_snapshot", return_value={"connected": True, "paused": False, "active_url": "https://private.example"}):
            resp = asyncio.run(server.activity_events(FakeRequest()))  # type: ignore[arg-type]

        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(body["read_only_view"])
        self.assertEqual(body["running_jobs"], [])
        self.assertEqual(body["pending_approvals"], [])
        self.assertEqual(body["watcher"], {"connected": True, "paused": False})


if __name__ == "__main__":
    unittest.main()
