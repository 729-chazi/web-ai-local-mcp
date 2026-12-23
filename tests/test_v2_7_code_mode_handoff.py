import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_server import code_mode, session_budget
from orchestrator.guard import make_project_session_id
import server


def _run(coro):
    return asyncio.run(coro)


def _make_bridge_req(path: str, body_obj: dict):
    from starlette.requests import Request

    raw_body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:8765"),
            (b"origin", b"https://gemini.google.com"),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8765),
        "path_params": {},
    }
    sent = False

    async def _receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    return Request(scope, _receive)


class TestReadonlyCodeMode(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="codemode_test_")
        self.root = Path(self._tmp.name)
        (self.root / "a.py").write_text("def foo():\n    return 'ALPHA'\n", encoding="utf-8")
        (self.root / "b.py").write_text("def bar():\n    return 'BETA'\n", encoding="utf-8")
        (self.root / ".env").write_text("SECRET_KEY=super_secret_12345\n", encoding="utf-8")

    def tearDown(self):
        code_mode.shutdown_code_mode_pool()
        self._tmp.cleanup()

    def test_multi_step_readonly_aggregation_in_monty_sandbox(self):
        self.assertTrue(code_mode.is_code_mode_available(), "pydantic-monty must be available in test venv")
        script = (
            "files = list_files('', recursive=True)\n"
            "py_files = [f for f in files if f.endswith('.py')]\n"
            "out = {}\n"
            "for f in py_files:\n"
            "    syms = file_outline(f)\n"
            "    out[f] = [s['name'] for s in syms]\n"
            "hits = search_text('BETA')\n"
            "print('count:', len(py_files))\n"
            "{'outlines': out, 'hits': len(hits)}\n"
        )
        res = code_mode.run_readonly_script(self.root, script, timeout_s=6.0)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertIn("count: 2", res["output"])
        self.assertIn("foo", res["output"])
        self.assertIn("bar", res["output"])
        self.assertGreaterEqual(res["host_calls"], 4)

    def test_blocks_direct_fs_access_path_escape_and_secret_files(self):
        # 1. Direct Python open() inside Monty sandbox is blocked
        res_open = code_mode.run_readonly_script(self.root, "open('/etc/passwd').read()")
        self.assertFalse(res_open["ok"])

        # 2. Path escape via ../ in host_read_text is blocked
        res_escape = code_mode.run_readonly_script(self.root, "read_text('../outside.txt')")
        self.assertFalse(res_escape["ok"])
        self.assertIn("越界", res_escape["error"])

        # 3. Protected secret file (.env) is blocked
        res_secret = code_mode.run_readonly_script(self.root, "read_text('.env')")
        self.assertFalse(res_secret["ok"])
        self.assertIn("安全拦截", res_secret["error"])

    def test_mcp_tool_run_readonly_script_records_reads_and_returns_compact_output(self):
        out = _run(
            server.run_readonly_script(
                code="txt = read_text('a.py')\nprint('has_alpha:', 'ALPHA' in txt)\nlen(txt)",
                path=str(self.root),
            )
        )
        self.assertIn("只读代码模式执行完成", out)
        self.assertIn("has_alpha: True", out)


class TestSessionBudgetAndHandoffBridge(unittest.TestCase):
    def setUp(self):
        session_budget.reset_session_budget()
        self._tmp = tempfile.TemporaryDirectory(prefix="budget_test_")
        self.proj = Path(self._tmp.name) / "demo-proj"
        self.proj.mkdir()

    def tearDown(self):
        session_budget.reset_session_budget()
        self._tmp.cleanup()

    def test_session_budget_triggers_auto_handoff_and_bridge_recommendation(self):
        scoped_sid = make_project_session_id("sess-1", self.proj)
        with mock.patch.dict(os.environ, {"MCP_HANDOFF_WARN_BYTES": "40000"}, clear=False), \
             mock.patch.object(session_budget, "auto_save_compact_handoff", return_value="demo-proj") as m_save, \
             mock.patch.object(server, "auto_save_compact_handoff", return_value="demo-proj") as m_srv_save:
            msg1 = session_budget.record_session_tool_output("sess-1", output_bytes=20000, gate_sid=scoped_sid)
            self.assertEqual(msg1, "")
            self.assertFalse(session_budget.get_any_handoff_recommendation()["handoff_recommended"])

            msg2 = session_budget.record_session_tool_output("sess-1", output_bytes=25000, gate_sid=scoped_sid)
            self.assertIn("上下文防压缩提醒", msg2)
            self.assertIn("换新窗", msg2)
            m_save.assert_called_once()
            rec = session_budget.get_any_handoff_recommendation()
            self.assertTrue(rec["handoff_recommended"])
            self.assertGreaterEqual(rec["session_kb"], 40)

            # Bridge handoff_prepare saves compact snapshot and resets recommendation
            req = _make_bridge_req("/activity/watcher/handoff_prepare", {"title": "Demo Chat"})
            resp = _run(server.activity_watcher_handoff_prepare(req))
            self.assertEqual(resp.status_code, 200)
            payload = json.loads(resp.body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["saved"])
            m_srv_save.assert_called_once()
            self.assertFalse(session_budget.get_any_handoff_recommendation()["handoff_recommended"])

        # Also exercise real auto_save_compact_handoff with scoped gate_sid (no mock on parse_project_scope)
        with mock.patch.object(session_budget, "save_session_handoff", return_value=({}, "")) as m_real_save:
            saved_name = session_budget.auto_save_compact_handoff(gate_sid=scoped_sid, title_hint="Real Test")
        self.assertEqual(saved_name, "demo-proj")
        m_real_save.assert_called_once()

    def test_userscript_v1715_contains_one_click_handoff_button_and_prefill(self):
        src = (REPO_ROOT / "scripts" / "gemini-mcp-auto-resume.user.js").read_text(encoding="utf-8")
        self.assertIn("// @version      1.7.15", src)
        self.assertIn("/activity/watcher/handoff_prepare", src)
        self.assertIn("web-ai-local-mcp-handoff-btn", src)
        self.assertIn("tryConsumePendingHandoffPrefill", src)
        self.assertIn("换新窗·防压缩", src)


if __name__ == "__main__":
    unittest.main()
