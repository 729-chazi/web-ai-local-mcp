import asyncio
import importlib.util
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import headless_resume
import server
import task_bus


def _load_cli_module():
    cli_path = Path(__file__).resolve().parent.parent / "scripts" / "delegate-to-gemini.py"
    spec = importlib.util.spec_from_file_location("delegate_to_gemini_cli", cli_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    # Fake model text must not be written into the real raw-debug directory.
    parse_json = mod._extract_json_object_from_text
    mod._extract_json_object_from_text = lambda raw_text, *, save_debug=True: parse_json(raw_text, save_debug=False)
    # 测试不读开发机 .env 里的全局规则文件（v2.4.1 起每次复审会带上）
    mod._configured_rule_files = lambda: []
    return mod


def _make_req(
    method: str = "POST",
    path: str = "/activity/delegate/tasks",
    headers: dict[str, str] | None = None,
    body_obj: dict | None = None,
    client_host: str = "127.0.0.1",
):
    from starlette.requests import Request

    raw_body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8") if body_obj is not None else b""
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": (client_host, 54321),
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

class _FakeHttpResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _ScriptedOpener:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self._bound_task = None

    def open(self, req, timeout=None):
        headers = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        self.calls.append(
            {
                "method": req.get_method(),
                "url": req.full_url,
                "headers": headers,
                "body": body,
                "timeout": timeout,
            }
        )
        if not self._responses:
            raise AssertionError(f"Unexpected HTTP call: {req.get_method()} {req.full_url}")
        status, payload = self._responses.pop(0)
        if isinstance(payload, dict) and isinstance(payload.get("task"), dict):
            payload = json.loads(json.dumps(payload))
            task = payload["task"]
            if req.get_method() == "POST" and "/activity/delegate/tasks" in req.full_url and isinstance(body, dict):
                tok = str(body.get("control_request_token") or "")
                tid = task.get("task_id") or "dt-00000001"
                if not (isinstance(tid, str) and len(tid) == 11 and tid.startswith("dt-")):
                    tid = f"dt-{abs(hash(tid)) & 0xFFFFFFFF:08x}"
                self._bound_task = {
                    "token": tok,
                    "task_id": tid,
                    "created_at": task.get("created_at") or "2026-12-20 12:00:00",
                    "cwd": body.get("cwd") or "",
                    "mode": body.get("mode") or "review",
                    "prompt": str(body.get("prompt") or "").strip(),
                    "account_id": str(body.get("account_id") or ""),
                }
            if self._bound_task:
                payload.setdefault("control_request_token", self._bound_task["token"])
                task["task_id"] = self._bound_task["task_id"]
                task.setdefault("created_at", self._bound_task["created_at"])
                task.setdefault("cwd", self._bound_task["cwd"])
                task.setdefault("mode", self._bound_task["mode"])
                task.setdefault("prompt", self._bound_task["prompt"])
                task.setdefault("account_id", self._bound_task["account_id"])
                task["is_terminal"] = task.get("state") in {"passed", "failed", "needs_human", "cancelled"}
                if isinstance(task.get("report"), dict):
                    task["report"].setdefault("task_id", self._bound_task["task_id"])
        return _FakeHttpResponse(status, payload)


class TestDelegateDispatchAndCli(unittest.TestCase):
    def setUp(self):
        task_bus.clear_all_tasks_for_testing()

    def tearDown(self):
        task_bus.clear_all_tasks_for_testing()

    def _local_headers(self):
        return {
            "host": "127.0.0.1:8765",
            "origin": "http://127.0.0.1:8765",
            "content-type": "application/json",
            "x-mcp-secret": server.get_or_create_secret(rotate=False),
        }

    def test_create_task_with_cdp_dispatch_success(self):
        req = _make_req(
            headers=self._local_headers(),
            body_obj={"mode": "verify-and-review", "prompt": "Check tests", "dispatch": True},
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
            server,
            "dispatch_delegate_task",
            return_value={"ok": True, "chatUrl": "https://gemini.google.com/app/abc123"},
        ) as m_disp:
            resp = asyncio.run(server.activity_delegate_create_task(req))

        self.assertEqual(resp.status_code, 201)
        data = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["dispatch"]["chatUrl"], "https://gemini.google.com/app/abc123")
        self.assertEqual(data["task"]["state"], "pending")
        self.assertTrue(m_disp.called)
        kwargs = m_disp.call_args.kwargs
        self.assertIn(data["task"]["task_id"], kwargs["prompt_text"])
        self.assertEqual(kwargs["mention"], "Web AI Local MCP")

    def test_create_task_with_cdp_dispatch_needs_human(self):
        req = _make_req(
            headers=self._local_headers(),
            body_obj={"mode": "review", "prompt": "Review diff", "dispatch": True},
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
            server,
            "dispatch_delegate_task",
            return_value={"ok": False, "needs_human": True, "reason": "auth_required", "error": "Please sign in"},
        ):
            resp = asyncio.run(server.activity_delegate_create_task(req))

        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.body.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertTrue(data["needs_human"])
        self.assertEqual(data["task"]["state"], "needs_human")

    def test_create_task_with_cdp_dispatch_failed_cancels_and_redacts(self):
        secret_val = server.get_or_create_secret(rotate=False)
        req = _make_req(
            headers=self._local_headers(),
            body_obj={"mode": "verify", "prompt": "Run unit tests", "dispatch": True},
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
            server,
            "dispatch_delegate_task",
            return_value={"ok": False, "error": f"boom {secret_val}"},
        ):
            resp = asyncio.run(server.activity_delegate_create_task(req))

        self.assertEqual(resp.status_code, 502)
        data = json.loads(resp.body.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "dispatch_failed")
        self.assertEqual(data["task"]["state"], "cancelled")
        self.assertNotIn(secret_val, data["message"])
        self.assertNotIn(secret_val, data["dispatch"]["error"])

    def test_dispatch_false_string_and_invalid_account_and_live_race(self):
        # "dispatch": "false" string must NOT trigger CDP dispatch
        req_false = _make_req(
            headers=self._local_headers(),
            body_obj={"mode": "verify", "prompt": "No CDP", "dispatch": "false"},
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
            server, "dispatch_delegate_task"
        ) as m_disp:
            resp_false = asyncio.run(server.activity_delegate_create_task(req_false))
        self.assertEqual(resp_false.status_code, 201)
        self.assertFalse(m_disp.called)

        # Invalid account_id rejected with 400 before creating task
        req_bad_acct = _make_req(
            headers=self._local_headers(),
            body_obj={"mode": "verify", "prompt": "Bad acct", "account_id": "../evil", "dispatch": True},
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True):
            resp_bad = asyncio.run(server.activity_delegate_create_task(req_bad_acct))
        self.assertEqual(resp_bad.status_code, 400)

        # If Gemini already claimed task while CDP returned submit_unconfirmed, do NOT cancel or return 502
        task_bus.clear_all_tasks_for_testing()
        def _claim_during_dispatch(**kwargs):
            tid = kwargs["task_id"]
            # Unargued claim must NOT steal a 'dispatching' task
            self.assertIsNone(task_bus.claim_pending_task(""))
            # Targeted claim by task_id succeeds
            task_bus.claim_pending_task(tid)
            return {"ok": False, "reason": "submit_unconfirmed", "error": "timed out waiting"}

        req_race = _make_req(
            headers=self._local_headers(),
            body_obj={"mode": "verify", "prompt": "Race test", "dispatch": True},
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
            server, "dispatch_delegate_task", side_effect=_claim_during_dispatch
        ):
            resp_race = asyncio.run(server.activity_delegate_create_task(req_race))
        self.assertEqual(resp_race.status_code, 201)
        data_race = json.loads(resp_race.body.decode("utf-8"))
        self.assertTrue(data_race["ok"])
        self.assertEqual(data_race["task"]["state"], "running")

    def test_headless_resume_dispatch_rpc_wrapper(self):
        fake_stdin = io.StringIO()
        fake_proc = type("FakeProc", (), {"stdin": fake_stdin, "stdout": io.StringIO()})()

        def _fake_readline(_proc, _timeout):
            sent = json.loads(fake_stdin.getvalue().strip())
            return json.dumps(
                {"id": sent["id"], "ok": True, "chatUrl": "https://gemini.google.com/app/xyz", "attachedCount": 1}
            )

        with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=fake_proc), mock.patch.object(
            headless_resume,
            "_worker_rpc",
            side_effect=_rpc_from_readline(_fake_readline),
        ):
            res = headless_resume.dispatch_delegate_task(
                task_id="dlg_123",
                prompt_text="Run get_pending_task",
                mention="Web AI Local MCP",
                attachments=["/tmp/a.png"],
                account_id="acct-1",
            )
        self.assertTrue(res["ok"])
        sent = json.loads(fake_stdin.getvalue().strip())
        self.assertEqual(sent["cmd"], "dispatch")
        self.assertEqual(sent["task_id"], "dlg_123")
        self.assertEqual(sent["attachments"], ["/tmp/a.png"])
        self.assertEqual(sent["account_id"], "acct-1")

        # Invalid account_id returns structured error instead of raising
        res_bad = headless_resume.dispatch_delegate_task(
            task_id="dlg_bad", prompt_text="hi", account_id="bad/acct"
        )
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["reason"], "invalid_account")

        # Mismatched RPC id fails cleanly
        fake_stdin2 = io.StringIO()
        fake_proc2 = type("FakeProc", (), {"stdin": fake_stdin2, "stdout": io.StringIO()})()
        with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=fake_proc2), mock.patch.object(
            headless_resume,
            "_worker_rpc",
            side_effect=_rpc_from_readline(lambda _p, _t: json.dumps({"id": "wrong_id", "ok": True})),
        ):
            res_mismatch = headless_resume.dispatch_delegate_task(task_id="dlg_mis", prompt_text="hi")
        self.assertFalse(res_mismatch["ok"])
        self.assertEqual(res_mismatch["reason"], "worker_error")

    def test_headless_resume_dispatch_worker_unavailable(self):
        with mock.patch.object(headless_resume, "_ensure_worker_locked", side_effect=RuntimeError("node not found")):
            res = headless_resume.dispatch_delegate_task(task_id="dlg_456", prompt_text="hello")
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("reason"), "worker_unavailable")

    def test_dispatch_rotates_on_presend_no_picker_and_respects_pinned_and_sent(self):
        tried: list[str] = []
        chat_url = "https://" + "gemini." + "google" + ".com" + "/app/rot123"
        def _fake_rpc(payload, _timeout, **_kw):
            acct = payload["account_id"]
            tried.append(acct)
            if acct == "acct-1":
                return {"ok": False, "reason": "model_lock_blocked", "status": "no_picker", "submission_state": "not_sent"}
            return {"ok": True, "chatUrl": chat_url, "attachedCount": 0}
        with mock.patch.dict(os.environ, {"MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-3", "MCP_GEMINI_WEB_ACCOUNTS": ""}, clear=False), \
             mock.patch.object(headless_resume, "_DEFAULT_ACCOUNT_ID", "acct-1"), \
             mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-3", "acct-1", "acct-2"]), \
             mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
             mock.patch.object(headless_resume, "_worker_rpc", side_effect=_fake_rpc), \
             mock.patch.object(headless_resume, "_register_delegate_watch") as m_watch:
            res = headless_resume.dispatch_delegate_task(task_id="dlg_rot1", prompt_text="review")
        self.assertTrue(res["ok"])
        self.assertEqual(tried, ["acct-1", "acct-2"])
        self.assertEqual(res["account_id"], "acct-2")
        self.assertEqual(m_watch.call_args.kwargs["account_id"], "acct-2")
        tried.clear()
        with mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2"]), \
             mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
             mock.patch.object(headless_resume, "_worker_rpc", side_effect=_fake_rpc):
            self.assertFalse(headless_resume.dispatch_delegate_task(task_id="dlg_rot2", prompt_text="review", account_id="acct-1")["ok"])
        self.assertEqual(tried, ["acct-1"])
        with mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2"]), \
             mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
             mock.patch.object(headless_resume, "_worker_rpc", return_value={"ok": False, "reason": "submit_unconfirmed"}) as m_u:
            self.assertFalse(headless_resume.dispatch_delegate_task(task_id="dlg_rot3", prompt_text="review")["ok"])
        self.assertEqual(m_u.call_count, 1)
        worker_src = (Path(__file__).resolve().parent.parent / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        self.assertIn("await cdp.send('Page.bringToFront').catch(() => {});", worker_src)
        self.assertIn("gemini-no-picker-", worker_src)
        self.assertIn("status: 'quota_exhausted'", worker_src)

    def test_dispatch_rotates_on_presend_model_quota_option_and_thinking_not_high(self):
        chat_url = "https://" + "gemini." + "google" + ".com" + "/app/rotquota1"
        for failure in (
            {"ok": False, "reason": "model_lock_blocked", "status": "quota_exhausted", "submission_state": "not_sent"},
            {"ok": False, "reason": "model_lock_blocked", "status": "option_not_found", "submission_state": "not_sent"},
            {"ok": False, "reason": "thinking_not_high", "submission_state": "not_sent"},
        ):
            tried: list[str] = []
            def _fake_rpc(payload, _timeout, _failure=failure, _tried=tried, **_kw):
                acct = payload["account_id"]
                _tried.append(acct)
                if acct == "acct-1":
                    return dict(_failure)
                return {"ok": True, "chatUrl": chat_url, "attachedCount": 0}
            with mock.patch.dict(os.environ, {"MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-3", "MCP_GEMINI_WEB_ACCOUNTS": ""}, clear=False), \
                 mock.patch.object(headless_resume, "_DEFAULT_ACCOUNT_ID", "acct-1"), \
                 mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-3", "acct-1", "acct-2"]), \
                 mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(headless_resume, "_worker_rpc", side_effect=_fake_rpc), \
                 mock.patch.object(headless_resume, "_register_delegate_watch") as m_watch:
                res = headless_resume.dispatch_delegate_task(task_id="dlg_rot_q", prompt_text="review")
            self.assertTrue(res["ok"], f"expected rotation success for {failure}")
            self.assertEqual(tried, ["acct-1", "acct-2"])
            self.assertEqual(res["account_id"], "acct-2")
            self.assertEqual(m_watch.call_args.kwargs["account_id"], "acct-2")

        # Never rotate when submission_state != not_sent
        with mock.patch.object(headless_resume, "_DEFAULT_ACCOUNT_ID", "acct-1"), \
             mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2"]), \
             mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
             mock.patch.object(
                 headless_resume,
                 "_worker_rpc",
                 return_value={"ok": False, "reason": "thinking_not_high"},
             ) as m_no_state:
            self.assertFalse(headless_resume.dispatch_delegate_task(task_id="dlg_rot_ns", prompt_text="review")["ok"])
        self.assertEqual(m_no_state.call_count, 1)

    def test_cli_passed_and_failed_exit_codes(self):
        cli = _load_cli_module()
        opener_pass = _ScriptedOpener(
            [
                (201, {"ok": True, "task": {"task_id": "dlg_pass", "state": "pending"}}),
                (
                    200,
                    {
                        "ok": True,
                        "task": {
                            "task_id": "dlg_pass",
                            "state": "passed",
                            "report": {"status": "passed", "summary": "All 39 tests pass.", "issues": []},
                        },
                    },
                ),
            ]
        )
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            code = cli.main(["--backend", "gemini-web", "--mode", "verify", "--prompt", "Run tests", "--port", "8765"], opener=opener_pass)
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["state"], "passed")
        self.assertEqual(opener_pass.calls[0]["headers"]["origin"], "http://127.0.0.1:8765")
        self.assertEqual(opener_pass.calls[0]["headers"]["content-type"], "application/json")
        self.assertTrue(opener_pass.calls[0]["body"]["dispatch"])
        self.assertEqual(opener_pass.calls[0]["timeout"], 260.0)

        opener_short = _ScriptedOpener(
            [
                (201, {"ok": True, "task": {"task_id": "dlg_short", "state": "pending"}}),
                (
                    200,
                    {
                        "ok": True,
                        "task": {
                            "task_id": "dlg_short",
                            "state": "passed",
                            "report": {"status": "passed", "summary": "OK", "issues": []},
                        },
                    },
                ),
            ]
        )
        buf_short = io.StringIO()
        with mock.patch.object(sys, "stdout", buf_short):
            code_short = cli.main(
                ["--backend", "gemini-web", "--mode", "verify", "--prompt", "Quick", "--timeout", "45"],
                opener=opener_short,
            )
        self.assertEqual(code_short, 0)
        self.assertEqual(opener_short.calls[0]["timeout"], 45.0)

        opener_min = _ScriptedOpener(
            [
                (201, {"ok": True, "task": {"task_id": "dlg_min", "state": "pending"}}),
                (
                    200,
                    {
                        "ok": True,
                        "task": {
                            "task_id": "dlg_min",
                            "state": "passed",
                            "report": {"status": "passed", "summary": "OK", "issues": []},
                        },
                    },
                ),
            ]
        )
        buf_min = io.StringIO()
        with mock.patch.object(sys, "stdout", buf_min):
            code_min = cli.main(
                ["--backend", "gemini-web", "--mode", "verify", "--prompt", "Tiny", "--timeout", "5"],
                opener=opener_min,
            )
        self.assertEqual(code_min, 0)
        self.assertEqual(opener_min.calls[0]["timeout"], 15.0)

        opener_fail = _ScriptedOpener(
            [
                (201, {"ok": True, "task": {"task_id": "dlg_fail", "state": "pending"}}),
                (
                    200,
                    {
                        "ok": True,
                        "task": {
                            "task_id": "dlg_fail",
                            "state": "failed",
                            "report": {
                                "status": "failed",
                                "summary": "1 blocker found",
                                "tests_passed": False,
                                "blockers": ["app.py:12 NPE"],
                                "mediums": [],
                                "minors": [],
                                "next_actions": ["Fix null check in app.py:12"],
                            },
                        },
                    },
                ),
            ]
        )
        buf2 = io.StringIO()
        with mock.patch.object(sys, "stdout", buf2):
            code2 = cli.main(
                ["--mode", "review", "--prompt", "Review", "--no-cdp", "--format", "text", "--secret", "tok123"],
                opener=opener_fail,
            )
        self.assertEqual(code2, 1)
        self.assertFalse(opener_fail.calls[0]["body"]["dispatch"])
        self.assertEqual(opener_fail.calls[0]["timeout"], 15.0)
        self.assertEqual(opener_fail.calls[0]["headers"]["x-mcp-secret"], "tok123")
        txt_out = buf2.getvalue()
        self.assertIn("Blockers:", txt_out)
        self.assertIn("app.py:12 NPE", txt_out)
        self.assertIn("Next actions:", txt_out)

    def test_cli_needs_human_and_non_loopback_rejection(self):
        cli = _load_cli_module()
        opener_human = _ScriptedOpener(
            [
                (
                    200,
                    {
                        "ok": False,
                        "needs_human": True,
                        "task": {"task_id": "dlg_login", "state": "needs_human"},
                        "message": "Sign in required",
                    },
                )
            ]
        )
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            code = cli.main(["--backend", "gemini-web", "--prompt", "Check UI"], opener=opener_human)
        self.assertEqual(code, 4)

        buf_err = io.StringIO()
        with mock.patch.object(sys, "stdout", buf_err):
            code_err = cli.main(["--host", "example.com", "--prompt", "Hi"])
        self.assertEqual(code_err, 2)
        self.assertEqual(json.loads(buf_err.getvalue())["error"], "non_loopback_host")




# These tests use the real local result writer; isolate it even outside the offline sandbox.
def setUpModule():
    import tempfile
    from pathlib import Path
    from unittest.mock import patch
    import delegate_records
    global _private_records_tmp, _private_records_patch
    _private_records_tmp = tempfile.TemporaryDirectory()
    _private_records_patch = patch.object(delegate_records, "RECORD_HOME", Path(_private_records_tmp.name) / "private")
    _private_records_patch.start()


def tearDownModule():
    _private_records_patch.stop()
    _private_records_tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
