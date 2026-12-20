import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import secrets_guard
import server
import task_bus


def _make_req(
    method: str = "GET",
    path: str = "/activity/delegate/tasks",
    headers: dict[str, str] | None = None,
    client_host: str = "127.0.0.1",
    body: bytes = b"",
    query_string: bytes = b"",
    path_params: dict[str, str] | None = None,
):
    from starlette.requests import Request

    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string,
        "headers": raw_headers,
        "client": (client_host, 54321),
        "server": ("127.0.0.1", 8765),
        "path_params": path_params or {},
    }
    sent = False

    async def _receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return Request(scope, _receive)


class TestV22Batch1DelegateTaskBus(unittest.TestCase):
    def setUp(self) -> None:
        task_bus.clear_all_tasks_for_testing()

    def tearDown(self) -> None:
        task_bus.clear_all_tasks_for_testing()

    def test_create_claim_report_and_long_poll_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir).resolve()
            img = repo / "ui.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

            created = task_bus.create_task(
                mode="verify-and-review",
                prompt="Run unit tests and review git diff.",
                cwd=str(repo),
                test_cmd="pytest -q",
                attachments=[str(img)],
            )
            tid = created["task_id"]
            self.assertEqual(created["state"], "pending")
            self.assertEqual(created["attachments"], [str(img)])

            # Start background waiter before report_task_done
            result_holder: dict[str, object] = {}

            def _waiter():
                t0 = time.monotonic()
                result_holder["task"] = task_bus.wait_for_task(tid, timeout=5.0)
                result_holder["elapsed"] = time.monotonic() - t0

            th = threading.Thread(target=_waiter, daemon=True)
            th.start()
            time.sleep(0.08)

            claimed_text = server._get_pending_task_impl(task_id=tid)
            self.assertIn(tid, claimed_text)
            self.assertIn("pytest -q", claimed_text)
            self.assertIn("ui.png", claimed_text)
            self.assertEqual(task_bus.get_task(tid)["state"], "running")

            done_text = server._report_task_done_impl(
                task_id=tid,
                status="passed",
                summary="All 27 tests passed; 0 blockers, 0 mediums.",
                tests_passed=True,
                blockers=[],
                mediums=[],
                minors=["Consider trimming comment on line 12."],
                next_actions=[],
            )
            self.assertIn("已成功回传委派任务", done_text)

            th.join(timeout=2.0)
            self.assertFalse(th.is_alive())
            self.assertLess(float(result_holder["elapsed"]), 1.5)
            final = result_holder["task"]
            self.assertEqual(final["state"], "passed")
            self.assertTrue(final["is_terminal"])
            self.assertLessEqual(final["report_bytes"], task_bus.MAX_REPORT_BYTES)
            self.assertTrue(final["report"]["tests_passed"])

    def test_report_size_cap_and_secret_redaction(self) -> None:
        secret_tok = "v22_runtime_secret_token_never_leak_987654321"
        prev_secret = secrets_guard._RUNTIME_MCP_SECRET
        try:
            secrets_guard.register_runtime_mcp_secret(secret_tok)
            with tempfile.TemporaryDirectory() as tmpdir:
                created = task_bus.create_task(
                    mode="review",
                    prompt=f"Check token {secret_tok}",
                    cwd=tmpdir,
                )
                tid = created["task_id"]
                self.assertNotIn(secret_tok, created["prompt"])
                self.assertIn("[REDACTED", created["prompt"])

                # 4 KiB report (previously > 3072) now accepted cleanly under 8 KiB cap
                medium_tid = task_bus.create_task(
                    mode="review",
                    prompt="Verify 4 KiB payload",
                    cwd=tmpdir,
                )["task_id"]
                mid_msg = server._report_task_done_impl(
                    task_id=medium_tid,
                    status="passed",
                    summary="M" * 4000,
                )
                self.assertIn("已成功回传", mid_msg)

                # Oversized report (> 256 KiB local resource bound) is bounded as incomplete and cannot pass
                oversize_tid = task_bus.create_task(
                    mode="review",
                    prompt="Verify 256 KiB resource boundary",
                    cwd=tmpdir,
                )["task_id"]
                huge_summary = "A" * 270000
                over_msg = server._report_task_done_impl(
                    task_id=oversize_tid,
                    status="passed",
                    summary=huge_summary,
                )
                self.assertIn("报告不完整，不能放行", over_msg)
                over_task = task_bus.get_task(oversize_tid)
                self.assertEqual(over_task["state"], "failed")
                self.assertFalse(over_task["report"].get("report_complete", True))
                self.assertEqual(over_task["report"].get("report_limit_hit"), "size")

                # Normal report redacts secrets
                ok_msg = server._report_task_done_impl(
                    task_id=tid,
                    status="failed",
                    summary=f"Found leak {secret_tok}",
                    blockers=[f"Leak in config: {secret_tok}"],
                )
                self.assertIn("已成功回传", ok_msg)
                rep = task_bus.get_task(tid)["report"]
                self.assertNotIn(secret_tok, json.dumps(rep))
                self.assertIn("[REDACTED", rep["summary"])
        finally:
            secrets_guard.register_runtime_mcp_secret(prev_secret)

    def test_attachment_security_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir).resolve()
            env_file = repo / ".env"
            env_file.write_text("SECRET=1\n", encoding="utf-8")
            bad_ext = repo / "malware.exe"
            bad_ext.write_bytes(b"MZ")

            with self.assertRaises(ValueError):
                task_bus.create_task(mode="visual-acceptance", cwd=str(repo), attachments=[str(env_file)])
            with self.assertRaises(ValueError):
                task_bus.create_task(mode="visual-acceptance", cwd=str(repo), attachments=[str(bad_ext)])
            with self.assertRaises(ValueError):
                task_bus.create_task(mode="visual-acceptance", cwd=str(repo), attachments=[str(repo / "missing.png")])

            # Too many attachments (> 6)
            imgs = []
            for i in range(7):
                p = repo / f"shot_{i}.png"
                p.write_bytes(b"\x89PNG\r\n\x1a\n")
                imgs.append(str(p))
            with self.assertRaises(ValueError):
                task_bus.create_task(mode="visual-acceptance", cwd=str(repo), attachments=imgs)

    def test_cancel_and_needs_human_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            t1 = task_bus.create_task(mode="verify", prompt="check 1", cwd=tmpdir)
            cancelled = task_bus.cancel_task(t1["task_id"], reason="user aborted")
            self.assertEqual(cancelled["state"], "cancelled")
            # Late report on cancelled task is rejected
            err = server._report_task_done_impl(task_id=t1["task_id"], status="passed", summary="done")
            self.assertIn("已处于终态", err)

            # Sensitive filename & out-of-workspace rejection
            cred_file = Path(tmpdir).resolve() / "credentials.json"
            cred_file.write_text('{"k":"v"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                task_bus.create_task(mode="visual-acceptance", cwd=tmpdir, attachments=[str(cred_file)])

            # Double-claim and terminal overwrite rejected
            t_once = task_bus.create_task(mode="verify", prompt="once", cwd=tmpdir)
            claimed = task_bus.claim_pending_task(t_once["task_id"])
            self.assertEqual(claimed["state"], "running")
            with self.assertRaises(ValueError):
                task_bus.claim_pending_task(t_once["task_id"])
            task_bus.report_task_done(task_id=t_once["task_id"], status="passed", summary="ok")
            with self.assertRaises(ValueError):
                task_bus.report_task_done(task_id=t_once["task_id"], status="failed", summary="overwrite")

            t2 = task_bus.create_task(mode="verify", prompt="check 2", cwd=tmpdir)
            nh = task_bus.mark_task_needs_human(t2["task_id"], "Gemini login required")
            self.assertEqual(nh["state"], "needs_human")
            self.assertEqual(nh["report"]["status"], "needs_human")

    def test_http_control_plane_security_and_routes(self) -> None:
        # 1. Remote/Cloudflare request rejected (403)
        req_cf = _make_req(
            method="GET",
            path="/activity/delegate/tasks",
            headers={"host": "127.0.0.1:8765", "cf-connecting-ip": "1.2.3.4"},
        )
        self.assertEqual(asyncio.run(server.activity_delegate_list_tasks(req_cf)).status_code, 403)

        # 2. Cross-origin POST rejected (403)
        req_xo = _make_req(
            method="POST",
            path="/activity/delegate/tasks",
            headers={
                "host": "127.0.0.1:8765",
                "origin": "https://evil.example",
                "content-type": "application/json",
            },
            body=b'{"prompt":"hi"}',
        )
        self.assertEqual(asyncio.run(server.activity_delegate_create_task(req_xo)).status_code, 403)

        # 3. Missing X-MCP-Secret rejected (403)
        secret_tok = server.get_or_create_secret(rotate=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            no_secret_headers = {
                "host": "127.0.0.1:8765",
                "origin": "http://127.0.0.1:8765",
                "content-type": "application/json",
            }
            valid_headers = {
                **no_secret_headers,
                "x-mcp-secret": secret_tok,
            }
            body = json.dumps({"mode": "verify", "prompt": "run tests", "cwd": tmpdir}).encode("utf-8")
            with mock.patch.object(server, "ENABLE_DELEGATE", True):
                req_no_sec = _make_req(method="POST", headers=no_secret_headers, body=body)
                self.assertEqual(asyncio.run(server.activity_delegate_create_task(req_no_sec)).status_code, 403)

            # 4. Disabled delegate returns 503
            with mock.patch.object(server, "ENABLE_DELEGATE", False):
                req_dis = _make_req(method="POST", headers=valid_headers, body=body)
                self.assertEqual(asyncio.run(server.activity_delegate_create_task(req_dis)).status_code, 503)

            # 5. Enabled delegate: create -> get -> cancel
            with mock.patch.object(server, "ENABLE_DELEGATE", True):
                req_create = _make_req(method="POST", headers=valid_headers, body=body)
                resp_create = asyncio.run(server.activity_delegate_create_task(req_create))
                self.assertEqual(resp_create.status_code, 201)
                tid = json.loads(resp_create.body.decode("utf-8"))["task"]["task_id"]

                req_get = _make_req(
                    method="GET",
                    path=f"/activity/delegate/tasks/{tid}",
                    headers={"host": "127.0.0.1:8765", "x-mcp-secret": secret_tok},
                    path_params={"task_id": tid},
                )
                resp_get = asyncio.run(server.activity_delegate_get_task(req_get))
                self.assertEqual(resp_get.status_code, 200)
                self.assertEqual(json.loads(resp_get.body.decode("utf-8"))["task"]["task_id"], tid)

                req_cancel = _make_req(
                    method="POST",
                    path=f"/activity/delegate/tasks/{tid}/cancel",
                    headers=valid_headers,
                    body=b'{"reason":"stop"}',
                    path_params={"task_id": tid},
                )
                resp_cancel = asyncio.run(server.activity_delegate_cancel_task(req_cancel))
                self.assertEqual(resp_cancel.status_code, 200)
                self.assertEqual(json.loads(resp_cancel.body.decode("utf-8"))["task"]["state"], "cancelled")

    def test_delegate_ephemeral_watch_nudge_and_permission_approval(self) -> None:
        import headless_resume

        chat_url = "https://gemini.google.com/app/testdel999"
        orig_enabled = headless_resume._ENABLED
        orig_sessions = dict(headless_resume._WATCHED_SESSIONS)
        try:
            headless_resume._ENABLED = False
            headless_resume._WATCHED_SESSIONS.clear()
            with tempfile.TemporaryDirectory() as tmpdir:
                created = task_bus.create_task(mode="review", prompt="Verify fix", cwd=tmpdir)
                tid = created["task_id"]
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(
                        chat_url, task_id=tid, account_id="acct-1", lock_model="Pro"
                    )
                self.assertIn(chat_url, headless_resume._WATCHED_SESSIONS)
                sess = headless_resume._WATCHED_SESSIONS[chat_url]
                self.assertTrue(sess.get("ephemeral_delegate"))
                self.assertEqual(sess.get("delegate_task_id"), tid)

                # Simulate elapsed dispatch interval so nudge triggers; first return approved_permission
                sess["delegate_dispatched_at"] = time.time() - 60.0
                captured_payloads: list[dict] = []

                def fake_rpc(payload, timeout, proc=None, guard_account=None, **_extra):
                    captured_payloads.append(payload)
                    if len(captured_payloads) == 1:
                        return {"ok": True, "reason": "approved_permission", "label": "始终允许", "fingerprint": "f1"}
                    return {
                        "ok": True,
                        "reason": "delegate_nudged",
                        "fingerprint": "f2",
                        "resume_attempt": {
                            "id": payload["resume_attempt_id"],
                            "kind": "nudge",
                            "user_turns": 2,
                            "fingerprint_hash": "b" * 64,
                        },
                    }

                with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_rpc), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked"):
                    res1 = headless_resume.trigger_headless_resume(chat_url, source="poll")
                    self.assertTrue(res1["ok"])
                    self.assertEqual(res1["reason"], "approved_permission")
                    self.assertEqual(sess["delegate_nudge_count"], 0)
                    self.assertEqual(captured_payloads[0].get("delegate_task_id"), tid)

                    res2 = headless_resume.trigger_headless_resume(chat_url, source="poll")
                    self.assertTrue(res2["ok"])
                    self.assertEqual(res2["reason"], "delegate_nudged")
                    self.assertEqual(sess["delegate_nudge_count"], 1)

                # Once task finishes, session evicts cleanly
                task_bus.cancel_task(tid, "done")
                res3 = headless_resume.trigger_headless_resume(chat_url, source="poll")
                self.assertEqual(res3["reason"], "delegate_done")
                self.assertNotIn(chat_url, headless_resume._WATCHED_SESSIONS)
        finally:
            headless_resume._ENABLED = orig_enabled
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._WATCHED_SESSIONS.update(orig_sessions)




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
