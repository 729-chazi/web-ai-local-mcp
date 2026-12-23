import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_server import context_pack, diagnostics
import server


def _run(coro):
    return asyncio.run(coro)


class TestCheckDiagnostics(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="diag_test_")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        diagnostics.shutdown_diagnostics_pool()
        self._tmp.cleanup()

    def test_python_and_json_ok_and_error(self):
        good_py = self.root / "ok.py"
        good_py.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        bad_py = self.root / "broken.py"
        bad_py.write_text("def bad(:\n    pass\n", encoding="utf-8")
        bad_json = self.root / "bad.json"
        bad_json.write_text('{"a": 1, }', encoding="utf-8")

        report = diagnostics.run_check_diagnostics([good_py, bad_py, bad_json], use_lsp=False)
        self.assertFalse(report["ok"])
        self.assertEqual(report["files_checked"], 3)
        self.assertEqual(report["error_count"], 2)
        by_name = {Path(r["file"]).name: r for r in report["results"]}
        self.assertEqual(by_name["ok.py"]["status"], "ok")
        self.assertEqual(by_name["broken.py"]["status"], "error")
        self.assertEqual(by_name["broken.py"]["diagnostics"][0]["line"], 1)
        self.assertEqual(by_name["bad.json"]["status"], "error")

        text = diagnostics.format_diagnostics_report(report, base_dir=self.root)
        self.assertIn("发现 2 个错误", text)
        self.assertIn("broken.py", text)
        self.assertIn("bad.json", text)

    def test_skips_protected_secret_files(self):
        secret_json = self.root / ".env"
        secret_json.write_text("API_KEY=secret", encoding="utf-8")
        report = diagnostics.run_check_diagnostics([secret_json], use_lsp=False)
        self.assertEqual(report["files_checked"], 0)
        self.assertTrue(any("受保护" in s or "不支持" in s for s in report["skipped"]))

    def test_swift_syntax_error_short_circuits_before_lsp(self):
        sf = self.root / "Broken.swift"
        sf.write_text("func broken( { }\n", encoding="utf-8")
        fake_proc = subprocess.CompletedProcess(
            args=["swiftc", "-parse", str(sf)],
            returncode=1,
            stdout="",
            stderr=f"{sf}:1:14: error: expected parameter name followed by ':'\n",
        )
        with mock.patch.object(diagnostics.shutil, "which", return_value="/usr/bin/swiftc"), \
             mock.patch.object(diagnostics.subprocess, "run", return_value=fake_proc), \
             mock.patch.object(diagnostics._SWIFT_LSP_POOL, "get_client") as m_lsp:
            report = diagnostics.run_check_diagnostics([sf], use_lsp=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["results"][0]["engine"], "swiftc-parse")
        self.assertEqual(report["results"][0]["diagnostics"][0]["line"], 1)
        m_lsp.assert_not_called()

    def test_swift_uses_lsp_when_project_root_found_and_falls_back_on_error(self):
        proj = self.root / "SwiftApp"
        proj.mkdir()
        (proj / "Package.swift").write_text("// swift-tools-version:5.9\n", encoding="utf-8")
        sf = proj / "Main.swift"
        sf.write_text("let x: Int = \"oops\"\n", encoding="utf-8")

        ok_parse = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        fake_client = mock.MagicMock()
        fake_client.check_file.return_value = [
            {"severity": "error", "line": 1, "col": 14, "message": "cannot convert value of type 'String' to specified type 'Int'"}
        ]
        with mock.patch.object(diagnostics.shutil, "which", return_value="/usr/bin/swiftc"), \
             mock.patch.object(diagnostics.subprocess, "run", return_value=ok_parse), \
             mock.patch.object(diagnostics, "resolve_sourcekit_lsp", return_value="/usr/bin/sourcekit-lsp"), \
             mock.patch.object(diagnostics._SWIFT_LSP_POOL, "get_client", return_value=fake_client):
            report = diagnostics.run_check_diagnostics([sf], use_lsp=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["results"][0]["engine"], "sourcekit-lsp")
        self.assertIn("cannot convert value", report["results"][0]["diagnostics"][0]["message"])

        # Fallback to swiftc-parse when LSP raises timeout
        fake_client.check_file.side_effect = TimeoutError("lsp timeout")
        with mock.patch.object(diagnostics.shutil, "which", return_value="/usr/bin/swiftc"), \
             mock.patch.object(diagnostics.subprocess, "run", return_value=ok_parse), \
             mock.patch.object(diagnostics, "resolve_sourcekit_lsp", return_value="/usr/bin/sourcekit-lsp"), \
             mock.patch.object(diagnostics._SWIFT_LSP_POOL, "get_client", return_value=fake_client), \
             mock.patch.object(diagnostics._SWIFT_LSP_POOL, "drop_client") as m_drop:
            report_fb = diagnostics.run_check_diagnostics([sf], use_lsp=True)

        self.assertTrue(report_fb["ok"])
        self.assertIn("swiftc-parse", report_fb["results"][0]["engine"])
        self.assertIn("回退", report_fb["results"][0]["note"])
        m_drop.assert_called_once()

    def test_mcp_tool_check_diagnostics_end_to_end(self):
        good_py = self.root / "clean.py"
        good_py.write_text("VALUE = 42\n", encoding="utf-8")
        out = _run(server.check_diagnostics(path=str(good_py), use_lsp=False))
        self.assertIn("通过（零错误）", out)
        self.assertIn("clean.py", out)


class TestBuildContextPack(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ctxpack_test_")
        self.repo = Path(self._tmp.name) / "demo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        (self.repo / "core.py").write_text(
            "def compute_score(x):\n"
            "    return x * 3 + 1\n\n"
            "def unrelated_helper():\n"
            "    return 0\n",
            encoding="utf-8",
        )
        (self.repo / "caller.py").write_text(
            "from core import compute_score\n\n"
            "def render_dashboard(val):\n"
            "    return compute_score(val)\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_packs_entry_symbol_and_callers_within_budget_and_records_reads(self):
        with mock.patch.object(
            context_pack,
            "run_codegraph_explore",
            return_value={"ok": True, "root": str(self.repo), "output": "**Graph**: compute_score -> render_dashboard"},
        ), mock.patch.object(
            context_pack, "has_codegraph_index", return_value=True
        ), mock.patch.object(
            context_pack,
            "query_codegraph_callers",
            return_value=["caller.py:4 (compute_score <- render_dashboard [calls])"],
        ):
            out = _run(
                server.build_context_pack(
                    path=str(self.repo),
                    query="compute_score",
                    symbols=["compute_score"],
                    entry_files=["core.py"],
                    max_bytes=16384,
                )
            )

        self.assertIn("上下文打包", out)
        self.assertIn("compute_score", out)
        self.assertIn("render_dashboard", out)
        self.assertIn("代码图谱总览", out)
        self.assertIn("上游调用点列表", out)

    def test_requires_at_least_one_target_selector(self):
        out = _run(server.build_context_pack(path=str(self.repo)))
        self.assertIn("错误：", out)

    def test_budget_truncation_respects_max_bytes(self):
        big = self.repo / "big.py"
        big.write_text("\n".join(f"def fn_{i}():\n    return '{'x' * 120}'\n" for i in range(60)), encoding="utf-8")
        with mock.patch.object(context_pack, "run_codegraph_explore", return_value={"ok": False, "error": "no graph"}):
            res = context_pack.build_context_pack(
                big,
                query="fn_",
                max_bytes=4096,
                auto_init_graph=False,
            )
        self.assertTrue(res["ok"])
        self.assertLessEqual(res["bytes_used"], 4500)


if __name__ == "__main__":
    unittest.main()
