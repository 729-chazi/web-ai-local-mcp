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

import code_graph
from orchestrator import sibling_radar
import server


def _run(coro):
    return asyncio.run(coro)


class TestCodeGraphBridge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "demo-repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        (self.repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_mcp_tool_registered_with_read_only_annotations(self):
        tools = _run(server.mcp.list_tools())
        by_name = {t.name: t for t in tools}
        self.assertIn("codegraph_explore", by_name)
        ann = by_name["codegraph_explore"].annotations
        self.assertIsNotNone(ann)
        self.assertTrue(ann.read_only_hint)
        self.assertFalse(ann.destructive_hint)

    def test_explore_uses_existing_index_and_redacts_secrets(self):
        db = self.repo / ".codegraph" / "codegraph.db"
        db.parent.mkdir()
        db.write_bytes(b"sqlite")

        fake_out = "**Exploration: greet**\nFound 1 symbol\nsecret=super-secret-token-value"
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_out, stderr="")
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/usr/local/bin/node", "/abs/npm-shim.js"]), \
             mock.patch.object(code_graph.subprocess, "run", return_value=fake_proc) as m_run, \
             mock.patch.object(code_graph, "redact_secrets", side_effect=lambda s: s.replace("super-secret-token-value", "<MASKED>")) as m_redact:
            res = code_graph.run_codegraph_explore(self.repo, "greet", max_files=3)

        self.assertTrue(res["ok"])
        self.assertFalse(res["auto_initialized"])
        self.assertIn("Exploration: greet", res["output"])
        self.assertNotIn("super-secret-token-value", res["output"])
        self.assertIn("<MASKED>", res["output"])
        m_redact.assert_called()
        called_cmd = m_run.call_args[0][0]
        self.assertEqual(called_cmd[:5], ["/usr/local/bin/node", "/abs/npm-shim.js", "explore", "-p", str(self.repo.resolve())])

    def test_explore_lazy_auto_init_on_unindexed_git_repo(self):
        def fake_run(cmd, **kwargs):
            if "init" in cmd:
                db = self.repo / ".codegraph" / "codegraph.db"
                db.parent.mkdir(exist_ok=True)
                db.write_bytes(b"sqlite")
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="initialized", stderr="")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="**Exploration: greet**\n", stderr="")

        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", side_effect=fake_run) as m_run:
            res = code_graph.run_codegraph_explore(self.repo, "greet", auto_init=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res["auto_initialized"])
        self.assertEqual(m_run.call_count, 2)
        self.assertIn("--local-only", m_run.call_args_list[0][0][0])

    def test_explore_timeout_returns_fallback_hint(self):
        db = self.repo / ".codegraph" / "codegraph.db"
        db.parent.mkdir()
        db.write_bytes(b"sqlite")

        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="codegraph", timeout=5)):
            res = code_graph.run_codegraph_explore(self.repo, "greet", timeout_s=5)

        self.assertFalse(res["ok"])
        self.assertIn("超时", res["error"])
        self.assertIn("search_files", res["error"])

    def test_explore_skips_auto_init_outside_git_repo(self):
        non_git = Path(self._tmp.name) / "plain-dir"
        non_git.mkdir()
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]):
            res = code_graph.run_codegraph_explore(non_git, "greet", auto_init=True)
        self.assertFalse(res["ok"])
        self.assertIn("Git", res["error"])

    def test_sibling_radar_prefers_codegraph_then_falls_back_to_git_grep(self):
        db = self.repo / ".codegraph" / "codegraph.db"
        db.parent.mkdir()
        db.write_bytes(b"sqlite")
        target = self.repo / "app.py"

        payload = {
            "callers": [
                {
                    "name": "renderHome",
                    "filePath": "ui/home.py",
                    "startLine": 10,
                    "lines": [18],
                    "relationships": ["calls"],
                },
                {
                    "name": "selfCall",
                    "filePath": "app.py",
                    "startLine": 1,
                    "lines": [2],
                    "relationships": ["calls"],
                },
            ]
        }
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(payload), stderr="")
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", return_value=fake_proc), \
             mock.patch.object(sibling_radar, "_git_grep_callsites") as m_grep, \
             mock.patch.object(sibling_radar, "_match_project_pitfalls", return_value=[]):
            hint = sibling_radar.build_sibling_radar_hint(target, ["greet"])

        self.assertIn("[同源雷达 · 代码图谱调用点]", hint)
        self.assertIn("ui/home.py:18 (greet <- renderHome [calls])", hint)
        self.assertNotIn("app.py:2", hint)
        m_grep.assert_not_called()

        # On timeout, must smoothly fall back to git grep
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="codegraph", timeout=2)), \
             mock.patch.object(sibling_radar, "_git_grep_callsites", return_value=["cli.py:9 (greet) greet()"]) as m_grep2, \
             mock.patch.object(sibling_radar, "_match_project_pitfalls", return_value=[]):
            hint2 = sibling_radar.build_sibling_radar_hint(target, ["greet"])

        self.assertIn("[同源雷达 · 跨文件调用点]", hint2)
        self.assertIn("cli.py:9 (greet) greet()", hint2)
        m_grep2.assert_called_once()

    def test_safe_init_root_rejects_root_and_home(self):
        self.assertFalse(code_graph._is_safe_init_root(Path("/")))
        self.assertFalse(code_graph._is_safe_init_root(Path.home()))
        self.assertTrue(code_graph._is_safe_init_root(self.repo))

    def test_query_callers_skips_subprocess_when_unindexed_and_normalizes_self_path(self):
        target = self.repo / "app.py"
        with mock.patch.object(code_graph.subprocess, "run") as m_run:
            res = code_graph.query_codegraph_callers(self.repo, target, ["greet"])
        self.assertIsNone(res)
        m_run.assert_not_called()

        db = self.repo / ".codegraph" / "codegraph.db"
        db.parent.mkdir()
        db.write_bytes(b"sqlite")
        payload = {"callers": [{"name": "selfRef", "filePath": "./app.py", "startLine": 1, "lines": [1]}]}
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(payload), stderr="")
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", return_value=fake_proc):
            res2 = code_graph.query_codegraph_callers(self.repo, target, ["greet"])
        # 正常查完且确实无外部调用时应返回空列表 []，不与失败/未索引的 None 混淆
        self.assertEqual(res2, [])

        # sibling_radar 收到空列表 [] 时不应多余触发 git grep 文本回退
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", return_value=fake_proc), \
             mock.patch.object(sibling_radar, "_git_grep_callsites") as m_grep, \
             mock.patch.object(sibling_radar, "_match_project_pitfalls", return_value=[]):
            hint_empty = sibling_radar.build_sibling_radar_hint(target, ["greet"])
        self.assertEqual(hint_empty, "")
        m_grep.assert_not_called()

        # 退出码 0 但返回缺少 callers 或含 error 的异常 JSON 时返回 None 并回退到 git grep
        bad_payload_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout='{"error":"db busy"}', stderr="")
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", return_value=bad_payload_proc):
            self.assertIsNone(code_graph.query_codegraph_callers(self.repo, target, ["greet"]))

        # 命令返回非零退出码时返回 None，并平滑回退到 git grep
        err_proc = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="db locked")
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", return_value=err_proc), \
             mock.patch.object(sibling_radar, "_git_grep_callsites", return_value=["cli.py:9 (greet) greet()"]) as m_grep_err, \
             mock.patch.object(sibling_radar, "_match_project_pitfalls", return_value=[]):
            hint_err = sibling_radar.build_sibling_radar_hint(target, ["greet"])
        self.assertIn("[同源雷达 · 跨文件调用点]", hint_err)
        m_grep_err.assert_called_once()

    def test_explore_truncates_48kb_and_separates_flag_like_query(self):
        db = self.repo / ".codegraph" / "codegraph.db"
        db.parent.mkdir()
        db.write_bytes(b"sqlite")
        big_out = "A" * (60 * 1024)
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=big_out, stderr="")
        with mock.patch.object(code_graph, "resolve_codegraph_command", return_value=["/abs/codegraph"]), \
             mock.patch.object(code_graph.subprocess, "run", return_value=fake_proc) as m_run:
            res = code_graph.run_codegraph_explore(self.repo, "--help")
        self.assertTrue(res["ok"])
        self.assertIn("48 KB 上限", res["output"])
        cmd = m_run.call_args[0][0]
        self.assertEqual(cmd[-2:], ["--", "--help"])


if __name__ == "__main__":
    unittest.main()
