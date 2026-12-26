"""Unit tests for minimal-privilege runtime code sync (mcp_server/runtime_sync.py)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server.runtime_sync import RUNTIME_SYNC_ALLOWLIST, sync_runtime_files


class TestRuntimeSync(unittest.TestCase):
    def _make_pair(self, tmpdir: str) -> tuple[Path, Path]:
        src = Path(tmpdir) / "source_repo"
        dst = Path(tmpdir) / "runtime_dir"
        src.mkdir()
        dst.mkdir()
        (src / "server.py").write_text("SERVER_VERSION = '2.8.4'\n", encoding="utf-8")
        (dst / "server.py").write_text("SERVER_VERSION = '2.8.3'\n", encoding="utf-8")
        return src, dst

    def test_disabled_when_env_unset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            _, dst = self._make_pair(tmpdir)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LOCAL_MCP_SYNC_SOURCE_DIR", None)
                res = sync_runtime_files(dst)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "sync_source_not_configured")

    def test_rejects_same_directory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src, _ = self._make_pair(tmpdir)
            res = sync_runtime_files(src, source_dir=str(src))
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "source_invalid")

    def test_rejects_secrets_launchers_and_traversal(self):
        for forbidden in (
            ".env",
            ".env.secrets",
            ".mcp_secret",
            "AGENTS.md",
            "start.sh",
            "start.ps1",
            "start.bat",
            "../outside.py",
            "/etc/passwd",
        ):
            self.assertNotIn(forbidden, RUNTIME_SYNC_ALLOWLIST)
        with tempfile.TemporaryDirectory() as tmpdir:
            src, dst = self._make_pair(tmpdir)
            for forbidden in (".env", ".mcp_secret", "start.sh", "../server.py"):
                res = sync_runtime_files(dst, source_dir=str(src), requested_files=[forbidden])
                self.assertFalse(res["ok"], forbidden)
                self.assertEqual(res["error"], "invalid_file", forbidden)

    def test_syncs_changed_files_and_skips_unchanged(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src, dst = self._make_pair(tmpdir)
            (src / "headless_resume.py").write_text("X = 2\n", encoding="utf-8")
            (dst / "headless_resume.py").write_text("X = 2\n", encoding="utf-8")
            (src / "scripts").mkdir()
            (src / "scripts" / "headless-resume-worker.mjs").write_text("const ok = 1;\n", encoding="utf-8")
            (dst / ".env").write_text("SECRET=keep\n", encoding="utf-8")

            res = sync_runtime_files(
                dst,
                source_dir=str(src),
                requested_files=["server.py", "headless_resume.py", "scripts/headless-resume-worker.mjs"],
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["updated"], ["server.py", "scripts/headless-resume-worker.mjs"])
            self.assertEqual(res["unchanged"], ["headless_resume.py"])
            self.assertEqual((dst / "server.py").read_text(encoding="utf-8"), "SERVER_VERSION = '2.8.4'\n")
            self.assertEqual(
                (dst / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8"),
                "const ok = 1;\n",
            )
            self.assertEqual((dst / ".env").read_text(encoding="utf-8"), "SECRET=keep\n")

    def test_syntax_error_blocks_all_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src, dst = self._make_pair(tmpdir)
            (src / "headless_resume.py").write_text("def broken(:\n", encoding="utf-8")
            (dst / "headless_resume.py").write_text("OK = True\n", encoding="utf-8")

            res = sync_runtime_files(
                dst,
                source_dir=str(src),
                requested_files=["server.py", "headless_resume.py"],
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "syntax_error")
            # Neither server.py nor headless_resume.py should have been modified
            self.assertEqual((dst / "server.py").read_text(encoding="utf-8"), "SERVER_VERSION = '2.8.3'\n")
            self.assertEqual((dst / "headless_resume.py").read_text(encoding="utf-8"), "OK = True\n")

    def test_mjs_syntax_error_blocks_all_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src, dst = self._make_pair(tmpdir)
            (src / "scripts").mkdir()
            (src / "scripts" / "headless-resume-worker.mjs").write_text("function broken( {\n", encoding="utf-8")
            res = sync_runtime_files(
                dst,
                source_dir=str(src),
                requested_files=["server.py", "scripts/headless-resume-worker.mjs"],
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "syntax_error")
            self.assertEqual((dst / "server.py").read_text(encoding="utf-8"), "SERVER_VERSION = '2.8.3'\n")
            self.assertFalse((dst / "scripts" / "headless-resume-worker.mjs").exists())

    def test_rejects_symlink_source_and_destination(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src, dst = self._make_pair(tmpdir)
            outside = Path(tmpdir) / "outside.py"
            outside.write_text("X = 1\n", encoding="utf-8")
            (src / "headless_resume.py").symlink_to(outside)
            res = sync_runtime_files(dst, source_dir=str(src), requested_files=["headless_resume.py"])
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "unsafe_path")

            (src / "headless_resume.py").unlink()
            (src / "headless_resume.py").write_text("X = 2\n", encoding="utf-8")
            (dst / "headless_resume.py").symlink_to(outside)
            res2 = sync_runtime_files(dst, source_dir=str(src), requested_files=["headless_resume.py"])
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["error"], "unsafe_path")
            self.assertEqual(outside.read_text(encoding="utf-8"), "X = 1\n")

    def test_dry_run_reports_changes_without_writing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src, dst = self._make_pair(tmpdir)
            res = sync_runtime_files(dst, source_dir=str(src), requested_files=["server.py"], dry_run=True)
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["updated"], ["server.py"])
            self.assertEqual((dst / "server.py").read_text(encoding="utf-8"), "SERVER_VERSION = '2.8.3'\n")

    def test_controlled_subdir_rules_sync_new_modules_and_block_abuse(self):
        from mcp_server.runtime_sync import is_allowed_sync_relpath, iter_runtime_python_files

        for allowed in (
            "mcp_server/soft_cooldown.py",
            "orchestrator/new_rule.py",
            "scripts/worker/cdp-client.mjs",
        ):
            self.assertTrue(is_allowed_sync_relpath(allowed), allowed)

        for forbidden in (
            "mcp_server/.env",
            "mcp_server/.hidden.py",
            "mcp_server/sub/nested.py",
            "scripts/worker/hack.sh",
            "scripts/worker/../evil.mjs",
            "scripts/worker/nested/a.mjs",
        ):
            self.assertFalse(is_allowed_sync_relpath(forbidden), forbidden)

        with tempfile.TemporaryDirectory() as tmpdir:
            src, dst = self._make_pair(tmpdir)
            (src / "mcp_server").mkdir()
            (src / "mcp_server" / "soft_cooldown.py").write_text("TTL = 600\n", encoding="utf-8")
            (src / "scripts" / "worker").mkdir(parents=True)
            (src / "scripts" / "worker" / "cdp-client.mjs").write_text("export const ok = true;\n", encoding="utf-8")

            res = sync_runtime_files(dst, source_dir=str(src))
            self.assertTrue(res["ok"], res)
            self.assertIn("mcp_server/soft_cooldown.py", res["updated"])
            self.assertIn("scripts/worker/cdp-client.mjs", res["updated"])
            self.assertEqual((dst / "mcp_server" / "soft_cooldown.py").read_text(encoding="utf-8"), "TTL = 600\n")
            self.assertEqual(
                (dst / "scripts" / "worker" / "cdp-client.mjs").read_text(encoding="utf-8"),
                "export const ok = true;\n",
            )

            py_files = {p.relative_to(dst).as_posix() for p in iter_runtime_python_files(dst)}
            self.assertIn("server.py", py_files)
            self.assertIn("mcp_server/soft_cooldown.py", py_files)


if __name__ == "__main__":
    unittest.main()
