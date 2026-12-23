import asyncio
import io
import json
import os
import unittest
from unittest import mock

import headless_resume
import server


def _make_watcher_req(path: str, body_obj: dict):
    from starlette.requests import Request

    raw_body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    raw_headers = [
        (b"host", b"127.0.0.1:8765"),
        (b"origin", b"https://gemini.google.com"),
        (b"content-type", b"application/json"),
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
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



def _rpc_from_readline(fake_readline):
    """把旧式「写一行、读一行」的假工作进程接到 headless_resume._worker_rpc 上（v2.4 起按 id 多路调用）。"""

    def rpc(payload, timeout_s, proc=None, guard_account="", **_extra):
        payload = {"id": "rpc-test", **payload}
        proc.stdin.write(json.dumps(payload) + "\n")
        res = json.loads(fake_readline(proc, timeout_s))
        if str(res.get("id") or "") != payload["id"]:
            raise RuntimeError("无头浏览器工作进程响应 ID 不匹配")
        return res

    return rpc

class TestModelLockV222(unittest.TestCase):
    def setUp(self):
        self._orig_sessions = dict(headless_resume._WATCHED_SESSIONS)
        self._orig_enabled = headless_resume._ENABLED
        headless_resume._WATCHED_SESSIONS.clear()

    def tearDown(self):
        headless_resume._WATCHED_SESSIONS.clear()
        headless_resume._WATCHED_SESSIONS.update(self._orig_sessions)
        headless_resume._ENABLED = self._orig_enabled

    def test_sanitize_lock_model(self):
        self.assertEqual(headless_resume._sanitize_lock_model("Pro"), "Pro")
        self.assertEqual(headless_resume._sanitize_lock_model("Gemini 2.5 Pro"), "Gemini 2.5 Pro")
        self.assertEqual(headless_resume._sanitize_lock_model("off"), "")
        self.assertEqual(headless_resume._sanitize_lock_model("NONE"), "")
        self.assertEqual(headless_resume._sanitize_lock_model(""), "")
        self.assertEqual(headless_resume._sanitize_lock_model("Pro;rm -rf /"), "")
        self.assertEqual(headless_resume._sanitize_lock_model("a" * 40), "")

    def test_register_and_trigger_forward_lock_model_and_clear(self):
        url = "https://gemini.google.com/app/testlock123"
        with mock.patch.object(headless_resume, "_save_watcher_config_locked"):
            sess = headless_resume.register_watched_session(url, title="T", lock_model="Pro")
        self.assertEqual(sess.get("lock_model"), "Pro")

        # Trigger without explicit lock_model inherits session's lock_model
        fake_stdin = io.StringIO()
        fake_proc = type("FakeProc", (), {"stdin": fake_stdin, "stdout": io.StringIO()})()

        def _fake_readline(_proc, _timeout):
            sent = json.loads(fake_stdin.getvalue().strip().splitlines()[-1])
            return json.dumps({
                "id": sent["id"],
                "ok": True,
                "reason": "resumed",
                "fingerprint": "fp1",
                "resume_attempt": {
                    "id": sent["resume_attempt_id"],
                    "kind": "sentinel",
                    "user_turns": 1,
                    "fingerprint_hash": "a" * 64,
                },
            })

        headless_resume._ENABLED = True
        with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=fake_proc), mock.patch.object(
            headless_resume, "_worker_rpc", side_effect=_rpc_from_readline(_fake_readline)
        ), mock.patch.object(headless_resume, "_save_watcher_config_locked"):
            res = headless_resume.trigger_headless_resume(url, source="poll")
        self.assertTrue(res["ok"])
        sent = json.loads(fake_stdin.getvalue().strip())
        self.assertEqual(sent["lock_model"], "Pro")

        # Explicitly disabling lock_model marks it "off" on the session so it overrides MCP_HEADLESS_LOCK_MODEL
        with mock.patch.object(headless_resume, "_save_watcher_config_locked"):
            sess2 = headless_resume.register_watched_session(url, title="T", lock_model="")
        self.assertEqual(sess2.get("lock_model"), "off")

        # Verify explicit "off" overrides MCP_HEADLESS_LOCK_MODEL during poll trigger and dispatch
        fake_stdin2 = io.StringIO()
        fake_proc2 = type("FakeProc", (), {"stdin": fake_stdin2, "stdout": io.StringIO()})()

        def _fake_readline2(_proc, _timeout):
            sent2 = json.loads(fake_stdin2.getvalue().strip().splitlines()[-1])
            return json.dumps({"id": sent2["id"], "ok": True, "reason": "idle"})

        with mock.patch.dict(os.environ, {"MCP_HEADLESS_LOCK_MODEL": "Pro"}), mock.patch.object(
            headless_resume, "_ensure_worker_locked", return_value=fake_proc2
        ), mock.patch.object(headless_resume, "_worker_rpc", side_effect=_rpc_from_readline(_fake_readline2)), mock.patch.object(
            headless_resume, "_save_watcher_config_locked"
        ):
            headless_resume._WATCHED_SESSIONS[url]["last_resumed_at"] = 0
            headless_resume.trigger_headless_resume(url, source="poll")
        sent_poll = json.loads(fake_stdin2.getvalue().strip())
        self.assertEqual(sent_poll["lock_model"], "off")

    def test_lock_model_persists_across_save_and_restore(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            cfg_file = cfg_dir / "watcher.json"
            url1 = "https://gemini.google.com/app/persist1"
            url2 = "https://gemini.google.com/app/persist2"
            with mock.patch.object(headless_resume, "_WATCHER_CONFIG_DIR", cfg_dir), mock.patch.object(
                headless_resume, "_WATCHER_CONFIG_FILE", cfg_file
            ):
                headless_resume._ENABLED = False
                headless_resume.register_watched_session(url1, title="One", lock_model="Pro")
                headless_resume.register_watched_session(url2, title="Two", lock_model="off")
                headless_resume._WATCHED_SESSIONS.clear()
                headless_resume.restore_watcher_config()
                self.assertEqual(headless_resume._WATCHED_SESSIONS[url1]["lock_model"], "Pro")
                self.assertEqual(headless_resume._WATCHED_SESSIONS[url2]["lock_model"], "off")

    def test_dispatch_delegate_uses_env_lock_model_fallback_and_explicit_off(self):
        fake_stdin = io.StringIO()
        fake_proc = type("FakeProc", (), {"stdin": fake_stdin, "stdout": io.StringIO()})()

        def _fake_readline(_proc, _timeout):
            sent = json.loads(fake_stdin.getvalue().strip().splitlines()[-1])
            return json.dumps({"id": sent["id"], "ok": True, "chatUrl": "https://gemini.google.com/app/abc"})

        with mock.patch.dict(os.environ, {"MCP_HEADLESS_LOCK_MODEL": "Pro"}), mock.patch.object(
            headless_resume, "_ensure_worker_locked", return_value=fake_proc
        ), mock.patch.object(headless_resume, "_worker_rpc", side_effect=_rpc_from_readline(_fake_readline)):
            res = headless_resume.dispatch_delegate_task(task_id="dlg_m1", prompt_text="Check")
            res_off = headless_resume.dispatch_delegate_task(task_id="dlg_m2", prompt_text="Check", lock_model="off")
        self.assertTrue(res["ok"])
        self.assertTrue(res_off["ok"])
        lines = [json.loads(line) for line in fake_stdin.getvalue().strip().splitlines()]
        self.assertEqual(lines[0]["lock_model"], "Pro")
        self.assertEqual(lines[1]["lock_model"], "off")

    def test_run_aistudio_web_task_rpc_and_route_and_local_subagent(self):
        import local_subagent

        fake_stdin = io.StringIO()
        fake_proc = type("FakeProc", (), {"stdin": fake_stdin, "stdout": io.StringIO()})()

        def _fake_readline(_proc, _timeout):
            sent = json.loads(fake_stdin.getvalue().strip().splitlines()[-1])
            return json.dumps(
                {
                    "id": sent["id"],
                    "ok": True,
                    "reason": "completed",
                    "text": '{"status":"passed","summary":"OK"}',
                    "model": sent["model"],
                    "thinking": sent["thinking"],
                    "attachedCount": 0,
                }
            )

        with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=fake_proc), mock.patch.object(
            headless_resume, "_worker_rpc", side_effect=_rpc_from_readline(_fake_readline)
        ):
            res = headless_resume.run_aistudio_web_task(prompt_text="Review code", model="Pro", thinking="high")
        self.assertTrue(res["ok"])
        sent = json.loads(fake_stdin.getvalue().strip())
        self.assertEqual(sent["cmd"], "aistudio_web")
        self.assertEqual(sent["model"], "Pro")
        self.assertEqual(sent["thinking"], "high")

        # local_subagent falls back to built-in run_aistudio_web_task when LOCAL_MCP_EXTERNAL_AI_CMD is unset
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
            headless_resume,
            "run_aistudio_web_task",
            return_value={"ok": True, "text": "Built-in AI Studio Web OK", "model": "Pro", "thinking": "high"},
        ) as m_web:
            os.environ.pop("LOCAL_MCP_EXTERNAL_AI_CMD", None)
            report = asyncio.run(
                local_subagent.run_parallel_web_subagents(
                    [{"id": "t1", "prompt": "Inspect screenshot"}],
                    backend="aistudio_web",
                )
            )
        self.assertEqual(report["succeeded"], 1)
        self.assertEqual(report["results"][0]["text"], "Built-in AI Studio Web OK")
        self.assertTrue(m_web.called)

        # HTTP route /activity/delegate/aistudio-web
        req_as = _make_watcher_req(
            "/activity/delegate/aistudio-web",
            {"prompt": "Check diff", "model": "Pro", "thinking": "high"},
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
            server, "_is_delegate_authorized", return_value=True
        ), mock.patch.object(
            server,
            "run_aistudio_web_task",
            return_value={"ok": True, "text": '{"status":"passed"}', "model": "Pro", "thinking": "high"},
        ) as m_route:
            resp = asyncio.run(server.activity_delegate_aistudio_web(req_as))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(m_route.called)

    def test_server_watcher_routes_forward_lock_model(self):
        req_reg = _make_watcher_req(
            "/activity/watcher/register",
            {"url": "https://gemini.google.com/app/route1", "title": "R", "lock_model": "Pro"},
        )
        with mock.patch.object(server, "register_watched_session", return_value={"lock_model": "Pro"}) as m_reg:
            resp = asyncio.run(server.activity_watcher_register(req_reg))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(m_reg.call_args.kwargs.get("lock_model"), "Pro")

        req_trig = _make_watcher_req(
            "/activity/watcher/trigger",
            {"url": "https://gemini.google.com/app/route1", "fingerprint": "f1", "lock_model": "Flash"},
        )
        with mock.patch.object(server, "trigger_headless_resume", return_value={"ok": True}) as m_trig:
            resp2 = asyncio.run(server.activity_watcher_trigger(req_trig))
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(m_trig.call_args.kwargs.get("lock_model"), "Flash")

    def test_two_step_neon_high_model_lock_and_userscript_v176(self):
        from pathlib import Path

        repo_root = Path(__file__).resolve().parent.parent
        self.assertEqual(headless_resume._sanitize_lock_model("Pro 高"), "Pro 高")
        self.assertEqual(headless_resume._normalize_explicit_lock_model("Pro 高"), "Pro 高")

        worker_src = (repo_root / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        self.assertIn('gem-menu-item[value="thinking_level"]', worker_src)
        self.assertIn("parseModelTarget", worker_src)
        self.assertIn("matchesPickerLabel", worker_src)
        self.assertIn("task_mode_base_locked", worker_src)
        self.assertIn("gem-segmented-button-action", worker_src)
        self.assertIn("model_downgraded", worker_src)

        userscript_src = (repo_root / "scripts" / "gemini-mcp-auto-resume.user.js").read_text(encoding="utf-8")
        self.assertIn("// @version      1.7.14", userscript_src)
        self.assertIn("defaultModelLockTarget: 'Pro 高'", userscript_src)
        self.assertIn('gem-menu-item[value="thinking_level"]', userscript_src)
        self.assertIn("parseModelTarget", userscript_src)
        self.assertIn("detectGeminiPageMode", userscript_src)
        self.assertIn("getEffectiveModelLockTarget", userscript_src)
        self.assertIn("task_mode_base_locked", userscript_src)

    def test_summarize_command_skips_nested_heredoc_and_folds_multiline_call(self):
        nested = (
            "python3 - <<'PY'\n"
            "import base64, json, subprocess, time\n\n"
            'script = r"""\n'
            "set -e\n"
            "python3 - <<'EOF'\n"
            "import json, sqlite3, os\n"
            "cfg = json.load(open('/opt/demo-app/server/config.json'))\n"
            "EOF\n"
            '"""\n'
            "PY"
        )
        s1 = server._summarize_command(nested, 100)
        self.assertNotIn('script = r"""', s1)
        self.assertIn("cfg = json.load", s1)

        multiline_call = (
            "python3 - <<'PY'\n"
            "import base64, json, subprocess\n"
            "out = json.loads(subprocess.check_output([\n"
            '    "aliyun", "ecs", "DescribeInvocationResults",\n'
            '    "--RegionId", "cn-beijing",\n'
            "], text=True))\n"
            "PY"
        )
        s2 = server._summarize_command(multiline_call, 120)
        self.assertIn("aliyun", s2)
        self.assertIn("DescribeInvocationResults", s2)

    def test_short_rate_retry_delay_and_single_auto_retry(self):
        res_short = {
            "ok": False,
            "reason": "quota_exceeded",
            "error": "AI Studio 网页端配额受限：Rate limit exceeded. Retry in 25 seconds.",
        }
        kind = headless_resume._classify_aistudio_quota_notice(res_short)
        self.assertEqual(kind, "short_rate")
        self.assertEqual(headless_resume._aistudio_short_retry_delay(res_short, kind), 25)

        # Daily notices must never be treated as short retry delays
        res_daily = {
            "ok": False,
            "reason": "quota_exceeded",
            "error": "AI Studio 网页端配额受限：Daily quota exceeded. Retry in 30 seconds.",
        }
        self.assertIsNone(headless_resume._aistudio_short_retry_delay(res_daily, "daily"))

        # Single bounded wait + auto-retry through REAL _run_aistudio_web_rotation
        single_fail = {
            "ok": False,
            "reason": "quota_exceeded",
            "failure_stage": "quota",
            "submission_state": "rejected",
            "error": "AI Studio 网页端配额受限：Rate limit exceeded. Retry in 15 seconds.",
        }
        single_ok = {"ok": True, "text": "retried ok", "account_id": "acct-1"}
        headless_resume.reset_aistudio_quota_state(clear_disk=False)
        now_box = [1798000000.0]

        def _fake_sleep(sec):
            now_box[0] += sec

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-1"}, clear=False), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=[single_fail, single_ok]
        ) as m_single, mock.patch.object(headless_resume.time, "time", side_effect=lambda: now_box[0]), mock.patch.object(
            headless_resume.time, "sleep", side_effect=_fake_sleep
        ) as m_sleep, mock.patch.object(headless_resume, "_emit_activity"):
            out = headless_resume.run_aistudio_web_task(prompt_text="check", model="Pro", timeout_seconds=180.0)
        headless_resume.reset_aistudio_quota_state(clear_disk=False)
        self.assertTrue(out["ok"])
        self.assertEqual(out.get("short_rate_waited_seconds"), 17)
        self.assertEqual(m_single.call_count, 2)
        m_sleep.assert_called_once_with(17.0)

    def test_zero_quota_doctor_includes_delegate_accounts(self):
        snap = headless_resume.get_aistudio_doctor_snapshot()
        self.assertIn("ai_studio_model", snap)
        self.assertIn("accounts", snap)
        report = server._run_environment_doctor()
        ids = {c.get("id") for c in report.get("checks", [])}
        self.assertIn("delegate_accounts", ids)


if __name__ == "__main__":
    unittest.main()
