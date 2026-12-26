"""Adversarial regression tests for full-codebase audit fixes (Round 2)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import code_outline
import interactive_handoff
from mcp_server import diagnostics, file_utils
from mcp_server.soft_cooldown import SoftCooldownStore


REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCodeOutlineResilience(unittest.TestCase):
    def test_null_bytes_and_syntax_errors_do_not_crash(self) -> None:
        lang, syms, total = code_outline.extract_outline(Path("broken.py"), "def foo():\x00\n    pass\n")
        self.assertEqual(lang, "python")
        self.assertEqual(syms, [])
        self.assertEqual(total, 0)

        lang2, syms2, total2 = code_outline.extract_outline(Path("bad.py"), "def (:\n")
        self.assertEqual(lang2, "python")
        self.assertEqual(syms2, [])
        self.assertEqual(total2, 0)


class TestFileUtilsFsync(unittest.TestCase):
    def test_atomic_write_calls_fsync_for_replace_and_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "a.txt"
            p2 = Path(td) / "b.txt"
            with mock.patch("mcp_server.file_utils.os.fsync") as m_fsync:
                file_utils._atomic_write_text(p1, "hello", exclusive=False)
                self.assertGreaterEqual(m_fsync.call_count, 1)
                self.assertEqual(p1.read_text(encoding="utf-8"), "hello")

                m_fsync.reset_mock()
                file_utils._atomic_write_text(p2, "world", exclusive=True)
                self.assertGreaterEqual(m_fsync.call_count, 1)
                self.assertEqual(p2.read_text(encoding="utf-8"), "world")


class TestDiagnosticsLspBounds(unittest.TestCase):
    def test_oversized_content_length_and_header_rejected(self) -> None:
        client = diagnostics._SwiftLSPClient.__new__(diagnostics._SwiftLSPClient)
        client.proc = mock.MagicMock()
        client.proc.stdout.fileno.return_value = 99
        client.proc.stderr = None
        client._stderr_eof = True
        client._stderr_buf = bytearray()

        client._buf = bytearray(b"Content-Length: 999999999\r\n\r\n")
        with self.assertRaises(RuntimeError):
            client._read_message(1.0)

        client._buf = bytearray(b"X" * (70 * 1024))
        with self.assertRaises(RuntimeError):
            client._read_message(1.0)


class TestSoftCooldownWallClockRollback(unittest.TestCase):
    def test_wall_clock_rollback_clamps_remaining_until_to_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "cooldown.json"
            state_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": [
                            {
                                "backend": "gemini",
                                "account": "acct-1",
                                "count": 2,
                                "ttl_s": 120.0,
                                "last_at_epoch": 2000.0,
                                "until_epoch": 2120.0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            # Simulate wall clock rolling back by 3600 seconds
            mono = [1000.0]
            store = SoftCooldownStore(
                default_ttl_s=120.0,
                clock=lambda: mono[0],
                wall_clock=lambda: 1000.0,
                state_path=state_file,
            )
            entry = store.entries.get(("gemini", "acct-1"))
            self.assertIsNotNone(entry)
            assert entry is not None
            self.assertLessEqual(entry["until"] - mono[0], 120.0)


class TestInteractiveHandoffCaseInsensitiveClear(unittest.TestCase):
    def test_clear_session_handoff_case_insensitive_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            store_path = state_dir / "handoff.json"
            lock_path = state_dir / "handoff.lock"
            with mock.patch.object(interactive_handoff, "STATE_DIR", state_dir), \
                 mock.patch.object(interactive_handoff, "HANDOFF_FILE", store_path), \
                 mock.patch.object(interactive_handoff, "HANDOFF_LOCK_FILE", lock_path):
                interactive_handoff._write_handoff_store_unlocked(
                    {
                        "version": 1,
                        "latest_project": "MyDemoProject",
                        "projects": {"MyDemoProject": {"goal": "ship"}},
                    }
                )
                msg = interactive_handoff.clear_session_handoff("mydemoproject")
                self.assertIn("已清空项目 `MyDemoProject`", msg)
                after = interactive_handoff._read_handoff_store_unlocked()
                self.assertEqual(after.get("projects"), {})


class TestFrontendLauncherAndCdpClient(unittest.TestCase):
    def test_activity_html_xss_and_fetch_guards(self) -> None:
        html = (REPO_ROOT / "static" / "activity.html").read_text(encoding="utf-8")
        self.assertNotIn("qrWrap.innerHTML = svgMarkup", html)
        self.assertIn("data:image/svg+xml;charset=utf-8,", html)
        self.assertIn("/^#[0-9a-fA-F]{3,8}$/.test(rawColor)", html)
        self.assertIn("if (!res.ok) return;", html)

    def test_start_sh_syntax_and_pid_tracking(self) -> None:
        proc = subprocess.run(
            ["bash", "-n", str(REPO_ROOT / "start.sh")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sh_text = (REPO_ROOT / "start.sh").read_text(encoding="utf-8")
        self.assertIn('$LOCK_DIR/mcp.pid', sh_text)
        self.assertIn('$LOCK_DIR/cf.pid', sh_text)

    def test_cdp_client_sync_send_throw_cleans_pending(self) -> None:
        script = (
            "import { CdpClient } from './scripts/worker/cdp-client.mjs';\n"
            "const c = new CdpClient('ws://127.0.0.1:1');\n"
            "c.ws = { readyState: WebSocket.OPEN, send() { throw new Error('sync boom'); }, close() {} };\n"
            "let caught = '';\n"
            "try { await c.send('Runtime.evaluate', {}, 5000); } catch (e) { caught = e.message; }\n"
            "console.log(JSON.stringify({ caught, pendingSize: c.pending.size }));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["caught"], "sync boom")
        self.assertEqual(res["pendingSize"], 0)


if __name__ == "__main__":
    unittest.main()
