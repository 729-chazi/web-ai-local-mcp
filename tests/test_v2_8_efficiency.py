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

import headless_resume
from mcp_server import read_cache
import server


def _run(coro):
    return asyncio.run(coro)


def _make_bridge_req(path: str, body_obj: dict):
    from starlette.requests import Request

    raw_body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    host = "gemini." + "google.com"
    origin = f"https://{host}"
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
            (b"origin", origin.encode("utf-8")),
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


class TestV28EfficiencyAndSlimming(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        read_cache.reset_read_cache()
        self._tmp = tempfile.TemporaryDirectory(prefix="v28_eff_")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        read_cache.reset_read_cache()
        server.set_permission_mode(self._orig_mode)
        self._tmp.cleanup()

    def test_duplicate_read_dedup_force_override_and_invalidation(self):
        large = self.root / "module.py"
        lines = [f"VALUE_{i} = '{'x' * 60}'\n" for i in range(80)]
        large.write_text("".join(lines), encoding="utf-8")
        self.assertGreater(large.stat().st_size, 2048)

        with mock.patch.dict(os.environ, {"MCP_READ_DEDUP": "1", "MCP_READ_DEDUP_MIN_BYTES": "2048"}, clear=False):
            # First read returns full content
            first = _run(server.read_file(path=str(large)))
            self.assertIn("VALUE_0", first)
            self.assertNotIn("已跳过重复读取", first)

            # Second identical read is deduplicated
            second = _run(server.read_file(path=str(large)))
            self.assertIn("已跳过重复读取", second)
            self.assertNotIn("VALUE_0", second)

            # Partial subset of already-read full file is also deduplicated
            subset = _run(server.read_file(path=str(large), start_line=10, end_line=25))
            self.assertIn("已跳过重复读取", subset)

            # force=True bypasses dedup and returns actual content
            forced = _run(server.read_file(path=str(large), start_line=1, end_line=5, force=True))
            self.assertIn("VALUE_0", forced)
            self.assertNotIn("已跳过重复读取", forced)

            # Modifying via edit_file immediately invalidates cache
            edit_out = _run(
                server.edit_file(
                    path=str(large),
                    old_text=f"VALUE_0 = '{'x' * 60}'",
                    new_text=f"VALUE_0 = '{'y' * 60}'",
                )
            )
            self.assertIn("已修改文件", edit_out)
            after_edit = _run(server.read_file(path=str(large), start_line=1, end_line=5))
            self.assertIn("y" * 60, after_edit)
            self.assertNotIn("已跳过重复读取", after_edit)

            # Modifying via write_file immediately invalidates cache
            _run(server.read_file(path=str(large), start_line=1, end_line=5))
            self.assertIn("已跳过重复读取", _run(server.read_file(path=str(large), start_line=1, end_line=5)))
            lines[0] = f"VALUE_0 = '{'z' * 60}'\n"
            with mock.patch.dict(os.environ, {"MCP_ORCHESTRATOR_MODE": "off"}, clear=False):
                _run(server.write_file(path=str(large), content="".join(lines)))
            after_write = _run(server.read_file(path=str(large), start_line=1, end_line=5))
            self.assertIn("z" * 60, after_write)
            self.assertNotIn("已跳过重复读取", after_write)

            # External modification (same size, updated content) invalidates via sha16
            _run(server.read_file(path=str(large), start_line=1, end_line=5))
            self.assertIn("已跳过重复读取", _run(server.read_file(path=str(large), start_line=1, end_line=5)))
            lines[0] = f"VALUE_0 = '{'w' * 60}'\n"
            large.write_text("".join(lines), encoding="utf-8")
            after_ext = _run(server.read_file(path=str(large), start_line=1, end_line=5))
            self.assertIn("w" * 60, after_ext)
            self.assertNotIn("已跳过重复读取", after_ext)

            # Small files (< 2 KB) are never deduplicated
            tiny = self.root / "tiny.py"
            tiny.write_text("x = 1\n", encoding="utf-8")
            t1 = _run(server.read_file(path=str(tiny)))
            t2 = _run(server.read_file(path=str(tiny)))
            self.assertIn("x = 1", t1)
            self.assertIn("x = 1", t2)
            self.assertNotIn("已跳过重复读取", t2)

    def test_read_cache_edge_cases_end_lt_start_single_line_truncation_and_batch_hard_cap(self):
        with mock.patch.dict(os.environ, {"MCP_READ_DEDUP": "1", "MCP_READ_DEDUP_MIN_BYTES": "2048"}, clear=False):
            # 1) end_line < start_line must NOT falsely match an earlier range
            f1 = self.root / "ranges.py"
            f1.write_text("".join(f"LINE_{i} = '{'a' * 50}'\n" for i in range(1, 81)), encoding="utf-8")
            r_40_45 = _run(server.read_file(path=str(f1), start_line=40, end_line=45))
            self.assertIn("LINE_40", r_40_45)
            r_50_10 = _run(server.read_file(path=str(f1), start_line=50, end_line=10))
            self.assertNotIn("已跳过重复读取", r_50_10)
            self.assertIn("LINE_50", r_50_10)

            # 2) Single-line truncation must NOT be cached as read
            long_line_file = self.root / "longline.txt"
            long_line_file.write_text("H" * 3000 + "\nsecond\n", encoding="utf-8")
            r_small = _run(server.read_file(path=str(long_line_file), start_line=1, end_line=1, max_bytes=1024))
            self.assertIn("单行过长已截断", r_small)
            r_big = _run(server.read_file(path=str(long_line_file), start_line=1, end_line=1, max_bytes=16384))
            self.assertNotIn("已跳过重复读取", r_big)
            self.assertIn("H" * 3000, r_big)

            # 3) Batch read_file hard_cap truncation must NOT cache unread truncated lines
            b1 = self.root / "b1.py"
            b2 = self.root / "b2.py"
            b1.write_text("".join(f"B1_{i} = '{'m' * 60}'\n" for i in range(60)), encoding="utf-8")
            b2.write_text("".join(f"B2_{i} = '{'n' * 60}'\n" for i in range(60)), encoding="utf-8")
            batch_small = _run(server.read_file(files=[str(b1), str(b2)], max_bytes=4096))
            self.assertIn("单文件预算截断", batch_small)
            # Re-reading b2 in full must NOT be falsely deduplicated
            full_b2 = _run(server.read_file(path=str(b2)))
            self.assertNotIn("已跳过重复读取", full_b2)
            self.assertIn("B2_59", full_b2)

            # 4) handoff_prepare clears read_cache
            _run(server.read_file(path=str(b2)))
            self.assertIn("已跳过重复读取", _run(server.read_file(path=str(b2))))
            prep_req = _make_bridge_req("/activity/watcher/handoff_prepare", {"title": "Reset"})
            with mock.patch.object(server, "auto_save_compact_handoff", return_value=""):
                prep_resp = _run(server.activity_watcher_handoff_prepare(prep_req))
            self.assertEqual(prep_resp.status_code, 200)
            after_prep = _run(server.read_file(path=str(b2)))
            self.assertNotIn("已跳过重复读取", after_prep)

    def test_higher_batch_read_10_files_and_batch_edit_16_places(self):
        files = []
        for i in range(10):
            fp = self.root / f"f{i}.py"
            fp.write_text(f"ITEM_{i} = {i}\n", encoding="utf-8")
            files.append(str(fp))

        batch_read = _run(server.read_file(files=files))
        self.assertIn("共 10 个文件", batch_read)
        self.assertIn("96.0 KB", batch_read)
        for i in range(10):
            self.assertIn(f"ITEM_{i} = {i}", batch_read)

        # Atomic 16-edit batch on one file (already read first)
        target = self.root / "many.py"
        target.write_text("".join(f"K{i} = {i}\n" for i in range(16)), encoding="utf-8")
        _run(server.read_file(path=str(target)))
        edits = [{"old_text": f"K{i} = {i}", "new_text": f"K{i} = {i + 100}"} for i in range(16)]
        with mock.patch.dict(os.environ, {"MCP_ORCHESTRATOR_MODE": "off"}, clear=False):
            res = _run(server.edit_file(path=str(target), edits=edits))
        self.assertIn("批量原子修改完成", res)
        updated = target.read_text(encoding="utf-8")
        self.assertIn("K15 = 115", updated)

    def test_merged_tools_background_job_project_memory_and_handoff(self):
        # background_job list
        bg_list = _run(server.background_job(action="list"))
        self.assertIsInstance(bg_list, str)
        self.assertNotIn("不支持的 action", bg_list)

        # project_memory save -> list -> explicit read -> auto-inferred read
        save_res = _run(
            server.project_memory(
                action="save",
                project_path=str(self.root),
                title="v28 card",
                content="Keep tool schemas lean and crisp.",
                category="architecture",
            )
        )
        self.assertIn("已保存项目记忆", save_res)
        self.assertIn("project_memory", save_res)
        saved_id = save_res.splitlines()[0].split("：", 1)[1].strip()

        list_res = _run(server.project_memory(action="list", project_path=str(self.root)))
        self.assertIn("v28 card", list_res)
        self.assertIn(saved_id, list_res)

        read_explicit = _run(server.project_memory(action="read", memory_id=saved_id, project_path=str(self.root)))
        self.assertIn("Keep tool schemas lean and crisp.", read_explicit)

        # Calling project_memory(memory_id=...) without action must infer 'read'
        read_inferred = _run(server.project_memory(memory_id=saved_id, project_path=str(self.root)))
        self.assertIn("Keep tool schemas lean and crisp.", read_inferred)

        # handoff save -> load -> clear (isolated store)
        import interactive_handoff

        h_dir = self.root / "handoff-state"
        with mock.patch.multiple(
            interactive_handoff,
            STATE_DIR=h_dir,
            HANDOFF_FILE=h_dir / "session_handoff.json",
            HANDOFF_LOCK_FILE=h_dir / ".session_handoff.lock",
        ):
            s_out = _run(
                server.handoff(
                    action="save",
                    project="demo-v28",
                    project_path=str(self.root),
                    goal="Slim toolset",
                    next_step="run tests",
                )
            )
            self.assertIn("demo-v28", s_out)
            self.assertIn("handoff(action='load'", s_out)
            l_out = _run(server.handoff(action="load", project="demo-v28"))
            self.assertIn("Slim toolset", l_out)
            c_out = _run(server.handoff(action="clear", project="demo-v28"))
            self.assertIn("已清空", c_out)

    def test_opt_in_swarm_and_worktree_env_toggles(self):
        with mock.patch.dict(os.environ, {"MCP_ENABLE_SWARM": "0", "MCP_ENABLE_WORKTREE": "0", "MCP_ENABLE_SWARM_TOOLS": "0"}, clear=False):
            self.assertFalse(server._is_swarm_enabled())
            self.assertFalse(server._is_worktree_enabled())
        with mock.patch.dict(os.environ, {"MCP_ENABLE_SWARM": "1", "MCP_ENABLE_WORKTREE": "0", "MCP_ENABLE_SWARM_TOOLS": "0"}, clear=False):
            self.assertTrue(server._is_swarm_enabled())
            self.assertFalse(server._is_worktree_enabled())
        with mock.patch.dict(os.environ, {"MCP_ENABLE_SWARM": "0", "MCP_ENABLE_WORKTREE": "1", "MCP_ENABLE_SWARM_TOOLS": "0"}, clear=False):
            self.assertFalse(server._is_swarm_enabled())
            self.assertTrue(server._is_worktree_enabled())
        with mock.patch.dict(os.environ, {"MCP_ENABLE_SWARM": "0", "MCP_ENABLE_WORKTREE": "0", "MCP_ENABLE_SWARM_TOOLS": "1"}, clear=False):
            self.assertTrue(server._is_swarm_enabled())
            self.assertTrue(server._is_worktree_enabled())

    def test_bridge_returns_default_lock_model_and_userscript_inherits(self):
        host = "gemini." + "google.com"
        url = f"https://{host}/app/defaultlock123"
        req = _make_bridge_req("/activity/watcher/register", {"url": url, "title": "Demo"})
        def_req = _make_bridge_req("/activity/watcher/defaults", {})
        with mock.patch.dict(os.environ, {"MCP_HEADLESS_LOCK_MODEL": "CustomModel 高"}, clear=False), \
             mock.patch.object(server, "register_watched_session", return_value={"url": url}):
            resp = _run(server.activity_watcher_register(req))
            def_resp = _run(server.activity_watcher_defaults(def_req))
            self.assertEqual(headless_resume.get_default_headless_lock_model(), "CustomModel 高")
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(data.get("default_lock_model"), "CustomModel 高")
        self.assertEqual(def_resp.status_code, 200)
        def_data = json.loads(def_resp.body.decode("utf-8"))
        self.assertEqual(def_data.get("default_lock_model"), "CustomModel 高")

        js_src = (REPO_ROOT / "scripts" / "gemini-mcp-auto-resume.user.js").read_text(encoding="utf-8")
        self.assertIn("// @version      1.7.16", js_src)
        self.assertIn("/activity/watcher/defaults", js_src)
        self.assertIn("getBridgeReportedLockModel(true)", js_src)
        self.assertIn("getBridgeReportedLockModel(false)", js_src)
        self.assertIn("applyServerDefaultLockModel", js_src)
        self.assertIn("localStorage.removeItem(CONFIG.serverDefaultModelLockStorageKey)", js_src)
        self.assertIn("modelLockUserCustomizedStorageKey", js_src)
        self.assertIn("serverDefaultModelLockStorageKey", js_src)
        self.assertIn("background_job|project_memory|handoff", js_src)

        worker_src = (REPO_ROOT / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        self.assertIn("background_job|project_memory|handoff", worker_src)

    def test_inherit_token_clears_off_lock_model_and_checkpoint_partial_rollback_resets_cache(self):
        # 1) Off -> Re-enable ('inherit') resets session lock_model from 'off' back to '' so env default applies
        host = "gemini." + "google.com"
        url = f"https://{host}/app/reinherit001"
        self.assertEqual(headless_resume._normalize_explicit_lock_model("inherit"), "")
        self.assertEqual(headless_resume._normalize_explicit_lock_model("default"), "")
        self.assertEqual(headless_resume._normalize_explicit_lock_model(""), "off")
        with mock.patch.dict(os.environ, {"MCP_HEADLESS_LOCK_MODEL": "CustomModel 高"}, clear=False), \
             mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
            try:
                s1 = headless_resume.register_watched_session(url, title="Demo", lock_model="")
                self.assertEqual(s1.get("lock_model"), "off")
                self.assertEqual(headless_resume._resolve_effective_lock_model(None, s1.get("lock_model", "")), "off")

                s2 = headless_resume.register_watched_session(url, title="Demo", lock_model="inherit")
                self.assertEqual(s2.get("lock_model"), "")
                self.assertEqual(
                    headless_resume._resolve_effective_lock_model(None, s2.get("lock_model", "")),
                    "CustomModel 高",
                )

                # Simulate trigger_headless_resume writing effective env model & entering idle backoff;
                # subsequent routine heartbeat with lock_model='inherit' must NOT reset idle_streak or next_poll_at.
                with headless_resume._LOCK:
                    sess_ref = headless_resume._WATCHED_SESSIONS[url]
                    sess_ref["lock_model"] = "CustomModel 高"
                    sess_ref["idle_streak"] = 4
                    sess_ref["next_poll_at"] = 9999999999.0
                with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True) as m_save:
                    s3 = headless_resume.register_watched_session(url, title="Demo", lock_model="inherit")
                self.assertEqual(s3.get("lock_model"), "CustomModel 高")
                self.assertEqual(s3.get("idle_streak"), 4)
                self.assertEqual(s3.get("next_poll_at"), 9999999999.0)
                m_save.assert_not_called()

                # Changing MCP_HEADLESS_LOCK_MODEL in env allows 'inherit' to reset session back to ''
                with mock.patch.dict(os.environ, {"MCP_HEADLESS_LOCK_MODEL": "NextModel 高"}, clear=False):
                    s4 = headless_resume.register_watched_session(url, title="Demo", lock_model="inherit")
                self.assertEqual(s4.get("lock_model"), "")
            finally:
                with headless_resume._LOCK:
                    headless_resume._WATCHED_SESSIONS.pop(url, None)

        # 2) activity_checkpoint_rollback resets read_cache even on partial recovery failure (500)
        large = self.root / "cp_target.py"
        large.write_text("".join(f"X_{i} = '{'q' * 50}'\n" for i in range(60)), encoding="utf-8")
        with mock.patch.dict(os.environ, {"MCP_READ_DEDUP": "1", "MCP_READ_DEDUP_MIN_BYTES": "2048"}, clear=False):
            _run(server.read_file(path=str(large)))
            self.assertIn("已跳过重复读取", _run(server.read_file(path=str(large))))
            from starlette.requests import Request
            body_raw = json.dumps({"checkpoint_id": "cp-1", "force": True}).encode("utf-8")
            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "POST", "scheme": "http", "path": "/activity/checkpoints/rollback",
                "raw_path": b"/activity/checkpoints/rollback", "query_string": b"",
                "headers": [
                    (b"host", b"127.0.0.1:8765"),
                    (b"origin", b"http://127.0.0.1:8765"),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 54321), "server": ("127.0.0.1", 8765), "path_params": {},
            }
            sent = False
            async def _recv():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body_raw, "more_body": False}
                return {"type": "http.disconnect"}
            req = Request(scope, _recv)
            with mock.patch.object(
                server,
                "rollback_checkpoint",
                return_value=(500, {"ok": False, "error": "write_failed", "recovery_failed": ["cp_target.py"]}),
            ):
                resp = _run(server.activity_checkpoint_rollback(req))
            self.assertEqual(resp.status_code, 500)
            self.assertNotIn("已跳过重复读取", _run(server.read_file(path=str(large))))


if __name__ == "__main__":
    unittest.main()
