import importlib.util
import json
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
                # macOS sandbox-exec blocks setuid /bin/ps; provide a deterministic ps shim
                # returning the holder command line when inspecting holder.pid.
                fake_bin = tmp_dir / "bin"
                fake_bin.mkdir()
                fake_ps = fake_bin / "ps"
                fake_ps.write_text(
                    "#!/bin/bash\n"
                    f'if [ "$1" = "-p" ] && [ "$2" = "{holder.pid}" ]; then\n'
                    '  echo "/bin/bash start.sh"\n'
                    "  exit 0\n"
                    "fi\n"
                    'exec /bin/ps "$@" 2>/dev/null || exit 1\n',
                    encoding="utf-8",
                )
                fake_ps.chmod(0o755)
                env = os.environ.copy()
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '/usr/bin:/bin')}"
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
                self.assertEqual(dup.returncode, 0, msg=f"stdout={dup.stdout}\nstderr={dup.stderr}")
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

    def test_start_sh_rejects_invalid_tunnel_provider(self):
        start_sh_src = REPO_ROOT / "start.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            script_copy = tmp_dir / "start.sh"
            shutil.copy2(start_sh_src, script_copy)
            env = os.environ.copy()
            env["MCP_NO_PAUSE"] = "1"
            env["MCP_PORT"] = "18765"
            env["MCP_TUNNEL_PROVIDER"] = "bogus"
            env["LOCAL_MCP_WORKSPACE"] = str(tmp_dir)
            res = subprocess.run(
                ["bash", str(script_copy)],
                cwd=str(tmp_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("无效隧道类型", res.stdout)

    def test_start_sh_tailscale_funnel_mode_end_to_end(self):
        import sys
        import time

        start_sh_src = REPO_ROOT / "start.sh"
        port = 18769

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            script_copy = tmp_dir / "start.sh"
            shutil.copy2(start_sh_src, script_copy)

            # Minimal fake .venv/bin/python delegating to real Python, plus socket-free fake server.py
            venv_bin = tmp_dir / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            fake_py = venv_bin / "python"
            fake_py.write_text(
                f"#!/bin/bash\n"
                f'if [ "$1" = "-c" ] && [ "$2" = "import mcp" ]; then exit 0; fi\n'
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            fake_py.chmod(0o755)

            fake_server = tmp_dir / "server.py"
            fake_server.write_text(
                "import signal, sys, time\n"
                "if '--print-secret' in sys.argv:\n"
                "    print('a' * 32)\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
                "while True:\n"
                "    time.sleep(0.2)\n",
                encoding="utf-8",
            )

            # Fake tailscale + curl + lsof in isolated bin dir (no cloudflared or sockets required)
            fake_bin = tmp_dir / "bin"
            fake_bin.mkdir()
            funnel_args_file = tmp_dir / "funnel_args.txt"
            fake_curl = fake_bin / "curl"
            fake_curl.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
            fake_curl.chmod(0o755)
            fake_lsof = fake_bin / "lsof"
            fake_lsof.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
            fake_lsof.chmod(0o755)
            fake_ts = fake_bin / "tailscale"
            fake_ts.write_text(
                "#!/bin/bash\n"
                'if [ "$1" = "status" ] && [ "$2" = "--json" ]; then\n'
                '  echo \'{"BackendState":"Running","Self":{"DNSName":"dev-box.tail9999.ts.net."}}\'\n'
                "  exit 0\n"
                "fi\n"
                'if [ "$1" = "funnel" ] && [ "$2" = "status" ] && [ "$3" = "--json" ]; then\n'
                f'  echo \'{{"AllowFunnel":{{"dev-box.tail9999.ts.net:443":true}},"Web":{{"dev-box.tail9999.ts.net:443":{{"Handlers":{{"/":{{"Proxy":"http://127.0.0.1:{port}"}}}}}}}}}}\'\n'
                "  exit 0\n"
                "fi\n"
                'if [ "$1" = "funnel" ]; then\n'
                f'  printf "%s\\n" "$*" > "{funnel_args_file}"\n'
                '  echo "Available on the internet: https://dev-box.tail9999.ts.net"\n'
                "  trap 'exit 0' TERM INT\n"
                "  while true; do sleep 0.2; done\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            fake_ts.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin"
            env["MCP_NO_PAUSE"] = "1"
            env["MCP_PORT"] = str(port)
            env["LOCAL_MCP_HOST"] = "127.0.0.1"
            env["MCP_TUNNEL_PROVIDER"] = "tailscale"
            env["LOCAL_MCP_WORKSPACE"] = str(tmp_dir)

            out_log = tmp_dir / "launcher_out.txt"
            with open(out_log, "w", encoding="utf-8") as fh:
                proc = subprocess.Popen(
                    ["bash", str(script_copy)],
                    cwd=str(tmp_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            try:
                expected_url = f"https://dev-box.tail9999.ts.net/mcp/{'a' * 32}"
                deadline = time.time() + 12.0
                out_text = ""
                while time.time() < deadline:
                    out_text = out_log.read_text(encoding="utf-8")
                    if expected_url in out_text:
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.2)
                self.assertIn(expected_url, out_text, msg=f"launcher output:\n{out_text}")
                self.assertTrue(funnel_args_file.exists())
                self.assertIn(f"funnel --https=443 http://127.0.0.1:{port}", funnel_args_file.read_text(encoding="utf-8"))
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=5)
            self.assertFalse((tmp_dir / ".start.lock.d").exists(), "lock dir should be released on SIGTERM")

    def test_start_sh_tailscale_does_not_false_positive_on_error_url(self):
        import sys

        start_sh_src = REPO_ROOT / "start.sh"
        port = 18770

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            script_copy = tmp_dir / "start.sh"
            shutil.copy2(start_sh_src, script_copy)

            venv_bin = tmp_dir / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            fake_py = venv_bin / "python"
            fake_py.write_text(
                f"#!/bin/bash\n"
                f'if [ "$1" = "-c" ] && [ "$2" = "import mcp" ]; then exit 0; fi\n'
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            fake_py.chmod(0o755)

            fake_server = tmp_dir / "server.py"
            fake_server.write_text(
                "import signal, sys, time\n"
                "if '--print-secret' in sys.argv:\n"
                "    print('b' * 32)\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
                "while True:\n"
                "    time.sleep(0.2)\n",
                encoding="utf-8",
            )

            fake_bin = tmp_dir / "bin"
            fake_bin.mkdir()
            for name, body in (
                ("curl", "#!/bin/bash\nexit 0\n"),
                ("lsof", "#!/bin/bash\nexit 1\n"),
                (
                    "tailscale",
                    "#!/bin/bash\n"
                    'if [ "$1" = "status" ] && [ "$2" = "--json" ]; then\n'
                    '  echo \'{"BackendState":"Running","Self":{"DNSName":"dev-box.tail9999.ts.net."}}\'\n'
                    "  exit 0\n"
                    "fi\n"
                    'if [ "$1" = "funnel" ] && [ "$2" = "status" ]; then\n'
                    # Tailnet-only Serve (AllowFunnel false) + port prefix 187700 must NOT match 18770
                    '  echo \'{"AllowFunnel":{"dev-box.tail9999.ts.net:443":false},"Web":{"dev-box.tail9999.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:187700"}}}}}\'\n'
                    "  exit 0\n"
                    "fi\n"
                    'if [ "$1" = "funnel" ]; then\n'
                    '  echo "Funnel is not enabled for https://dev-box.tail9999.ts.net — enable at https://login.tailscale.com/f/funnel"\n'
                    "  exit 1\n"
                    "fi\n"
                    "exit 1\n",
                ),
            ):
                p = fake_bin / name
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin"
            env["MCP_NO_PAUSE"] = "1"
            env["MCP_PORT"] = str(port)
            env["LOCAL_MCP_HOST"] = "127.0.0.1"
            env["MCP_TUNNEL_PROVIDER"] = "tailscale"
            env["LOCAL_MCP_WORKSPACE"] = str(tmp_dir)

            res = subprocess.run(
                ["bash", str(script_copy)],
                cwd=str(tmp_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 1, msg=res.stdout)
            self.assertIn("未能启动 Tailscale Funnel", res.stdout)
            self.assertIn("https://login.tailscale.com/f/funnel", res.stdout)
            self.assertFalse((tmp_dir / ".start.lock.d").exists())

    def test_start_ps1_tailscale_funnel_support(self):
        src = (REPO_ROOT / "start.ps1").read_text(encoding="utf-8")
        self.assertIn("MCP_TUNNEL_PROVIDER", src)
        self.assertIn("tailscale", src)
        self.assertIn("funnel --https=443 http://127.0.0.1:$Port", src)
        self.assertIn("status --json", src)
        self.assertIn("funnel status --json", src)
        self.assertIn("AllowFunnel", src)
        self.assertIn("ProgramW6432", src)
        self.assertIn(r"^[a-z0-9.-]+\.ts\.net$", src)

    def test_activity_local_only_blocks_tailscale_funnel_and_serve_headers(self):
        from types import SimpleNamespace
        import activity_monitor

        def _req(headers, client_host="127.0.0.1"):
            lower = {k.lower(): v for k, v in headers.items()}
            return SimpleNamespace(headers=lower, client=SimpleNamespace(host=client_host), method="GET")

        self.assertTrue(activity_monitor.is_local_only_request(_req({"Host": "127.0.0.1:8765"})))
        self.assertFalse(activity_monitor.is_local_only_request(_req({"Host": "dev-box.tail9999.ts.net"})))
        self.assertFalse(activity_monitor.is_local_only_request(_req({"Host": "127.0.0.1:8765", "X-Forwarded-For": "203.0.113.5"})))
        self.assertFalse(activity_monitor.is_local_only_request(_req({"Host": "127.0.0.1:8765", "Tailscale-User-Login": "user@example.com"})))

    def test_headless_worker_disk_cache_partial_reply_and_skeleton_early_exit(self):
        worker_path = REPO_ROOT / "scripts" / "headless-resume-worker.mjs"
        js_harness = f"""
import fs from 'node:fs';
const src = fs.readFileSync({json.dumps(str(worker_path))}, 'utf8');

function extractFn(name) {{
  const rx = new RegExp(`(?:async\\\\s+)?function\\\\s+${{name}}\\\\s*\\\\(`);
  const m = rx.exec(src);
  if (!m) throw new Error('missing fn ' + name);
  const start = m.index;
  let i = src.indexOf('(', start);
  let pDepth = 0;
  for (; i < src.length; i++) {{
    if (src[i] === '(') pDepth++;
    else if (src[i] === ')') {{ pDepth--; if (pDepth === 0) break; }}
  }}
  i = src.indexOf('{{', i);
  let depth = 0;
  let inStr = null;
  let esc = false;
  for (; i < src.length; i++) {{
    const ch = src[i];
    if (inStr) {{
      if (esc) {{ esc = false; continue; }}
      if (ch === '\\\\') {{ esc = true; continue; }}
      if (ch === inStr) inStr = null;
      continue;
    }}
    if (ch === "'" || ch === '"' || ch === '`') {{ inStr = ch; continue; }}
    if (ch === '{{') depth++;
    else if (ch === '}}') {{ depth--; if (depth === 0) return src.slice(start, i + 1); }}
  }}
  throw new Error('unbalanced fn ' + name);
}}

const code = [
  extractFn('buildHeadlessLaunchArgs'),
  extractFn('hasRealModelTurnOutput'),
  extractFn('extractAistudioPartialReply'),
  extractFn('waitForGeminiSettled'),
  'export {{ buildHeadlessLaunchArgs, hasRealModelTurnOutput, extractAistudioPartialReply, waitForGeminiSettled }};',
].join('\\n\\n');

const mod = await import('data:text/javascript;base64,' + Buffer.from(
  'const MAX_OLD_SPACE_MB = 0;\\n' +
  'const isChromeHeadlessShellBinary = () => false;\\n' +
  'const humanUserAgent = () => ({{ userAgent: "TestUA/1.0" }});\\n' +
  'const sleep = async () => {{}};\\n' +
  'const normalizeUiNoticeText = (s) => String(s || "").replace(/\\\\s+/g, " ").trim();\\n' +
  'const stripTrailingTurnUiMeta = normalizeUiNoticeText;\\n' +
  'const TURN_META_ONLY_RE = /^$/;\\n' +
  'const PURE_AISTUDIO_UI_ERROR_NOTICE_RE = /quota|limit|permission/i;\\n' +
  code,
  'utf8'
).toString('base64'));

// 1. Disk cache & media cache caps
process.env.MCP_HEADLESS_DISK_CACHE_MB = '200';
const args200 = mod.buildHeadlessLaunchArgs({{ binaryPath: '/usr/bin/chrome', port: 9222, userDataDir: '/tmp/u' }});
if (!args200.includes('--disk-cache-size=209715200')) throw new Error('missing 200MB disk cache arg: ' + args200.join(' '));
if (!args200.includes('--media-cache-size=16777216')) throw new Error('missing 16MB media cache arg');
process.env.MCP_HEADLESS_DISK_CACHE_MB = '4';
const argsMin = mod.buildHeadlessLaunchArgs({{ binaryPath: '/usr/bin/chrome', port: 9222, userDataDir: '/tmp/u' }});
if (!argsMin.includes('--disk-cache-size=16777216')) throw new Error('expected clamp to 16MB');

// 2. Partial reply extraction & UTF-8 safe cap
const realSnap = {{
  modelTurnCount: 1,
  latestTurnText: 'quota exceeded',
  latestNonErrorTurnText: '第一段分析内容',
}};
const p1 = mod.extractAistudioPartialReply(realSnap, 0, 'quota exceeded');
if (p1 !== '第一段分析内容') throw new Error('unexpected partial reply: ' + p1);
const errOnlySnap = {{
  modelTurnCount: 1,
  latestTurnText: 'You have reached your quota limit',
  latestNonErrorTurnText: '',
}};
const p2 = mod.extractAistudioPartialReply(errOnlySnap, 0, 'You have reached your quota limit');
if (p2 !== '') throw new Error('error-only notice must not be salvaged: ' + p2);
const longCn = '测'.repeat(50); // 150 bytes UTF-8
const p3 = mod.extractAistudioPartialReply({{ modelTurnCount: 1, latestNonErrorTurnText: longCn }}, 0, '', 10);
if (Buffer.byteLength(p3, 'utf8') > 10 || p3.includes('\\uFFFD') || p3 !== '测测测') {{
  throw new Error('UTF-8 boundary truncation failed: ' + JSON.stringify(p3));
}}

// 3. waitForGeminiSettled early-exits on 2 skeleton ticks after 10s, but keeps waiting when loading=true
let callsSkeleton = 0;
const cdpSkeleton = {{
  async evalJs() {{
    callsSkeleton++;
    return {{ label: '', loading: false, hasChrome: false }};
  }},
}};
const okSkeleton = await mod.waitForGeminiSettled(cdpSkeleton, Date.now() - 15000, Date.now() + 30000);
if (okSkeleton !== false || callsSkeleton !== 2) {{
  throw new Error(`expected skeleton early exit in 2 ticks, got ok=${{okSkeleton}} calls=${{callsSkeleton}}`);
}}
let callsLoading = 0;
const cdpLoadingThenReady = {{
  async evalJs() {{
    callsLoading++;
    if (callsLoading <= 3) return {{ label: '', loading: true, hasChrome: false }};
    return {{ label: 'Pro', loading: false, hasChrome: true }};
  }},
}};
const okLoaded = await mod.waitForGeminiSettled(cdpLoadingThenReady, Date.now() - 15000, Date.now() + 30000);
if (okLoaded !== true || callsLoading !== 5) {{
  throw new Error(`expected loading->ready in 5 ticks, got ok=${{okLoaded}} calls=${{callsLoading}}`);
}}
console.log('OK');
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", js_harness],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)
        self.assertIn("OK", res.stdout)

    def test_soft_cooldown_deprioritizes_and_clears_without_emptying(self):
        import headless_resume as hr

        with hr._LOCK:
            orig_soft = dict(hr._SOFT_COOLDOWN)
            orig_busy = dict(hr._GEMINI_WEB_DISPATCH_BUSY)
            orig_as_busy = dict(hr._AISTUDIO_BUSY)
            hr._SOFT_COOLDOWN.clear()
            hr._GEMINI_WEB_DISPATCH_BUSY.clear()
            hr._AISTUDIO_BUSY.clear()
        try:
            with mock.patch.object(hr, "_active_delegate_account_counts_locked", return_value={}):
                with hr._LOCK:
                    hr._record_soft_failure_locked("gemini-web", "acct-1", threshold=2)
                    self.assertFalse(hr._is_soft_cooled_down_locked("gemini-web", "acct-1"))
                    self.assertEqual(hr._order_gemini_web_candidates_locked(["acct-1", "acct-2"]), ["acct-1", "acct-2"])

                    hr._record_soft_failure_locked("gemini-web", "acct-1", threshold=2)
                    self.assertTrue(hr._is_soft_cooled_down_locked("gemini-web", "acct-1"))
                    self.assertEqual(hr._order_gemini_web_candidates_locked(["acct-1", "acct-2"]), ["acct-2", "acct-1"])

                    # Cooling down all candidates must never empty the candidate list
                    hr._record_soft_failure_locked("gemini-web", "acct-2", threshold=1)
                    self.assertEqual(len(hr._order_gemini_web_candidates_locked(["acct-1", "acct-2"])), 2)

                    hr._clear_soft_cooldown_locked("gemini-web", "acct-1")
                    self.assertFalse(hr._is_soft_cooled_down_locked("gemini-web", "acct-1"))
                    self.assertEqual(hr._order_gemini_web_candidates_locked(["acct-1", "acct-2"]), ["acct-1", "acct-2"])

                    # aistudio-web threshold=1 cools down immediately
                    hr._record_soft_failure_locked("aistudio-web", "acct-1", threshold=1)
                    self.assertTrue(hr._is_soft_cooled_down_locked("aistudio-web", "acct-1"))
        finally:
            with hr._LOCK:
                hr._SOFT_COOLDOWN.clear()
                hr._SOFT_COOLDOWN.update(orig_soft)
                hr._GEMINI_WEB_DISPATCH_BUSY.clear()
                hr._GEMINI_WEB_DISPATCH_BUSY.update(orig_busy)
                hr._AISTUDIO_BUSY.clear()
                hr._AISTUDIO_BUSY.update(orig_as_busy)

    def test_aistudio_repeated_model_not_set_triggers_soft_cooldown_demotion(self):
        import headless_resume as hr

        with hr._LOCK:
            orig_soft = dict(hr._SOFT_COOLDOWN)
            hr._SOFT_COOLDOWN.clear()
        calls = []

        def fake_single(*, acct, **_kwargs):
            calls.append(acct)
            if acct == "acct-1":
                return {"ok": False, "reason": "model_not_set", "submission_state": "not_sent", "failure_stage": "model_settings"}
            return {"ok": True, "reply": "OK", "reason": "completed"}

        try:
            with mock.patch.object(hr, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2"]), \
                 mock.patch.object(hr, "_run_aistudio_web_single", side_effect=fake_single), \
                 mock.patch.object(hr, "_wait_for_idle_account"), \
                 mock.patch.object(hr, "_emit_activity"), \
                 mock.patch.object(hr, "_record_event"):
                # Call 1 & 2: acct-1 tried first, fails model_not_set, rotates to acct-2
                r1 = hr._run_aistudio_web_rotation(prompt_text="hi", model="Pro", thinking="high")
                r2 = hr._run_aistudio_web_rotation(prompt_text="hi", model="Pro", thinking="high")
                self.assertTrue(r1["ok"] and r2["ok"])
                # Call 3: acct-1 is now soft-cooled-down, so acct-2 is tried FIRST (no wasted acct-1 attempt)
                calls.clear()
                r3 = hr._run_aistudio_web_rotation(prompt_text="hi", model="Pro", thinking="high")
                self.assertTrue(r3["ok"])
                self.assertEqual(calls, ["acct-2"])
        finally:
            with hr._LOCK:
                hr._SOFT_COOLDOWN.clear()
                hr._SOFT_COOLDOWN.update(orig_soft)

    def test_aistudio_partial_reply_redaction_and_resumable_session_keeps_busy_balanced(self):
        import headless_resume as hr

        class _FakeProc:
            def poll(self):
                return None

        acct = "acct-test-resumable"
        sid = "s-resumable-test"
        # Split prefix so static secret scanners do not flag this synthetic redaction test fixture
        fake_secret = "AIza" + "SyA1234567890abcdef1234567890abcdef"
        with hr._LOCK:
            hr._AISTUDIO_SESSIONS.pop(sid, None)
            hr._AISTUDIO_BUSY.pop(acct, None)
        try:
            def _fake_guarded(_acct, _model, _timeout, _send):
                return {
                    "ok": False,
                    "reason": "timeout",
                    "submission_state": "unknown",
                    "failure_stage": "generation",
                    "partial_reply": f"已输出前半段 {fake_secret}",
                    "partial_reply_chars": 45,
                    "keep_session": True,
                    "resumable": True,
                    "session_id": sid,
                    "_proc": _FakeProc(),
                    "error": "AI Studio 网页端生成超时",
                }

            with mock.patch.object(hr, "_resolve_aistudio_account_order", return_value=[acct]), \
                 mock.patch.object(hr, "_aistudio_guarded_turn", side_effect=_fake_guarded), \
                 mock.patch.object(hr, "redact_secrets", side_effect=lambda s: s.replace(fake_secret, "<MASKED>")), \
                 mock.patch.object(hr, "_emit_activity"):
                out = hr._run_aistudio_web_rotation(
                    prompt_text="请分析架构",
                    account_id=acct,
                    model="Pro",
                    thinking="high",
                    timeout_seconds=60,
                    keep_session=True,
                )
            self.assertFalse(out["ok"])
            self.assertTrue(out.get("resumable"))
            self.assertEqual(out.get("session_id"), sid)
            self.assertIn("已输出前半段", out.get("partial_reply", ""))
            self.assertNotIn(fake_secret, out.get("partial_reply", ""))
            with hr._LOCK:
                self.assertIn(sid, hr._AISTUDIO_SESSIONS)
                self.assertEqual(hr._AISTUDIO_BUSY.get(acct, 0), 1)

            # Followup fails with resumable partial_reply -> session stays open & redacted
            with mock.patch.object(hr, "redact_secrets", side_effect=lambda s: s.replace(fake_secret, "<MASKED>")), \
                 mock.patch.object(hr, "_worker_rpc", return_value={
                "ok": False,
                "reason": "generation_internal_error",
                "keep_session": True,
                "resumable": True,
                "partial_reply": f"续接半段 {fake_secret}",
                "error": "internal error",
            }):
                f_out = hr.aistudio_followup(session_id=sid, prompt_text="继续", timeout_seconds=30)
            self.assertFalse(f_out["ok"])
            self.assertTrue(f_out.get("resumable"))
            self.assertNotIn(fake_secret, f_out.get("partial_reply", ""))
            with hr._LOCK:
                self.assertIn(sid, hr._AISTUDIO_SESSIONS)
                self.assertEqual(hr._AISTUDIO_BUSY.get(acct, 0), 1)
        finally:
            with hr._LOCK:
                hr._AISTUDIO_SESSIONS.pop(sid, None)
                hr._AISTUDIO_BUSY.pop(acct, None)

    def test_userscript_passive_dedup_skips_duplicate_and_allows_immediate_calls(self):
        user_js = (REPO_ROOT / "scripts" / "gemini-mcp-auto-resume.user.js").read_text(encoding="utf-8")
        start = user_js.index("let lastPassiveDefaultsAt = 0;")
        end = user_js.index("function isVisible(", start)
        snippet = user_js[start:end]
        js_harness = f"""
let posts = [];
let nowMs = 100000;
Date.now = () => nowMs;
let handoffRecommended = false;
let handoffSessionKb = 0;
let autoApproveEnabled = false;
let autoApproveOverridden = false;
let autoMentionEnabled = false;
let autoMentionOverridden = false;
let ownershipEpoch = 0;
let bridgeOwnership = {{ route: '', mode: 'unknown', pending: false, headlessPhase: 'idle' }};
const document = {{ hidden: false, title: 'Chat A' }};
const location = {{ href: 'https://gemini.google.com/app/abc123' }};
const currentResumeRoute = () => '/app/abc123';
const detectCurrentGoogleEmail = () => 'u@example.com';
const isCurrentRouteAutoResumeEnabled = () => true;
const getBridgeReportedLockModel = () => 'Pro';
const applyServerDefaultLockModel = () => {{}};
const resetHeadlessSyncState = () => {{}};
const syncHeadlessProgressFromSession = () => {{}};
const canManualPageAutomation = () => false;
const scheduleApproveCheck = () => {{}};
const updateHandoffBtn = () => {{}};
const localBridgePost = async (path, body) => {{
  posts.push({{ path, body }});
  return {{
    ok: true,
    watcher_enabled: true,
    session: {{ delegate_managed: false, resume_pending: false, delegate_retired: false, headless_phase: 'idle' }},
  }};
}};

{snippet}

(async () => {{
  // First passive call runs because bridgeOwnership.mode === 'unknown'
  await reportCurrentSession({{ passive: true }});
  if (posts.length !== 1) throw new Error('expected 1st passive call to post');

  // Second passive call within 15s with same state is skipped
  nowMs += 5000;
  await reportCurrentSession({{ passive: true }});
  if (posts.length !== 1) throw new Error('expected duplicate passive call within 15s to be skipped');

  // Immediate non-passive call is NEVER skipped
  await reportCurrentSession();
  if (posts.length !== 2) throw new Error('expected non-passive call to always post');

  // Passive call after 15s window expires runs again
  nowMs += 16000;
  await reportCurrentSession({{ passive: true }});
  if (posts.length !== 3) throw new Error('expected passive call after 15s to post');

  // fetchBridgeDefaults passive dedup within 15s
  posts = [];
  await fetchBridgeDefaults({{ passive: true }});
  nowMs += 5000;
  await fetchBridgeDefaults({{ passive: true }});
  if (posts.length !== 1) throw new Error('expected passive fetchBridgeDefaults to dedup within 15s');
  await fetchBridgeDefaults();
  if (posts.length !== 2) throw new Error('expected non-passive fetchBridgeDefaults to run immediately');
  console.log('OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run(
            ["node", "-e", js_harness],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)
        self.assertIn("OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
