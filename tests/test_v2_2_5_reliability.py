import importlib.util
import os
import shutil
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import headless_resume

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_cli():
    cli_path = REPO_ROOT / "scripts" / "delegate-to-gemini.py"
    spec = importlib.util.spec_from_file_location("delegate_to_gemini_v225", cli_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # 测试不读开发机 .env 里的全局规则文件（v2.4.1 起每次复审会带上）
    module._configured_rule_files = lambda: []
    return module


class TestV225Reliability(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()

    def test_json_report_survives_prose_backslashes_trailing_commas_and_inner_quotes(self):
        raw = (
            "Thinking first...\n"
            '{"status": "failed", "summary": "Uses \\.dismiss in "Sheet" view", '
            '"blockers": ["a.swift:1 calls "foo" twice",], "mediums": [], "minors": []}'
        )
        report = self.cli._extract_json_object_from_text(raw)
        self.assertEqual(report["status"], "failed")
        self.assertIn("Sheet", report["summary"])
        self.assertEqual(len(report["blockers"]), 1)
        self.assertIn("foo", report["blockers"][0])

    def test_quotes_in_prose_before_the_report_do_not_break_repair(self):
        raw = 'I checked the "Sheet" view.\n{"status": "passed", "summary": "calls "foo"\tok", "blockers": []}'
        report = self.cli._extract_json_object_from_text(raw)
        self.assertEqual(report["status"], "passed")
        self.assertIn("foo", report["summary"])

    def test_valid_json_is_returned_untouched(self):
        raw = '{"status": "passed", "summary": "a, ] b \\"q\\"", "blockers": []}'
        self.assertEqual(self.cli._extract_json_object_from_text(raw)["summary"], 'a, ] b "q"')

    def test_inner_quotes_before_brace_colon_or_english_prose_do_not_corrupt_report(self):
        raw = (
            '{"status":"failed","summary":"Uses echo "${x:-"\'"}" ; git reset, the bug is real",'
            '"tests_passed":true,'
            '"blockers":['
            '"scripts/guard.sh:10 on echo "${x:-"\'"}" ; echo "\'", the inner quote closes it",'
            '"scripts/guard.sh:20 ignores quote (\'"\' or "\'") and "foo": "bar", for 100 items"'
            '],"mediums":[],"minors":[],"next_actions":[],"artifacts":[],"unchecked":[]}'
        )
        report = self.cli._extract_json_object_from_text(raw)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(len(report["blockers"]), 2)
        self.assertIn("the inner quote closes it", report["blockers"][0])
        self.assertIn("for 100 items", report["blockers"][1])

    def test_inner_quotes_with_trailing_prose_after_root_object(self):
        raw = (
            'Note: {"hint": "ok"} and "Sheet" view.\n'
            '{"status": "passed", "summary": "checks "foo" and "bar"", "blockers": []} Hope this helps!'
        )
        report = self.cli._extract_json_object_from_text(raw)
        self.assertEqual(report["status"], "passed")
        self.assertIn("foo", report["summary"])
        self.assertIn("bar", report["summary"])

    def test_inner_quotes_with_unmatched_open_brace_or_bracket_at_container_end(self):
        raw_arr = '{"status": "failed", "blockers": ["foo.py:1 checks "[broken" list"], "mediums": []}'
        rep_arr = self.cli._extract_json_object_from_text(raw_arr)
        self.assertEqual(rep_arr["status"], "failed")
        self.assertEqual(len(rep_arr["blockers"]), 1)
        self.assertIn("[broken", rep_arr["blockers"][0])

        raw_obj = '{"status": "failed", "summary": "checks startswith("{")"}'
        rep_obj = self.cli._extract_json_object_from_text(raw_obj)
        self.assertEqual(rep_obj["status"], "failed")
        self.assertIn("startswith", rep_obj["summary"])

    def test_embedded_json_snippet_in_array_item_does_not_split_elements(self):
        raw = (
            '{"status":"failed","summary":"1 medium",'
            '"blockers":[],"mediums":['
            '"safety.py:515 emitting \'{"permissionDecision": "deny", "permissionDecisionReason": "..."}\' is allowed"'
            '],"minors":[]}'
        )
        rep = self.cli._extract_json_object_from_text(raw)
        self.assertEqual(rep["status"], "failed")
        self.assertEqual(len(rep["mediums"]), 1)
        self.assertIn("permissionDecisionReason", rep["mediums"][0])

    def test_embedded_json_object_in_object_value_and_array_in_array_item(self):
        raw_obj = (
            '{"status":"failed","summary":"safety.py:515 emitting '
            '\'{"permissionDecision": "deny", "permissionDecisionReason": "..."}\' is allowed","blockers":[]}'
        )
        rep_obj = self.cli._extract_json_object_from_text(raw_obj)
        self.assertEqual(rep_obj["status"], "failed")
        self.assertNotIn("permissionDecisionReason", rep_obj)
        self.assertIn("is allowed", rep_obj["summary"])

        raw_arr = '{"status":"failed","summary":"1 medium","blockers":[],"mediums":["foo.py:10 checks ["a", "b"] here"],"minors":[]}'
        rep_arr = self.cli._extract_json_object_from_text(raw_arr)
        self.assertEqual(rep_arr["status"], "failed")
        self.assertEqual(len(rep_arr["mediums"]), 1)
        self.assertIn('["a", "b"] here', rep_arr["mediums"][0])

        raw_unmatched_nonfinal = (
            '{"status":"failed","summary":"checks startswith("{")",'
            '"blockers":["foo.py:1 checks "[broken" list","second item"],"mediums":[]}'
        )
        rep_nf = self.cli._extract_json_object_from_text(raw_unmatched_nonfinal)
        self.assertEqual(rep_nf["status"], "failed")
        self.assertIn("startswith", rep_nf["summary"])
        self.assertEqual(len(rep_nf["blockers"]), 2)
        self.assertEqual(rep_nf["blockers"][1], "second item")

        raw_comma_after_embedded = (
            '{"status":"failed","summary":"safety.py:515 emitting '
            '{"permissionDecision": "deny", "permissionDecisionReason": "..."}, which blocks",'
            '"blockers":["real blocker"]}'
        )
        rep_ca = self.cli._extract_json_object_from_text(raw_comma_after_embedded)
        self.assertEqual(rep_ca["status"], "failed")
        self.assertNotIn("permissionDecisionReason", rep_ca)
        self.assertIn("which blocks", rep_ca["summary"])
        self.assertEqual(rep_ca["blockers"], ["real blocker"])

        raw_nested_embedded = (
            '{"status":"failed","summary":"safety.py:567 handles '
            '{"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "..."}} ok",'
            '"blockers":["b1"]}'
        )
        rep_ne = self.cli._extract_json_object_from_text(raw_nested_embedded)
        self.assertEqual(rep_ne["status"], "failed")
        self.assertNotIn("permissionDecisionReason", rep_ne)
        self.assertIn("ok", rep_ne["summary"])
        self.assertEqual(rep_ne["blockers"], ["b1"])

        raw_pretty_requests = (
            '{"status": "passed", "summary": "saw {"a": "b"} in file", "requests": [\n'
            '  {"tool": "read", "path": "proof1.py"}\n'
            ']}'
        )
        rep_pr = self.cli._extract_json_object_from_text(raw_pretty_requests)
        self.assertEqual(rep_pr["status"], "passed")
        self.assertIn("in file", rep_pr["summary"])
        self.assertEqual(rep_pr["requests"], [{"tool": "read", "path": "proof1.py"}])

        raw_multiline_json_line = (
            '{"status": "failed", "summary": "saw {"a": "b"} before\n'
            '{"c": "d"}", "blockers": ["real"]}'
        )
        rep_ml = self.cli._extract_json_object_from_text(raw_multiline_json_line)
        self.assertEqual(rep_ml["status"], "failed")
        self.assertEqual(rep_ml["blockers"], ["real"])

        raw_inner_open_zero_brace_comma = (
            '{"status": "failed", "summary": "matches "}, which is wrong", "blockers": ["real blocker"]}'
        )
        rep_zbc = self.cli._extract_json_object_from_text(raw_inner_open_zero_brace_comma)
        self.assertEqual(rep_zbc["status"], "failed")
        self.assertIn("which is wrong", rep_zbc["summary"])
        self.assertEqual(rep_zbc["blockers"], ["real blocker"])

    def test_fallback_setting_is_read_from_env_file(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            self.cli, "_parse_env_file_map", return_value={"DELEGATE_GEMINI_FALLBACK": "ANY"}
        ):
            self.assertEqual(self.cli._delegate_fallback_setting(), "any")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(self.cli, "_parse_env_file_map", return_value={}):
            self.assertEqual(self.cli._delegate_fallback_setting(), "")

    def test_gemini_web_exclusion_env_is_parsed(self):
        with mock.patch.dict(os.environ, {"MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-3, bad/id ,acct-9"}):
            self.assertEqual(headless_resume._gemini_web_excluded_accounts(), {"acct-3", "acct-9"})
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(headless_resume._gemini_web_excluded_accounts(), set())

    def test_worker_refuses_to_send_without_verified_thinking_level(self):
        src = (REPO_ROOT / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        self.assertIn("thinking_not_high", src)
        self.assertIn("thinking_not_set", src)
        self.assertIn("ensureGeminiThinkingHigh", src)
        self.assertIn("Input.dispatchKeyEvent", src)

    def test_aistudio_navigation_timeout_rotates_to_next_account(self):
        # 打开页面超时要报成可换号的 ui_not_ready，不能抛出成整次失败
        src = (REPO_ROOT / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        nav = src.index("url: 'https://aistudio.google.com/prompts/new_chat'")
        window = src[nav - 200 : nav + 700]
        self.assertIn("try {", window)
        self.assertIn("reason: 'ui_not_ready'", window)
        self.assertIn("ui_not_ready", headless_resume._AISTUDIO_ROTATABLE_FAILURES)

    def test_delegate_transient_errors_use_graduated_short_backoff_and_reset_on_success(self):
        norm_url = "https://" + "gemini.google.com" + "/app/deadbeef123456"
        attempt = {"id": "a1b2c3d4e5", "kind": "unknown"}
        sess = {
            "url": norm_url,
            "account_id": "acct-1",
            "lock_model": "Pro 高",
            "delegate_task_id": "dt-test1234",
            "delegate_mode": "review",
            "delegate_run_id": "run-test",
            "project_hint": "TestProj",
            "delegate_activity_group": "test",
            "delegate_transient_error_streak": 0,
            "resume_rpc_id": "rpc-1",
            "resume_pending": attempt,
            "next_poll_at": 0.0,
        }
        now_t = 1000.0
        expected_delays = [20.0, 45.0, 90.0, 180.0]

        with mock.patch.dict(headless_resume._WATCHED_SESSIONS, {norm_url: sess}, clear=False), \
             mock.patch.object(headless_resume, "_is_delegate_task_active", return_value=True), \
             mock.patch.object(headless_resume, "_record_event"), \
             mock.patch.object(headless_resume, "_emit_activity"), \
             mock.patch.object(headless_resume.time, "time", side_effect=lambda: now_t):
            for idx, expected_delay in enumerate(expected_delays):
                sess["resume_rpc_id"] = f"rpc-err-{idx}"
                sess["resume_pending"] = attempt
                headless_resume._apply_resume_reply(
                    norm_url=norm_url,
                    bound_record=sess,
                    target_account="acct-1",
                    effective_lock_model="Pro 高",
                    bound_task_id="dt-test1234",
                    req_id=f"rpc-err-{idx}",
                    pending={},
                    attempt_record=attempt,
                    fp="",
                    is_poll=True,
                    res={"ok": False, "reason": "wrong_account_or_missing", "error": "transient"},
                )
                self.assertAlmostEqual(sess["next_poll_at"] - now_t, expected_delay, places=2)
                self.assertEqual(sess["delegate_transient_error_streak"], idx + 1)

            # Successful observation resets the streak to 0
            sess["resume_rpc_id"] = "rpc-ok"
            sess["resume_pending"] = attempt
            headless_resume._apply_resume_reply(
                norm_url=norm_url,
                bound_record=sess,
                target_account="acct-1",
                effective_lock_model="Pro 高",
                bound_task_id="dt-test1234",
                req_id="rpc-ok",
                pending={},
                attempt_record=attempt,
                fp="",
                is_poll=True,
                res={"ok": True, "reason": "still_generating"},
            )
            self.assertEqual(sess["delegate_transient_error_streak"], 0)
            self.assertAlmostEqual(sess["next_poll_at"] - now_t, 20.0, places=2)

            # Next transient error starts back at 20s
            sess["resume_rpc_id"] = "rpc-err-again"
            sess["resume_pending"] = attempt
            headless_resume._apply_resume_reply(
                norm_url=norm_url,
                bound_record=sess,
                target_account="acct-1",
                effective_lock_model="Pro 高",
                bound_task_id="dt-test1234",
                req_id="rpc-err-again",
                pending={},
                attempt_record=attempt,
                fp="",
                is_poll=True,
                res={"ok": False, "reason": "load_timeout", "error": "loading"},
            )
            self.assertEqual(sess["delegate_transient_error_streak"], 1)
            self.assertAlmostEqual(sess["next_poll_at"] - now_t, 20.0, places=2)

    def test_ordinary_session_transient_error_keeps_full_backoff_and_worker_retries_twice(self):
        norm_url = "https://" + "gemini.google.com" + "/app/ordinary123456"
        attempt = {"id": "f0e1d2c3b4", "kind": "unknown"}
        sess = {
            "url": norm_url,
            "account_id": "acct-1",
            "lock_model": "Pro 高",
            "resume_rpc_id": "rpc-ord",
            "resume_pending": attempt,
            "next_poll_at": 0.0,
        }
        now_t = 2000.0
        with mock.patch.dict(headless_resume._WATCHED_SESSIONS, {norm_url: sess}, clear=False), \
             mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True), \
             mock.patch.object(headless_resume, "_record_event"), \
             mock.patch.object(headless_resume.time, "time", side_effect=lambda: now_t):
            headless_resume._apply_resume_reply(
                norm_url=norm_url,
                bound_record=sess,
                target_account="acct-1",
                effective_lock_model="Pro 高",
                bound_task_id="",
                req_id="rpc-ord",
                pending={},
                attempt_record=attempt,
                fp="",
                is_poll=True,
                res={"ok": False, "reason": "wrong_account_or_missing", "error": "missing"},
            )
            self.assertAlmostEqual(sess["next_poll_at"] - now_t, headless_resume._POLL_ERROR_BACKOFF_SECONDS, places=2)

        self.assertGreaterEqual(headless_resume._DELEGATE_INITIAL_POLL_DELAY_SECONDS, 15.0)
        src = (REPO_ROOT / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        self.assertIn("retryTargetCount < 2", src)


class TestLauncherSingleInstance(unittest.TestCase):
    def test_start_sh_syntax_and_zombie_tunnel_cleanup_order(self):
        start_sh = REPO_ROOT / "start.sh"
        res = subprocess.run(["bash", "-n", str(start_sh)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

        src = start_sh.read_text(encoding="utf-8")
        self.assertIn("acquire_launcher_lock", src)
        self.assertIn('if [ "$FORCE_RESTART" -eq 1 ]; then', src)
        # Monitor loop must run cleanup BEFORE pausing for Enter so a dead server.py
        # never leaves a zombie cloudflared tunnel returning HTTP 502.
        tail = src[src.rfind("while true; do"):]
        done_idx = tail.find("\ndone\n")
        cleanup_idx = tail.find("\ncleanup\n", done_idx)
        pause_idx = tail.find("\npause_before_exit", cleanup_idx)
        self.assertGreater(done_idx, 0)
        self.assertGreater(cleanup_idx, done_idx)
        self.assertGreater(pause_idx, cleanup_idx)

    def test_start_sh_blocks_duplicate_launch_and_recovers_stale_lock(self):
        start_sh_src = REPO_ROOT / "start.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            script_copy = tmp_dir / "start.sh"
            shutil.copy2(start_sh_src, script_copy)
            lock_dir = tmp_dir / ".start.lock.d"
            lock_dir.mkdir()

            # 1) Active launcher PID holds the lock: duplicate launch must exit cleanly
            #    without killing the holder or deleting its lock.
            holder = subprocess.Popen(
                ["bash", "-c", "sleep 20; :"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                (lock_dir / "pid").write_text(f"{holder.pid}\n", encoding="utf-8")
                env = os.environ.copy()
                env["MCP_NO_PAUSE"] = "1"
                env["MCP_PORT"] = "18765"
                env["LOCAL_MCP_WORKSPACE"] = str(tmp_dir)
                dup = subprocess.run(
                    ["bash", str(script_copy)],
                    cwd=str(tmp_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(dup.returncode, 0, msg=dup.stderr)
                self.assertIn("已取消重复启动", dup.stdout)
                self.assertIsNone(holder.poll(), "duplicate launch must not kill active launcher")
                self.assertEqual((lock_dir / "pid").read_text(encoding="utf-8").strip(), str(holder.pid))
            finally:
                try:
                    os.killpg(holder.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                holder.wait(timeout=5)

            # 2) Fresh empty lock dir (initializing launcher race): must NOT delete or steal lock
            (lock_dir / "pid").unlink()
            env = os.environ.copy()
            env["MCP_NO_PAUSE"] = "1"
            env["MCP_PORT"] = "18765"
            env["LOCAL_MCP_WORKSPACE"] = str(tmp_dir)
            init_race = subprocess.run(
                ["bash", str(script_copy)],
                cwd=str(tmp_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(init_race.returncode, 0, msg=init_race.stderr)
            self.assertIn("正在初始化", init_race.stdout)
            self.assertTrue(lock_dir.exists(), "fresh empty lock dir must not be deleted during init race")

            # 3) Stale lock (dead PID): launcher must reclaim lock, fail on missing workspace,
            #    and release the lock cleanly before exiting.
            (lock_dir / "pid").write_text("999999\n", encoding="utf-8")
            env = os.environ.copy()
            env["MCP_NO_PAUSE"] = "1"
            env["MCP_PORT"] = "18765"
            env["LOCAL_MCP_WORKSPACE"] = str(tmp_dir / "does-not-exist")
            stale = subprocess.run(
                ["bash", str(script_copy)],
                cwd=str(tmp_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(stale.returncode, 1)
            self.assertIn("未检测到项目目录", stale.stdout)
            self.assertFalse(lock_dir.exists(), "lock dir should be cleaned up after exit")

    def test_start_ps1_single_instance_guard_and_cleanup_before_pause(self):
        src = (REPO_ROOT / "start.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$Force", src)
        self.assertIn("function Acquire-LauncherLock", src)
        self.assertIn("function Stop-ExistingPortListener", src)
        self.assertIn("[System.IO.IOException]", src)
        self.assertIn(".start.lock", src)
        self.assertIn('if (Test-LocalHealth "http://127.0.0.1:$Port/health")', src)
        self.assertIn("if ($ForceRestart)", src)
        self.assertIn("if ($CfProc -or $McpProc)", src)
        # Ensure startup failures stop child processes before Read-Host
        ready_fail_idx = src.find("if (-not $ready)")
        ready_stop_idx = src.find("Stop-ProcessTree $McpProc.Id", ready_fail_idx)
        ready_read_idx = src.find('Read-Host "Press Enter to exit"', ready_fail_idx)
        self.assertGreater(ready_fail_idx, 0)
        self.assertGreater(ready_stop_idx, ready_fail_idx)
        self.assertGreater(ready_read_idx, ready_stop_idx)

        tunnel_fail_idx = src.find("if (-not $TunnelBase)")
        stop_idx = src.find("Stop-ProcessTree $CfProc.Id", tunnel_fail_idx)
        read_idx = src.find('Read-Host "Press Enter to exit"', tunnel_fail_idx)
        self.assertGreater(tunnel_fail_idx, 0)
        self.assertGreater(stop_idx, tunnel_fail_idx)
        self.assertGreater(read_idx, stop_idx)


if __name__ == "__main__":
    unittest.main()
