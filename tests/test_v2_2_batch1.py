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

                # Early poll (<35s) still passes delegate_task_id for live-tab attach without delegate_prompt,
                # live_tab responses shorten next_poll_at, and retire_delegate_task triggers async tab close.
                created2 = task_bus.create_task(mode="review", prompt="Verify live tab", cwd=tmpdir)
                tid2 = created2["task_id"]
                chat_url2 = chat_url + "livetab"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(
                        chat_url2, task_id=tid2, account_id="acct-1", lock_model="Pro"
                    )
                sess2 = headless_resume._WATCHED_SESSIONS[chat_url2]
                early_payloads: list[dict] = []

                def fake_live_rpc(payload, timeout, proc=None, guard_account=None, **_extra):
                    early_payloads.append(payload)
                    return {"ok": True, "reason": "still_generating", "fingerprint": "f0", "live_tab": True}

                with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_live_rpc), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked"):
                    t_before = time.time()
                    res_live = headless_resume.trigger_headless_resume(chat_url2, source="poll")
                    self.assertTrue(res_live["ok"])
                    self.assertEqual(res_live["reason"], "still_generating")
                    self.assertEqual(early_payloads[0].get("delegate_task_id"), tid2)
                    self.assertNotIn("delegate_prompt", early_payloads[0])
                    self.assertLessEqual(sess2["next_poll_at"] - t_before, 8.0)

                close_calls: list[dict] = []
                with mock.patch.object(
                    headless_resume,
                    "_schedule_close_delegate_tab_async",
                    side_effect=lambda **kw: close_calls.append(kw),
                ), mock.patch.object(headless_resume, "_save_watcher_config_locked"):
                    # AI Studio idle ordering & reservation avoid accounts currently holding an active delegate watch
                    self.assertEqual(
                        headless_resume._order_by_idle(["acct-1", "acct-2", "acct-3"]),
                        ["acct-2", "acct-3", "acct-1"],
                    )
                    picked_acct = headless_resume._reserve_next_account(["acct-1", "acct-2", "acct-3"])
                    self.assertEqual(picked_acct, "acct-2")
                    with headless_resume._LOCK:
                        headless_resume._AISTUDIO_BUSY.pop(picked_acct, None)
                    # fail_fast_if_busy rotation also prefers non-delegate-busy account first
                    fast_seen: list[str] = []

                    def fake_single(**kw):
                        fast_seen.append(kw["acct"])
                        return {"ok": True, "reply": "ok", "account_id": kw["acct"]}

                    with mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2"]), \
                         mock.patch.object(headless_resume, "_run_aistudio_web_single", side_effect=fake_single), \
                         mock.patch.object(headless_resume, "_aistudio_account_quota_hold", return_value=None):
                        ff_res = headless_resume._run_aistudio_web_rotation(
                            prompt_text="ping",
                            attachments=[],
                            model="Pro",
                            thinking="high",
                            timeout_seconds=30.0,
                            keep_session=False,
                            fail_fast_if_busy=True,
                        )
                    self.assertTrue(ff_res["ok"])
                    self.assertEqual(fast_seen, ["acct-2"])
                    self.assertTrue(headless_resume.retire_delegate_task(tid2))
                self.assertNotIn(chat_url2, headless_resume._WATCHED_SESSIONS)
                self.assertEqual(len(close_calls), 1)
                self.assertEqual(close_calls[0]["task_id"], tid2)

                # MCP_GEMINI_WEB_ACCOUNTS sets unnamed dispatch priority (acct-2 -> acct-1) while respecting exclusions
                import os
                tried_accounts: list[str] = []

                def fake_dispatch_rpc(payload, timeout, proc=None, guard_account=None, **_extra):
                    tried_accounts.append(payload["account_id"])
                    if payload["account_id"] == "acct-2":
                        return {"ok": False, "reason": "account_busy", "error": "busy"}
                    return {"ok": True, "reason": "dispatched", "chatUrl": chat_url + "acct1fb"}

                with mock.patch.dict(
                    os.environ,
                    {"MCP_GEMINI_WEB_ACCOUNTS": "acct-3, acct-2, acct-1", "MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-3"},
                    clear=False,
                ), mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2", "acct-3"]), \
                     mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_dispatch_rpc), \
                     mock.patch.object(headless_resume, "_register_delegate_watch"), \
                     mock.patch.object(headless_resume, "_record_event"), \
                     mock.patch.object(headless_resume, "_emit_activity"):
                    disp = headless_resume.dispatch_delegate_task(
                        task_id="dt-pref1", prompt_text="hello", account_id=""
                    )
                self.assertTrue(disp["ok"])
                self.assertEqual(tried_accounts, ["acct-2", "acct-1"])
                self.assertEqual(disp["account_id"], "acct-1")
        finally:
            headless_resume._ENABLED = orig_enabled
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._WATCHED_SESSIONS.update(orig_sessions)

    def test_delegate_auto_delete_chat_policy_safety_and_hooks(self) -> None:
        import os
        import threading
        import time
        import headless_resume

        gem_base = "https://" + "gemini.google.com"
        other_base = "https://" + "other.invalid"
        orig_sessions = dict(headless_resume._WATCHED_SESSIONS)
        orig_by_task = dict(headless_resume._DELEGATE_CHAT_BY_TASK)
        orig_retired = dict(headless_resume._RETIRED_DELEGATE_DIGESTS)
        orig_events = list(headless_resume._RECENT_EVENTS)
        orig_busy = dict(headless_resume._AISTUDIO_BUSY)
        orig_stop = headless_resume._POLLER_STOP.is_set()
        orig_thread_cls = headless_resume.threading.Thread
        try:
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._DELEGATE_CHAT_BY_TASK.clear()
            headless_resume._RECENT_EVENTS.clear()
            headless_resume._AISTUDIO_BUSY.clear()
            headless_resume._POLLER_STOP.clear()

            # 1. Policy parsing
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MCP_DELEGATE_AUTO_DELETE_CHAT", None)
                self.assertEqual(headless_resume._delegate_auto_delete_mode(), "")
            with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "0"}):
                self.assertEqual(headless_resume._delegate_auto_delete_mode(), "")
            with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1"}):
                self.assertEqual(headless_resume._delegate_auto_delete_mode(), "all")
            with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "passed"}):
                self.assertEqual(headless_resume._delegate_auto_delete_mode(), "passed")

            # 2. delete_delegate_chat rejects non-concrete/invalid URLs/accounts, AI Studio busy, and shutdown
            with mock.patch.object(headless_resume, "_ensure_worker_locked") as m_worker, \
                 mock.patch.object(headless_resume, "_worker_rpc") as m_rpc:
                bad1 = headless_resume.delete_delegate_chat(f"{gem_base}/app", account_id="acct-1")
                bad2 = headless_resume.delete_delegate_chat(f"{gem_base}/app/abc", account_id="acct-1")
                bad3 = headless_resume.delete_delegate_chat(f"{other_base}/app/abcdef12", account_id="acct-1")
                bad4 = headless_resume.delete_delegate_chat(f"{gem_base}/app/abcdef12", account_id="bad/acct")
                self.assertFalse(bad1["ok"])
                self.assertFalse(bad2["ok"])
                self.assertFalse(bad3["ok"])
                self.assertFalse(bad4["ok"])
                self.assertEqual(bad1["reason"], "invalid_url")
                self.assertEqual(bad2["reason"], "invalid_url")
                self.assertEqual(bad3["reason"], "invalid_url")
                self.assertEqual(bad4["reason"], "invalid_account")

                headless_resume._AISTUDIO_BUSY["acct-1"] = 1
                busy_res = headless_resume.delete_delegate_chat(f"{gem_base}/app/abcdef12", account_id="acct-1")
                headless_resume._AISTUDIO_BUSY.clear()
                self.assertFalse(busy_res["ok"])
                self.assertEqual(busy_res["reason"], "account_busy")

                # Active AI Studio session stays busy; stale session is expired before checking _AISTUDIO_BUSY
                orig_ai_sessions = dict(headless_resume._AISTUDIO_SESSIONS)
                try:
                    headless_resume._AISTUDIO_SESSIONS["fresh-sid"] = {
                        "account_id": "acct-1",
                        "proc": None,
                        "last_used": time.monotonic(),
                    }
                    headless_resume._AISTUDIO_BUSY["acct-1"] = 1
                    still_busy = headless_resume.delete_delegate_chat(f"{gem_base}/app/abcdef12", account_id="acct-1")
                    self.assertFalse(still_busy["ok"])
                    self.assertEqual(still_busy["reason"], "account_busy")
                    self.assertIn("fresh-sid", headless_resume._AISTUDIO_SESSIONS)
                    m_worker.assert_not_called()
                    m_rpc.assert_not_called()

                    headless_resume._AISTUDIO_SESSIONS.clear()
                    headless_resume._AISTUDIO_SESSIONS["stale-sid"] = {
                        "account_id": "acct-1",
                        "proc": None,
                        "last_used": time.monotonic() - headless_resume._AISTUDIO_SESSION_IDLE_SECONDS - 10.0,
                    }
                    headless_resume._AISTUDIO_BUSY["acct-1"] = 1
                    m_worker.return_value = object()
                    m_rpc.return_value = {"ok": True, "deleted": True, "reason": "deleted"}
                    unblocked_res = headless_resume.delete_delegate_chat(f"{gem_base}/app/abcdef12", account_id="acct-1")
                    self.assertTrue(unblocked_res["ok"])
                    self.assertTrue(unblocked_res["deleted"])
                    self.assertNotIn("stale-sid", headless_resume._AISTUDIO_SESSIONS)
                    m_worker.reset_mock()
                    m_rpc.reset_mock()
                finally:
                    headless_resume._AISTUDIO_SESSIONS.clear()
                    headless_resume._AISTUDIO_SESSIONS.update(orig_ai_sessions)
                    headless_resume._AISTUDIO_BUSY.clear()

                headless_resume._POLLER_STOP.set()
                stop_res = headless_resume.delete_delegate_chat(f"{gem_base}/app/abcdef12", account_id="acct-1")
                headless_resume._POLLER_STOP.clear()
                self.assertFalse(stop_res["ok"])
                self.assertEqual(stop_res["reason"], "shutting_down")

                m_worker.assert_not_called()
                m_rpc.assert_not_called()

            # 3. Normal user sessions registered via register_watched_session are NEVER targeted
            user_url = f"{gem_base}/app/userchat9999"
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                headless_resume.register_watched_session(user_url, title="My normal chat", account_id="acct-1")
            with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1"}):
                self.assertFalse(
                    headless_resume.schedule_delegate_chat_cleanup(task_id="dt-nonexist", task_state="passed", delay_seconds=0.0)
                )
            self.assertIn(user_url, headless_resume._WATCHED_SESSIONS)

            def _track_threads(bucket: list[threading.Thread]):
                def _factory(*a, **kw):
                    t = orig_thread_cls(*a, **kw)
                    bucket.append(t)
                    return t
                return _factory

            # 4. End-to-end report_task_done -> schedule_delegate_chat_cleanup (busy retry, idempotency, activity logging)
            with tempfile.TemporaryDirectory() as tmpdir:
                created = task_bus.create_task(mode="review", prompt="Review clean", cwd=tmpdir)
                tid = created["task_id"]
                del_url = f"{gem_base}/app/delchat12345"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(
                        del_url, task_id=tid, account_id="acct-2", lock_model="Pro 高"
                    )

                # Under policy='passed', failed state must NOT schedule cleanup
                with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "passed"}):
                    self.assertFalse(
                        headless_resume.schedule_delegate_chat_cleanup(task_id=tid, task_state="failed", delay_seconds=0.0)
                    )
                # Under policy='1', cancelled / needs_human must NOT schedule cleanup
                with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1"}):
                    self.assertFalse(
                        headless_resume.schedule_delegate_chat_cleanup(task_id=tid, task_state="cancelled", delay_seconds=0.0)
                    )
                    self.assertFalse(
                        headless_resume.schedule_delegate_chat_cleanup(task_id=tid, task_state="needs_human", delay_seconds=0.0)
                    )

                rpc_calls: list[dict] = []
                emitted: list[tuple] = []
                threads: list[threading.Thread] = []

                def fake_delete_rpc(payload, timeout_s, proc=None, guard_account=""):
                    rpc_calls.append(payload)
                    if len(rpc_calls) == 1:
                        return {"ok": False, "deleted": False, "reason": "account_busy"}
                    return {"ok": True, "deleted": True, "reason": "deleted", "chatId": "delchat12345"}

                with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "passed"}), \
                     mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_delete_rpc), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True), \
                     mock.patch.object(headless_resume, "_emit_activity", side_effect=lambda *a, **k: emitted.append((a, k))), \
                     mock.patch.object(headless_resume._POLLER_STOP, "wait", return_value=False), \
                     mock.patch.object(headless_resume.threading, "Thread", side_effect=_track_threads(threads)):
                    # policy='passed' + status='passed' MUST trigger cleanup
                    msg = server._report_task_done_impl(task_id=tid, status="passed", summary="All clean")
                    self.assertIn("已成功回传", msg)
                    self.assertEqual(len(threads), 1)
                    for t in threads:
                        t.join(timeout=3.0)
                        self.assertFalse(t.is_alive(), "cleanup thread did not finish")
                    # Idempotent: calling again must not schedule a second deletion
                    self.assertFalse(
                        headless_resume.schedule_delegate_chat_cleanup(task_id=tid, task_state="passed", delay_seconds=0.0)
                    )

                self.assertEqual(len(rpc_calls), 2)
                self.assertEqual(rpc_calls[0]["cmd"], "delete_chat")
                self.assertEqual(rpc_calls[0]["url"], del_url)
                self.assertEqual(rpc_calls[0]["account_id"], "acct-2")
                self.assertNotIn(del_url, headless_resume._WATCHED_SESSIONS)
                self.assertTrue(any("已自动删除已完成委派会话" in ev.get("message", "") for ev in headless_resume._RECENT_EVENTS))
                self.assertTrue(any("已自动删除已完成委派会话" in a[2] for a, _k in emitted))

                # 4b. Secret redaction + length bounding in skip reason & shutdown abort via _POLLER_STOP.wait
                sec_task = task_bus.create_task(mode="review", prompt="Secret reason test", cwd=tmpdir)
                sec_tid = sec_task["task_id"]
                sec_url = f"{gem_base}/app/secchat55555"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(sec_url, task_id=sec_tid, account_id="acct-1", lock_model="Pro 高")
                sec_file = Path(tmpdir) / "test.secrets"
                sec_file.write_text("MY_TEST_SECRET=SuperSecretVal99887766\n", encoding="utf-8")
                sec_emitted: list[tuple] = []
                sec_threads: list[threading.Thread] = []
                long_raw_reason = "err_SuperSecretVal99887766_" + ("x" * 90)
                with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1", "LOCAL_MCP_SECRETS_FILE": str(sec_file)}), \
                     mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(headless_resume, "_worker_rpc", return_value={"ok": False, "deleted": False, "reason": long_raw_reason}), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True), \
                     mock.patch.object(headless_resume, "_emit_activity", side_effect=lambda *a, **k: sec_emitted.append((a, k))), \
                     mock.patch.object(headless_resume._POLLER_STOP, "wait", return_value=False), \
                     mock.patch.object(headless_resume.threading, "Thread", side_effect=_track_threads(sec_threads)):
                    self.assertTrue(headless_resume.schedule_delegate_chat_cleanup(task_id=sec_tid, task_state="failed", delay_seconds=1.0))
                    for t in sec_threads:
                        t.join(timeout=3.0)
                        self.assertFalse(t.is_alive())
                self.assertEqual(len(sec_emitted), 1)
                sec_msg = sec_emitted[0][0][2]
                self.assertNotIn("SuperSecretVal99887766", sec_msg)
                self.assertIn("[" + "REDACTED:MY_TEST_SECRET]", sec_msg)
                self.assertLessEqual(len(sec_msg.split("原因=", 1)[1].rstrip("）")), 64)

                stop_task = task_bus.create_task(mode="review", prompt="Stop wait test", cwd=tmpdir)
                stop_tid = stop_task["task_id"]
                stop_url = f"{gem_base}/app/stopchat6666"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(stop_url, task_id=stop_tid, account_id="acct-1", lock_model="Pro 高")
                stop_threads: list[threading.Thread] = []
                with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1"}), \
                     mock.patch.object(headless_resume, "delete_delegate_chat") as m_del, \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True), \
                     mock.patch.object(headless_resume._POLLER_STOP, "wait", return_value=True), \
                     mock.patch.object(headless_resume.threading, "Thread", side_effect=_track_threads(stop_threads)):
                    self.assertTrue(headless_resume.schedule_delegate_chat_cleanup(task_id=stop_tid, task_state="passed", delay_seconds=6.0))
                    for t in stop_threads:
                        t.join(timeout=3.0)
                        self.assertFalse(t.is_alive())
                    m_del.assert_not_called()

                # 5. Fast-finish race: report_task_done completes BEFORE dispatch_delegate_task finishes settling
                fast_task = task_bus.create_task(mode="review", prompt="Fast review", cwd=tmpdir)
                fast_tid = fast_task["task_id"]
                fast_url = f"{gem_base}/app/fastchat9876"
                fast_deleted: list[tuple[str, str]] = []
                fast_threads: list[threading.Thread] = []

                def fake_dispatch_rpc(payload, timeout_s, proc=None, guard_account=""):
                    if payload.get("cmd") == "dispatch":
                        task_bus.report_task_done(task_id=fast_tid, status="passed", summary="Fast pass")
                        return {"ok": True, "chatUrl": fast_url, "attachedCount": 0}
                    if payload.get("cmd") == "delete_chat":
                        fast_deleted.append((payload["url"], payload["account_id"]))
                        return {"ok": True, "deleted": True, "reason": "deleted"}
                    return {"ok": True}

                with mock.patch.dict(
                         os.environ,
                         {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1", "MCP_GEMINI_WEB_ACCOUNTS": ""},
                     ), \
                     mock.patch.object(headless_resume, "_DEFAULT_ACCOUNT_ID", "acct-1"), \
                     mock.patch.object(headless_resume, "_gemini_web_excluded_accounts", return_value=set()), \
                     mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_dispatch_rpc), \
                     mock.patch.object(headless_resume, "_ensure_poller_thread_locked"), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True), \
                     mock.patch.object(headless_resume, "_emit_activity"), \
                     mock.patch.object(headless_resume._POLLER_STOP, "wait", return_value=False), \
                     mock.patch.object(headless_resume.threading, "Thread", side_effect=_track_threads(fast_threads)):
                    res_fast = headless_resume.dispatch_delegate_task(task_id=fast_tid, prompt_text="Fast review")
                    self.assertTrue(res_fast["ok"])
                    self.assertEqual(len(fast_threads), 1)
                    for t in fast_threads:
                        t.join(timeout=3.0)
                        self.assertFalse(t.is_alive())
                self.assertEqual(fast_deleted, [(fast_url, "acct-1")])
        finally:
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._WATCHED_SESSIONS.update(orig_sessions)
            headless_resume._DELEGATE_CHAT_BY_TASK.clear()
            headless_resume._DELEGATE_CHAT_BY_TASK.update(orig_by_task)
            headless_resume._RETIRED_DELEGATE_DIGESTS.clear()
            headless_resume._RETIRED_DELEGATE_DIGESTS.update(orig_retired)
            headless_resume._RECENT_EVENTS.clear()
            headless_resume._RECENT_EVENTS.extend(orig_events)
            headless_resume._AISTUDIO_BUSY.clear()
            headless_resume._AISTUDIO_BUSY.update(orig_busy)
            if orig_stop:
                headless_resume._POLLER_STOP.set()
            else:
                headless_resume._POLLER_STOP.clear()

    def test_worker_delete_chat_dom_guards_executable(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available in PATH")

        worker_path = Path(__file__).resolve().parent.parent / "scripts" / "headless-resume-worker.mjs"
        js_harness = r"""
const fs = require('node:fs');
const assert = require('node:assert/strict');
const src = fs.readFileSync(process.argv[1], 'utf8');

function extractFn(source, header) {
  const start = source.indexOf(header);
  assert.ok(start >= 0, 'Missing function: ' + header);
  const braceStart = source.indexOf('{', start);
  let depth = 0, inStr = '', esc = false;
  for (let i = braceStart; i < source.length; i++) {
    const ch = source[i];
    if (inStr) {
      if (esc) { esc = false; continue; }
      if (ch === '\\') { esc = true; continue; }
      if (ch === inStr) inStr = '';
      continue;
    }
    if (ch === "'" || ch === '"' || ch === '`') { inStr = ch; continue; }
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error('Unclosed function: ' + header);
}

const fnCode = [
  extractFn(src, 'function inspectGeminiSidebarStateInPage('),
  extractFn(src, 'async function runDeleteGeminiChatInPage('),
  'return { inspectGeminiSidebarStateInPage, runDeleteGeminiChatInPage };',
].join('\n\n');
const { inspectGeminiSidebarStateInPage, runDeleteGeminiChatInPage } = new Function(fnCode)();

// Minimal realistic DOM engine with shadowRoot, cloneNode, remove, closest, CSS selector matching
function matchSimple(el, part) {
  const s = part.trim();
  if (!s || s === '*') return true;
  if (s.includes(' ')) {
    const tokens = s.split(/\s+/);
    if (!matchSimple(el, tokens[tokens.length - 1])) return false;
    let cur = el.parentElement;
    for (let ti = tokens.length - 2; ti >= 0; ti--) {
      let found = false;
      while (cur) {
        if (matchSimple(cur, tokens[ti])) { found = true; cur = cur.parentElement; break; }
        cur = cur.parentElement;
      }
      if (!found) return false;
    }
    return true;
  }
  let rest = s;
  const tagM = rest.match(/^([A-Za-z0-9_-]+)/);
  if (tagM) {
    if (el.tagName.toUpperCase() !== tagM[1].toUpperCase()) return false;
    rest = rest.slice(tagM[0].length);
  }
  while (rest) {
    if (rest.startsWith('.')) {
      const m = rest.match(/^\.([A-Za-z0-9_-]+)/);
      if (!m) return false;
      const cls = String(el.className || '').split(/\s+/);
      if (!cls.includes(m[1])) return false;
      rest = rest.slice(m[0].length);
    } else if (rest.startsWith('[')) {
      const m = rest.match(/^\[([A-Za-z0-9_-]+)(?:(\*?=)"([^"]*)"(\s+i)?)?\]/);
      if (!m) return false;
      const [, attr, op, val, ci] = m;
      const actual = el.getAttribute(attr);
      if (actual === null) return false;
      if (op === '=') {
        if (ci ? actual.toLowerCase() !== val.toLowerCase() : actual !== val) return false;
      } else if (op === '*=') {
        if (ci ? !actual.toLowerCase().includes(val.toLowerCase()) : !actual.includes(val)) return false;
      }
      rest = rest.slice(m[0].length);
    } else {
      return false;
    }
  }
  return true;
}

function matchesSelector(el, sel) {
  return sel.split(',').some((part) => matchSimple(el, part));
}

class El {
  constructor(tag, opts = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...(opts.attrs || {}) };
    this.className = opts.className || '';
    this._text = opts.text || '';
    this.rect = opts.rect || { left: 10, top: 10, width: 100, height: 30 };
    this.disabled = Boolean(opts.disabled);
    this.style = opts.style || {};
    this.children = [];
    this.parentElement = null;
    this.shadowRoot = null;
    this.onclick = opts.onclick || null;
    this.clicked = 0;
    for (const c of (opts.children || [])) this.append(c);
  }
  append(c) { c.parentElement = this; this.children.push(c); return c; }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter((x) => x !== this);
    this.parentElement = null;
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? String(this.attrs[k]) : null; }
  getBoundingClientRect() { return this.rect; }
  click() { this.clicked++; if (this.onclick) this.onclick(this); }
  scrollIntoView() {}
  dispatchEvent() {}
  getRootNode() {
    let cur = this;
    while (cur.parentElement) cur = cur.parentElement;
    return cur._root || cur;
  }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join('\n'); }
  get innerText() { return this.textContent; }
  cloneNode(deep = false) {
    const c = new El(this.tagName, { attrs: this.attrs, className: this.className, text: this._text, rect: this.rect, disabled: this.disabled, style: this.style });
    if (deep) for (const ch of this.children) c.append(ch.cloneNode(true));
    return c;
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (matchesSelector(cur, sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      for (const ch of n.children) {
        if (matchesSelector(ch, sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function attachShadow(host, children) {
  const sr = new El('SHADOW-ROOT', { children });
  sr.host = host;
  sr._root = sr;
  for (const c of children) c._root = sr;
  host.shadowRoot = sr;
  return sr;
}

const origin = 'https://' + 'gemini.google.com';
const makeWin = () => ({
  location: { origin },
  getComputedStyle: (el) => el.style || {},
  MouseEvent: function MouseEvent(t) { this.type = t; },
});

(async () => {
  // Case 1: Already-expanded sidebar (width=280, linkCount=0) MUST NOT be clicked/collapsed
  {
    const doc = new El('DOCUMENT');
    const toggle = new El('BUTTON', { attrs: { 'data-test-id': 'side-nav-menu-button', 'aria-expanded': 'true' } });
    const nav = new El('BARD-SIDENAV', { rect: { left: 0, top: 0, width: 280, height: 900 }, children: [toggle] });
    doc.append(nav);
    const st = inspectGeminiSidebarStateInPage(doc, makeWin(), true);
    assert.equal(st.expanded, true);
    assert.equal(st.clicked, false);
    assert.equal(toggle.clicked, 0);
  }

  // Case 1b: Expanded SIDE-NAVIGATION-V2 (width=288, no aria-expanded, linkCount=0) MUST NOT be collapsed
  {
    const doc = new El('DOCUMENT');
    const toggle = new El('BUTTON', { attrs: { 'data-test-id': 'side-nav-menu-button' } });
    const nav = new El('SIDE-NAVIGATION-V2', { rect: { left: 0, top: 0, width: 288, height: 900 }, children: [toggle] });
    doc.append(nav);
    const st = inspectGeminiSidebarStateInPage(doc, makeWin(), true);
    assert.equal(st.expanded, true);
    assert.equal(st.navWidth, 288);
    assert.equal(st.clicked, false);
    assert.equal(toggle.clicked, 0);
  }

  // Case 1c: runDeleteGeminiChatInPage scrolls SIDE-NAVIGATION-V2 infinite-scroller when searching for target link
  {
    const doc = new El('DOCUMENT');
    const scroller = new El('INFINITE-SCROLLER', { rect: { left: 0, top: 60, width: 280, height: 700 } });
    scroller.scrollTop = 0;
    const nav = new El('SIDE-NAVIGATION-V2', { rect: { left: 0, top: 0, width: 288, height: 900 }, children: [scroller] });
    doc.append(nav);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'scrollmiss12', 2600, 1);
    assert.equal(res.reason, 'not_found');
    assert.ok(scroller.scrollTop > 0, 'expected side-navigation-v2 infinite-scroller to be scrolled');
  }

  // Case 2: Collapsed sidebar (width=52, linkCount=0) MUST click toggle once
  {
    const doc = new El('DOCUMENT');
    const toggle = new El('BUTTON', { attrs: { 'data-test-id': 'side-nav-sparkle-button', 'aria-label': '打开边栏' } });
    const nav = new El('BARD-SIDENAV', { rect: { left: 0, top: 0, width: 52, height: 900 }, children: [toggle] });
    doc.append(nav);
    const st = inspectGeminiSidebarStateInPage(doc, makeWin(), true);
    assert.equal(st.expanded, false);
    assert.equal(st.clicked, true);
    assert.equal(toggle.clicked, 1);
    assert.ok(st.toggleRect && Number.isFinite(st.toggleRect.x) && Number.isFinite(st.toggleRect.y));
    assert.equal(st.navTag, 'bard-sidenav');
  }

  // Case 2b: side-nav-menu-button MUST take priority over earlier side-nav-sparkle-button in DOM order
  {
    const doc = new El('DOCUMENT');
    const sparkle = new El('BUTTON', {
      attrs: { 'data-test-id': 'side-nav-sparkle-button', 'aria-label': 'Gemini' },
      rect: { left: 8, top: 8, width: 32, height: 32 },
    });
    const menu = new El('BUTTON', {
      attrs: { 'data-test-id': 'side-nav-menu-button', 'aria-label': 'Main menu' },
      rect: { left: 8, top: 56, width: 32, height: 32 },
    });
    const nav = new El('SIDE-NAVIGATION-V2', { rect: { left: 0, top: 0, width: 52, height: 900 }, children: [sparkle, menu] });
    doc.append(nav);
    const st = inspectGeminiSidebarStateInPage(doc, makeWin(), true);
    assert.equal(st.expanded, false);
    assert.equal(st.clicked, true);
    assert.equal(menu.clicked, 1, 'must click side-nav-menu-button first');
    assert.equal(sparkle.clicked, 0, 'must not click side-nav-sparkle-button when menu button exists');
    assert.deepEqual(st.toggleRect, { x: 24, y: 72 });
    assert.equal(st.navTag, 'side-navigation-v2');
    assert.ok(Array.isArray(st.sampleTestIds) && st.sampleTestIds.includes('side-nav-menu-button'));
  }

  // Case 3: Pinned chat with Angular Material <mat-icon>keep_off</mat-icon><span>取消固定</span> and NO unpin-button test-id
  for (const pinLabel of ['取消固定', '取消置顶', '取消釘選', 'Unpin']) {
    const doc = new El('DOCUMENT');
    const overlay = new El('DIV', { className: 'cdk-overlay-container' });
    const backdrop = new El('DIV', { className: 'cdk-overlay-backdrop' });
    overlay.append(backdrop);
    doc.append(overlay);
    let delClicked = 0;
    const moreBtn = new El('BUTTON', {
      attrs: { 'aria-label': '更多选项' },
      onclick: () => {
        const pane = new El('DIV', { className: 'cdk-overlay-pane', attrs: { role: 'menu' } });
        const unpinBtn = new El('BUTTON', {
          attrs: { role: 'menuitem', 'data-test-id': 'pin-button' },
          children: [new El('MAT-ICON', { text: 'keep_off' }), new El('SPAN', { text: pinLabel })],
        });
        const delBtn = new El('BUTTON', {
          attrs: { role: 'menuitem', 'data-test-id': 'delete-button' },
          children: [new El('MAT-ICON', { text: 'delete' }), new El('SPAN', { text: '删除' })],
          onclick: () => { delClicked++; },
        });
        pane.append(unpinBtn);
        pane.append(delBtn);
        overlay.append(pane);
      },
    });
    const row = new El('GEM-NAV-LIST-ITEM', {
      attrs: { 'data-test-id': 'conversation' },
      children: [new El('A', { attrs: { href: '/app/pinned123456' }, text: 'Pinned chat' }), moreBtn],
    });
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'pinned123456', 3000, 1);
    assert.equal(res.ok, false, 'Expected blocked for ' + pinLabel);
    assert.equal(res.deleted, false);
    assert.equal(res.reason, 'chat_pinned', 'Must detect chat_pinned for ' + pinLabel);
    assert.equal(delClicked, 0, 'Must NEVER click delete on pinned chat ' + pinLabel);
    assert.ok(backdrop.clicked >= 1, 'Must dismiss overlay');
  }

  // Case 4: Row-level visible pin icon (<mat-icon>push_pin</mat-icon>) blocks BEFORE opening menu
  {
    const doc = new El('DOCUMENT');
    const moreBtn = new El('BUTTON', { attrs: { 'data-test-id': 'actions-menu-button' } });
    const row = new El('GEM-NAV-LIST-ITEM', {
      attrs: { 'data-test-id': 'conversation' },
      children: [
        new El('A', { attrs: { href: '/app/rowpin123456' }, text: 'Row pinned' }),
        new El('MAT-ICON', { text: 'push_pin' }),
        moreBtn,
      ],
    });
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'rowpin123456', 3000, 1);
    assert.equal(res.reason, 'chat_pinned');
    assert.equal(moreBtn.clicked, 0);
  }

  // Case 5: Shadow DOM ambiguous_row (second link hidden inside shadowRoot) MUST block
  {
    const doc = new El('DOCUMENT');
    const shadowHost = new El('DIV');
    attachShadow(shadowHost, [new El('A', { attrs: { href: '/app/otherchat999' }, text: 'Other' })]);
    const moreBtn = new El('BUTTON', { attrs: { 'data-test-id': 'actions-menu-button' } });
    const row = new El('GEM-NAV-LIST-ITEM', {
      attrs: { 'data-test-id': 'conversation' },
      children: [new El('A', { attrs: { href: '/app/target123456' }, text: 'Target' }), shadowHost, moreBtn],
    });
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'target123456', 3000, 1);
    assert.equal(res.ok, false);
    assert.equal(res.reason, 'ambiguous_row');
    assert.equal(moreBtn.clicked, 0);
  }

  // Case 6: Link inside <main> or cross-origin MUST be ignored (not_found)
  {
    const doc = new El('DOCUMENT');
    const mainEl = new El('MAIN', { children: [new El('A', { attrs: { href: '/app/mainlink1234' }, text: 'In main' })] });
    const evilLink = new El('A', { attrs: { href: 'https://' + 'evil.invalid/app/mainlink1234' }, text: 'Evil' });
    doc.append(mainEl);
    doc.append(evilLink);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'mainlink1234', 3000, 1);
    assert.equal(res.reason, 'not_found');
  }

  // Case 7: Normal exact-match deletion succeeds & confirms link disappeared
  {
    const doc = new El('DOCUMENT');
    const overlay = new El('DIV', { className: 'cdk-overlay-container' });
    doc.append(overlay);
    const row = new El('GEM-NAV-LIST-ITEM', { attrs: { 'data-test-id': 'conversation' } });
    const link = new El('A', { attrs: { href: '/app/cleanme12345' }, text: 'Delegate review' });
    const moreBtn = new El('BUTTON', {
      attrs: { 'aria-label': '更多选项' },
      onclick: () => {
        const pane = new El('DIV', { className: 'cdk-overlay-pane', attrs: { role: 'menu' } });
        const pinBtn = new El('BUTTON', {
          attrs: { role: 'menuitem', 'data-test-id': 'pin-button' },
          children: [new El('MAT-ICON', { text: 'keep' }), new El('SPAN', { text: '固定' })],
        });
        const delBtn = new El('BUTTON', {
          attrs: { role: 'menuitem', 'data-test-id': 'delete-button' },
          children: [new El('MAT-ICON', { text: 'delete' }), new El('SPAN', { text: '删除' })],
          onclick: () => {
            const dlg = new El('MAT-DIALOG-CONTAINER', {
              text: '要删除对话吗？ 此操作将从 Gemini 历史记录中删除提示词',
              children: [
                new El('BUTTON', { text: '取消' }),
                new El('BUTTON', { text: '删除', onclick: () => { row.remove(); } }),
              ],
            });
            overlay.append(dlg);
          },
        });
        pane.append(pinBtn);
        pane.append(delBtn);
        overlay.append(pane);
      },
    });
    row.append(link);
    row.append(moreBtn);
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'cleanme12345', 3000, 1);
    assert.equal(res.ok, true);
    assert.equal(res.deleted, true);
    assert.equal(res.reason, 'deleted');
  }

  // Case 8: If link remains after clicking confirm, returns ok=false & reason='delete_unconfirmed'
  {
    const doc = new El('DOCUMENT');
    const overlay = new El('DIV', { className: 'cdk-overlay-container' });
    doc.append(overlay);
    const row = new El('GEM-NAV-LIST-ITEM', { attrs: { 'data-test-id': 'conversation' } });
    const link = new El('A', { attrs: { href: '/app/sticky123456' }, text: 'Stuck row' });
    const moreBtn = new El('BUTTON', {
      attrs: { 'aria-label': '更多选项' },
      onclick: () => {
        const pane = new El('DIV', { className: 'cdk-overlay-pane', attrs: { role: 'menu' } });
        const delBtn = new El('BUTTON', {
          attrs: { role: 'menuitem', 'data-test-id': 'delete-button' },
          text: 'Delete',
          onclick: () => {
            const dlg = new El('MAT-DIALOG-CONTAINER', {
              text: 'Delete chat?',
              children: [new El('BUTTON', { text: 'Delete' })],
            });
            overlay.append(dlg);
          },
        });
        pane.append(delBtn);
        overlay.append(pane);
      },
    });
    row.append(link);
    row.append(moreBtn);
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'sticky123456', 3000, 1);
    assert.equal(res.ok, false);
    assert.equal(res.deleted, false);
    assert.equal(res.reason, 'delete_unconfirmed');
  }

  // Case 9: <a data-test-id="conversation"> inside .conversation-items-container (link itself has data-test-id)
  {
    const doc = new El('DOCUMENT');
    const overlay = new El('DIV', { className: 'cdk-overlay-container' });
    doc.append(overlay);
    const row = new El('DIV', { className: 'conversation-items-container' });
    const link = new El('A', { attrs: { 'data-test-id': 'conversation', href: '/app/convlink1234' }, text: 'Delegate item' });
    const actionsBox = new El('DIV', { className: 'conversation-actions-container' });
    const moreBtn = new El('BUTTON', {
      attrs: { 'data-test-id': 'actions-menu-button', 'aria-label': 'More options' },
      onclick: () => {
        const pane = new El('DIV', { className: 'cdk-overlay-pane', attrs: { role: 'menu' } });
        const delBtn = new El('BUTTON', {
          attrs: { role: 'menuitem', 'data-test-id': 'delete-button' },
          children: [new El('MAT-ICON', { text: 'delete' }), new El('SPAN', { text: 'Delete' })],
          onclick: () => {
            const dlg = new El('MAT-DIALOG-CONTAINER', {
              text: 'Delete chat?',
              children: [new El('BUTTON', { text: 'Delete', onclick: () => { row.remove(); } })],
            });
            overlay.append(dlg);
          },
        });
        pane.append(delBtn);
        overlay.append(pane);
      },
    });
    actionsBox.append(moreBtn);
    row.append(link);
    row.append(actionsBox);
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'convlink1234', 3000, 1);
    assert.equal(res.ok, true);
    assert.equal(res.deleted, true);
    assert.equal(res.reason, 'deleted');
  }

  // Case 10: <a data-test-id="conversation"> inside .conversation-items-container with attribute-based mat-icon pin
  for (const iconAttrs of [{ fonticon: 'keep' }, { 'data-mat-icon-name': 'push_pin' }]) {
    const doc = new El('DOCUMENT');
    const row = new El('DIV', { className: 'conversation-items-container' });
    const link = new El('A', { attrs: { 'data-test-id': 'conversation', href: '/app/attrpin12345' }, text: 'Pinned item' });
    const pinIcon = new El('MAT-ICON', { attrs: iconAttrs });
    const moreBtn = new El('BUTTON', { attrs: { 'data-test-id': 'actions-menu-button' } });
    row.append(link);
    row.append(pinIcon);
    row.append(moreBtn);
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'attrpin12345', 3000, 1);
    assert.equal(res.ok, false);
    assert.equal(res.reason, 'chat_pinned');
    assert.equal(moreBtn.clicked, 0);
  }

  // Case 11: Icon-only button (<button><mat-icon>delete</mat-icon></button>) must NOT leak icon ligature into cleanBtnText
  {
    const doc = new El('DOCUMENT');
    const overlay = new El('DIV', { className: 'cdk-overlay-container' });
    overlay.append(new El('DIV', { className: 'cdk-overlay-backdrop' }));
    doc.append(overlay);
    let iconOnlyClicked = 0;
    const row = new El('GEM-NAV-LIST-ITEM', { attrs: { 'data-test-id': 'conversation' } });
    const link = new El('A', { attrs: { href: '/app/icononly1234' }, text: 'Icon test' });
    const moreBtn = new El('BUTTON', {
      attrs: { 'data-test-id': 'actions-menu-button' },
      onclick: () => {
        const pane = new El('DIV', { className: 'cdk-overlay-pane', attrs: { role: 'menu' } });
        const delBtn = new El('BUTTON', {
          attrs: { role: 'menuitem', 'data-test-id': 'delete-button' },
          text: 'Delete',
          onclick: () => {
            const dlg = new El('MAT-DIALOG-CONTAINER', {
              text: 'Delete chat?',
              children: [
                new El('BUTTON', {
                  attrs: { 'aria-label': 'Close icon' },
                  children: [new El('MAT-ICON', { text: 'delete' })],
                  onclick: () => { iconOnlyClicked++; },
                }),
              ],
            });
            overlay.append(dlg);
          },
        });
        pane.append(delBtn);
        overlay.append(pane);
      },
    });
    row.append(link);
    row.append(moreBtn);
    doc.append(row);
    const res = await runDeleteGeminiChatInPage(doc, makeWin(), 'icononly1234', 3000, 1);
    assert.equal(res.ok, false);
    assert.equal(res.reason, 'confirm_button_missing');
    assert.equal(iconOnlyClicked, 0);
  }
  console.log('ALL_DELETE_DOM_TESTS_PASSED');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            [node_bin, "-e", js_harness, str(worker_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("ALL_DELETE_DOM_TESTS_PASSED", proc.stdout)

    def test_delegate_sidebar_retry_stall_anti_oscillation_and_max_age_retire(self) -> None:
        import os
        import threading
        import time
        import headless_resume
        import task_bus

        gem_base = "https://" + "gemini.google.com"
        orig_sessions = dict(headless_resume._WATCHED_SESSIONS)
        orig_by_task = dict(headless_resume._DELEGATE_CHAT_BY_TASK)
        orig_retired = dict(headless_resume._RETIRED_DELEGATE_DIGESTS)
        orig_events = list(headless_resume._RECENT_EVENTS)
        orig_stop = headless_resume._POLLER_STOP.is_set()
        orig_thread_cls = headless_resume.threading.Thread
        created_task_ids: list[str] = []
        stall_keys = (
            "visible_progress_signature",
            "visible_progress_seen",
            "visible_progress_max_turns",
            "visible_progress_max_chars",
            "last_visible_progress_at",
            "visible_stall_reported",
        )
        try:
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._DELEGATE_CHAT_BY_TASK.clear()
            headless_resume._RECENT_EVENTS.clear()
            headless_resume._POLLER_STOP.clear()

            # 1. Worker source guards for sidebar_not_loaded, bringToFront, side-navigation-v2 & no forced 384MB V8 cap
            worker_src = (Path(__file__).resolve().parent.parent / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
            self.assertIn("reason: 'sidebar_not_loaded'", worker_src)
            self.assertIn("await cdp.send('Page.bringToFront').catch(() => {});", worker_src)
            self.assertIn("side-navigation-v2 infinite-scroller", worker_src)
            self.assertIn("bard-sidenav, side-navigation-v2", worker_src)
            self.assertIn("async function cdpClickPoint(", worker_src)
            self.assertIn("'gemini-sidebar-not-loaded-'", worker_src)
            self.assertIn("...(MAX_OLD_SPACE_MB > 0 ? [`--js-flags=--max-old-space-size=${MAX_OLD_SPACE_MB}`] : [])", worker_src)
            self.assertNotIn("? Math.max(256, _parsedMaxOldSpace) : 384", worker_src)

            # 1b. delete_delegate_chat default timeout_seconds is 60.0s
            timeout_seen: list[float] = []
            with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(
                     headless_resume,
                     "_worker_rpc",
                     side_effect=lambda payload, timeout_s, **_kw: (
                         timeout_seen.append(timeout_s),
                         {"ok": True, "deleted": True, "reason": "deleted"},
                     )[1],
                 ):
                del_default = headless_resume.delete_delegate_chat(f"{gem_base}/app/defaulttm1234", account_id="acct-2")
            self.assertTrue(del_default["ok"])
            self.assertEqual(timeout_seen, [60.0])

            with tempfile.TemporaryDirectory() as tmpdir:
                # 2a. schedule_delegate_chat_cleanup retries once on sidebar_not_loaded and succeeds
                t_del = task_bus.create_task(mode="review", prompt="Check sidebar retry", cwd=tmpdir)
                tid_del = t_del["task_id"]
                created_task_ids.append(tid_del)
                url_del = f"{gem_base}/app/sidebarretry12"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(url_del, task_id=tid_del, account_id="acct-2", lock_model="Pro")

                rpc_calls: list[dict] = []
                threads: list[threading.Thread] = []

                def _track_threads(*a, **kw):
                    t = orig_thread_cls(*a, **kw)
                    threads.append(t)
                    return t

                def fake_sidebar_retry(payload, timeout_s, proc=None, guard_account=""):
                    rpc_calls.append(payload)
                    if len(rpc_calls) == 1:
                        return {"ok": False, "deleted": False, "reason": "sidebar_not_loaded"}
                    return {"ok": True, "deleted": True, "reason": "deleted", "chatId": "sidebarretry12"}

                with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1"}), \
                     mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_sidebar_retry), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True), \
                     mock.patch.object(headless_resume, "_emit_activity"), \
                     mock.patch.object(headless_resume._POLLER_STOP, "wait", return_value=False), \
                     mock.patch.object(headless_resume.threading, "Thread", side_effect=_track_threads):
                    self.assertTrue(
                        headless_resume.schedule_delegate_chat_cleanup(task_id=tid_del, task_state="passed", delay_seconds=0.0)
                    )
                    for t in threads:
                        t.join(timeout=3.0)
                self.assertEqual(len(rpc_calls), 2)

                # 2b. Consecutive sidebar_not_loaded strictly retries once (2 total RPCs) and logs skip
                t_del2 = task_bus.create_task(mode="review", prompt="Check sidebar cap", cwd=tmpdir)
                tid_del2 = t_del2["task_id"]
                created_task_ids.append(tid_del2)
                url_del2 = f"{gem_base}/app/sidebarfail123"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(url_del2, task_id=tid_del2, account_id="acct-2", lock_model="Pro")
                rpc_calls2: list[dict] = []
                threads2: list[threading.Thread] = []
                emitted2: list[str] = []

                def _track_threads2(*a, **kw):
                    t = orig_thread_cls(*a, **kw)
                    threads2.append(t)
                    return t

                with mock.patch.dict(os.environ, {"MCP_DELEGATE_AUTO_DELETE_CHAT": "1"}), \
                     mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                     mock.patch.object(
                         headless_resume,
                         "_worker_rpc",
                         side_effect=lambda payload, *_a, **_kw: (
                             rpc_calls2.append(payload),
                             {"ok": False, "deleted": False, "reason": "sidebar_not_loaded"},
                         )[1],
                     ), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True), \
                     mock.patch.object(headless_resume, "_emit_activity", side_effect=lambda _a, _t, s, **_k: emitted2.append(s)), \
                     mock.patch.object(headless_resume._POLLER_STOP, "wait", return_value=False), \
                     mock.patch.object(headless_resume.threading, "Thread", side_effect=_track_threads2):
                    self.assertTrue(
                        headless_resume.schedule_delegate_chat_cleanup(task_id=tid_del2, task_state="passed", delay_seconds=0.0)
                    )
                    for t in threads2:
                        t.join(timeout=3.0)
                self.assertEqual(len(rpc_calls2), 2)
                self.assertTrue(any("sidebar_not_loaded" in m for m in emitted2), emitted2)

                # 3. Stall detection resists A<->B transient oscillation, handles multi-turn switch, caps seen<=32,
                #    refreshes timer on approved_permission, and clears all 6 keys on idle/resumed/delegate_nudged/pending_cleared
                t_osc = task_bus.create_task(mode="review", prompt="Check oscillation", cwd=tmpdir)
                tid_osc = t_osc["task_id"]
                created_task_ids.append(tid_osc)
                url_osc = f"{gem_base}/app/oscillate12345"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"):
                    headless_resume._register_delegate_watch(url_osc, task_id=tid_osc, account_id="acct-2", lock_model="Pro")
                sess_osc = headless_resume._WATCHED_SESSIONS[url_osc]
                emitted_msgs: list[str] = []

                def _emit_rec(_act, _tid, summary, **_kw):
                    emitted_msgs.append(summary)

                def _apply_reply_rpc(now_ts: float, reply_payload: dict) -> dict:
                    with mock.patch.object(headless_resume.time, "time", return_value=now_ts), \
                         mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                         mock.patch.object(headless_resume, "_worker_rpc", return_value=reply_payload), \
                         mock.patch.object(headless_resume, "_emit_activity", side_effect=_emit_rec), \
                         mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                        return headless_resume.trigger_headless_resume(url_osc, source="poll")

                def _apply_meter(now_ts: float, u_t: int, m_t: int, chars: int, digest_seed: str) -> None:
                    h = (digest_seed * 64)[:64]
                    res = _apply_reply_rpc(
                        now_ts,
                        {
                            "ok": True,
                            "reason": "still_generating",
                            "live_tab": True,
                            "progress_meter": {
                                "user_turns": u_t,
                                "model_turns": m_t,
                                "visible_chars": chars,
                                "fingerprint_hash": h,
                            },
                        },
                    )
                    self.assertTrue(res["ok"], res)

                t0 = time.time() + 20.0
                _apply_meter(t0, 1, 1, 5, "a")        # initial state A
                _apply_meter(t0 + 20.0, 1, 1, 9, "b")  # unseen state B -> updates last_visible_progress_at = t0+20
                _apply_meter(t0 + 100.0, 1, 1, 5, "a")  # repeat A -> MUST NOT reset timer
                self.assertEqual(sess_osc["last_visible_progress_at"], t0 + 20.0)
                _apply_meter(t0 + 210.0, 1, 1, 9, "b")  # >=180s since t0+20 -> report stall once
                self.assertTrue(sess_osc.get("visible_stall_reported"))
                self.assertEqual(sum("疑似停滞" in m for m in emitted_msgs), 1)
                # Repeating A or swapping to same-char transient C MUST NOT trigger fake recovery
                _apply_meter(t0 + 240.0, 1, 1, 5, "a")
                _apply_meter(t0 + 270.0, 1, 1, 9, "c")
                self.assertTrue(sess_osc.get("visible_stall_reported"))
                self.assertEqual(sum("可见进展恢复" in m for m in emitted_msgs), 0)
                # Genuine monotonic text growth recovers cleanly
                _apply_meter(t0 + 300.0, 1, 1, 120, "d")
                self.assertFalse(sess_osc.get("visible_stall_reported", False))
                self.assertEqual(sum("可见进展恢复" in m for m in emitted_msgs), 1)

                # Multi-turn switch: stall again, then advance turns (1,1,120)->(2,2,10) with fewer chars MUST recover
                _apply_meter(t0 + 500.0, 1, 1, 120, "d")
                self.assertTrue(sess_osc.get("visible_stall_reported"))
                _apply_meter(t0 + 520.0, 2, 2, 10, "e")
                self.assertFalse(sess_osc.get("visible_stall_reported", False))
                self.assertEqual(sess_osc["visible_progress_max_turns"], (2, 2))
                self.assertEqual(sess_osc["visible_progress_max_chars"], 10)
                self.assertEqual(sum("可见进展恢复" in m for m in emitted_msgs), 2)

                # visible_progress_seen is capped at 32 entries
                for idx in range(36):
                    _apply_meter(t0 + 530.0 + idx, 2, 2, 20 + idx, f"{idx:02x}")
                self.assertLessEqual(len(sess_osc["visible_progress_seen"]), 32)

                # approved_permission refreshes last_visible_progress_at and clears visible_stall_reported
                sess_osc["visible_stall_reported"] = True
                sess_osc["last_visible_progress_at"] = t0
                perm_res = _apply_reply_rpc(
                    t0 + 600.0,
                    {"ok": True, "reason": "approved_permission", "label": "始终允许", "live_tab": True},
                )
                self.assertTrue(perm_res["ok"], perm_res)
                self.assertEqual(sess_osc["last_visible_progress_at"], t0 + 600.0)
                self.assertFalse(sess_osc.get("visible_stall_reported", False))

                # idle clears all 6 stall tracking keys
                _apply_reply_rpc(t0 + 610.0, {"ok": True, "reason": "idle", "live_tab": True})
                for k in stall_keys:
                    self.assertNotIn(k, sess_osc, f"idle must clear {k}")

                # resumed & delegate_nudged clear all 6 stall tracking keys
                for turn_idx, (turn_reason, kind) in enumerate((("resumed", "sentinel"), ("delegate_nudged", "nudge"))):
                    base_ts = t0 + 700.0 + turn_idx * 120.0
                    _apply_meter(base_ts, 2, 2, 80, "f")
                    sess_osc["visible_stall_reported"] = True
                    attempt_stub = {"id": "a" * 10, "kind": kind, "user_turns": 2, "fingerprint_hash": "0" * 64}
                    with mock.patch.object(headless_resume.time, "time", return_value=base_ts + 10.0), \
                         mock.patch.object(headless_resume, "_emit_activity", side_effect=_emit_rec), \
                         mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                        with headless_resume._LOCK:
                            sess_osc["resume_rpc_id"] = "rpc_clr"
                            sess_osc["resume_pending"] = attempt_stub
                        clr_res = headless_resume._apply_resume_reply(
                            norm_url=url_osc,
                            bound_record=sess_osc,
                            target_account="acct-2",
                            effective_lock_model="Pro",
                            bound_task_id=tid_osc,
                            req_id="rpc_clr",
                            pending=attempt_stub,
                            attempt_record=attempt_stub,
                            fp="",
                            is_poll=True,
                            res={"ok": True, "reason": "resume_observed", "resume_attempt": attempt_stub},
                        )
                    self.assertTrue(clr_res["ok"], clr_res)
                    for k in stall_keys:
                        self.assertNotIn(k, sess_osc, f"{turn_reason} must clear {k}")

                # pending_cleared also clears all 6 stall tracking keys
                _apply_meter(t0 + 960.0, 2, 2, 90, "1")
                sess_osc["visible_stall_reported"] = True
                unk_stub = {"id": "b" * 10, "kind": "unknown"}
                with mock.patch.object(headless_resume.time, "time", return_value=t0 + 970.0), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                    with headless_resume._LOCK:
                        sess_osc["resume_rpc_id"] = "rpc_unk"
                        sess_osc["resume_pending"] = unk_stub
                    pc_res = headless_resume._apply_resume_reply(
                        norm_url=url_osc,
                        bound_record=sess_osc,
                        target_account="acct-2",
                        effective_lock_model="Pro",
                        bound_task_id=tid_osc,
                        req_id="rpc_unk",
                        pending=unk_stub,
                        attempt_record=unk_stub,
                        fp="",
                        is_poll=True,
                        res={"ok": True, "reason": "resume_observed", "resume_attempt": unk_stub, "cleared_without_resume": True},
                    )
                self.assertEqual(pc_res.get("reason"), "pending_cleared")
                for k in stall_keys:
                    self.assertNotIn(k, sess_osc, f"pending_cleared must clear {k}")

                # 4. Orphaned delegate session (>45m) auto-retires & closes tab;
                #    fresh delegate (<45m) and older ordinary session (>45m, <12h) MUST stay untouched
                t_old = task_bus.create_task(mode="review", prompt="Orphan watch", cwd=tmpdir)
                tid_old = t_old["task_id"]
                created_task_ids.append(tid_old)
                url_old = f"{gem_base}/app/orphanwatch123"
                t_fresh = task_bus.create_task(mode="review", prompt="Fresh watch", cwd=tmpdir)
                tid_fresh = t_fresh["task_id"]
                created_task_ids.append(tid_fresh)
                url_fresh = f"{gem_base}/app/freshwatch1234"
                url_ord = f"{gem_base}/app/ordinarychat12"
                with mock.patch.object(headless_resume, "_ensure_poller_thread_locked"), \
                     mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                    headless_resume._register_delegate_watch(url_old, task_id=tid_old, account_id="acct-2", lock_model="Pro")
                    headless_resume._register_delegate_watch(url_fresh, task_id=tid_fresh, account_id="acct-2", lock_model="Pro")
                    headless_resume.register_watched_session(url_ord, title="Ordinary chat", account_id="acct-2")
                now_val = time.time()
                headless_resume._WATCHED_SESSIONS[url_old]["delegate_dispatched_at"] = (
                    now_val - headless_resume._DELEGATE_WATCH_MAX_AGE_SECONDS - 30.0
                )
                headless_resume._WATCHED_SESSIONS[url_fresh]["delegate_dispatched_at"] = now_val - 600.0
                headless_resume._WATCHED_SESSIONS[url_ord]["last_seen"] = int(now_val - 7200.0)
                closed_tabs: list[dict] = []
                with mock.patch.object(
                    headless_resume,
                    "_schedule_close_delegate_tab_async",
                    side_effect=lambda **kw: closed_tabs.append(kw),
                ), mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                    with headless_resume._LOCK:
                        headless_resume._next_watcher_candidate_locked(now_val, set(), 2, False)
                self.assertNotIn(url_old, headless_resume._WATCHED_SESSIONS)
                self.assertIn(url_fresh, headless_resume._WATCHED_SESSIONS)
                self.assertIn(url_ord, headless_resume._WATCHED_SESSIONS)
                self.assertTrue(any(c.get("task_id") == tid_old for c in closed_tabs))
                self.assertFalse(any(c.get("task_id") == tid_fresh for c in closed_tabs))
        finally:
            for tid in created_task_ids:
                try:
                    task_bus.cancel_task(tid, reason="test cleanup")
                except Exception:
                    pass
                with task_bus._LOCK:
                    task_bus._TASKS.pop(tid, None)
                    try:
                        task_bus._TASK_ORDER.remove(tid)
                    except ValueError:
                        pass
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._WATCHED_SESSIONS.update(orig_sessions)
            headless_resume._DELEGATE_CHAT_BY_TASK.clear()
            headless_resume._DELEGATE_CHAT_BY_TASK.update(orig_by_task)
            headless_resume._RETIRED_DELEGATE_DIGESTS.clear()
            headless_resume._RETIRED_DELEGATE_DIGESTS.update(orig_retired)
            headless_resume._RECENT_EVENTS.clear()
            headless_resume._RECENT_EVENTS.extend(orig_events)
            if orig_stop:
                headless_resume._POLLER_STOP.set()
            else:
                headless_resume._POLLER_STOP.clear()

    def test_v2_8_5_concurrent_dispatch_spread_serialize_nav_rotate_and_sidebar_fallback(self) -> None:
        import os
        import subprocess
        import threading
        import time
        from pathlib import Path
        import headless_resume

        gem_base = "https://" + "gemini.google.com"
        orig_sessions = dict(headless_resume._WATCHED_SESSIONS)
        orig_busy = dict(headless_resume._GEMINI_WEB_DISPATCH_BUSY)
        orig_ai_busy = dict(headless_resume._AISTUDIO_BUSY)
        try:
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._GEMINI_WEB_DISPATCH_BUSY.clear()
            headless_resume._AISTUDIO_BUSY.clear()

            # 1. Two concurrent unnamed dispatches spread across acct-2 and acct-1 instead of colliding on acct-2
            started_gate = threading.Event()
            release_gate = threading.Event()
            picked_accounts: list[str] = []
            picked_lock = threading.Lock()

            def fake_spread_rpc(payload, timeout_s, proc=None, guard_account=None, **_kw):
                acct = payload["account_id"]
                with picked_lock:
                    picked_accounts.append(acct)
                    if len(picked_accounts) == 1:
                        started_gate.set()
                if acct == "acct-2":
                    release_gate.wait(timeout=3.0)
                return {"ok": True, "reason": "dispatched", "chatUrl": f"{gem_base}/app/spread_{acct}"}

            res_map: dict[str, dict] = {}
            with mock.patch.dict(
                os.environ,
                {"MCP_GEMINI_WEB_ACCOUNTS": "acct-2,acct-1", "MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-3"},
                clear=False,
            ), mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2", "acct-3"]), \
                 mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_spread_rpc), \
                 mock.patch.object(headless_resume, "_register_delegate_watch"), \
                 mock.patch.object(headless_resume, "_record_event"), \
                 mock.patch.object(headless_resume, "_emit_activity"):
                t1 = threading.Thread(
                    target=lambda: res_map.__setitem__(
                        "t1", headless_resume.dispatch_delegate_task(task_id="dt-sp1", prompt_text="p1")
                    )
                )
                t2 = threading.Thread(
                    target=lambda: (
                        started_gate.wait(timeout=3.0),
                        res_map.__setitem__(
                            "t2", headless_resume.dispatch_delegate_task(task_id="dt-sp2", prompt_text="p2")
                        ),
                        release_gate.set(),
                    )
                )
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
            self.assertTrue(res_map["t1"]["ok"])
            self.assertTrue(res_map["t2"]["ok"])
            self.assertEqual(set(picked_accounts), {"acct-2", "acct-1"})
            self.assertEqual(headless_resume._GEMINI_WEB_DISPATCH_BUSY, {})

            # 2. navigate_timeout with submission_state='not_sent' rotates to next candidate account
            rot_seen: list[str] = []

            def fake_nav_timeout_rpc(payload, timeout_s, proc=None, guard_account=None, **_kw):
                rot_seen.append(payload["account_id"])
                if payload["account_id"] == "acct-2":
                    return {
                        "ok": False,
                        "reason": "navigate_timeout",
                        "failure_stage": "navigation",
                        "submission_state": "not_sent",
                        "error": "CDP 导航超时（Page.navigate）",
                    }
                return {"ok": True, "reason": "dispatched", "chatUrl": f"{gem_base}/app/rot_ok1"}

            with mock.patch.dict(
                os.environ,
                {"MCP_GEMINI_WEB_ACCOUNTS": "acct-2,acct-1", "MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-3"},
                clear=False,
            ), mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-1", "acct-2", "acct-3"]), \
                 mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_nav_timeout_rpc), \
                 mock.patch.object(headless_resume, "_register_delegate_watch"), \
                 mock.patch.object(headless_resume, "_record_event"), \
                 mock.patch.object(headless_resume, "_emit_activity"):
                r_rot = headless_resume.dispatch_delegate_task(task_id="dt-navrot", prompt_text="hi")
            self.assertTrue(r_rot["ok"])
            self.assertEqual(rot_seen, ["acct-2", "acct-1"])

            # 3. Single-account concurrent dispatches serialize (max concurrency = 1 on same account)
            active_now = 0
            max_active = 0
            active_lock = threading.Lock()

            def fake_serial_rpc(payload, timeout_s, proc=None, guard_account=None, **_kw):
                nonlocal active_now, max_active
                with active_lock:
                    active_now += 1
                    max_active = max(max_active, active_now)
                time.sleep(0.15)
                with active_lock:
                    active_now -= 1
                return {"ok": True, "reason": "dispatched", "chatUrl": f"{gem_base}/app/ser_{payload['task_id']}"}

            with mock.patch.dict(
                os.environ,
                {"MCP_GEMINI_WEB_ACCOUNTS": "acct-2", "MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-1,acct-3"},
                clear=False,
            ), mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-2"]), \
                 mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_serial_rpc), \
                 mock.patch.object(headless_resume, "_register_delegate_watch"), \
                 mock.patch.object(headless_resume, "_record_event"), \
                 mock.patch.object(headless_resume, "_emit_activity"):
                ts = [
                    threading.Thread(target=headless_resume.dispatch_delegate_task, kwargs={"task_id": f"dt-s{i}", "prompt_text": "p"})
                    for i in range(2)
                ]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(timeout=5.0)
            self.assertEqual(max_active, 1)

            # 4. delete_delegate_chat yields account_busy while a Gemini Web dispatch is in-flight on that account
            headless_resume._gemini_dispatch_busy_add("acct-2", 1)
            try:
                busy_del = headless_resume.delete_delegate_chat(f"{gem_base}/app/busycheck12", account_id="acct-2")
            finally:
                headless_resume._gemini_dispatch_busy_add("acct-2", -1)
            self.assertFalse(busy_del["ok"])
            self.assertEqual(busy_del["reason"], "account_busy")

            # 5. Worker source guards & Node test for forceClickToggle on false-positive expanded sidebar
            worker_path = Path(__file__).resolve().parent.parent / "scripts" / "headless-resume-worker.mjs"
            worker_src = worker_path.read_text(encoding="utf-8")
            self.assertIn("initialNavTimedOut", worker_src)
            self.assertIn("reason: initialNavTimedOut ? 'navigate_timeout'", worker_src)
            self.assertIn("inspectSidebarExpr(false, true)", worker_src)
            node_script = (
                "const fs = require('fs');\n"
                f"const src = fs.readFileSync({str(worker_path)!r}, 'utf8');\n"
                "const start = src.indexOf('function inspectGeminiSidebarStateInPage(');\n"
                "let depth = 0, end = -1, inBody = false;\n"
                "for (let i = start; i < src.length; i++) {\n"
                "  if (src[i] === '{') { depth++; inBody = true; }\n"
                "  else if (src[i] === '}') { depth--; if (inBody && depth === 0) { end = i + 1; break; } }\n"
                "}\n"
                "const fn = new Function(src.slice(start, end) + '; return inspectGeminiSidebarStateInPage;')();\n"
                "let clicks = 0;\n"
                "const toggleBtn = { tagName: 'BUTTON', getAttribute: (k) => k === 'data-test-id' ? 'side-nav-menu-button' : '', getBoundingClientRect: () => ({ left: 10, width: 32, height: 32 }), click: () => { clicks++; } };\n"
                "const navBox = { tagName: 'SIDE-NAVIGATION-V2', getAttribute: () => '', getBoundingClientRect: () => ({ left: 0, width: 220, height: 800 }) };\n"
                "const doc = { querySelectorAll: (sel) => sel.includes('a[href') ? [] : sel.includes('side-nav-menu-button') ? [toggleBtn] : sel.includes('side-navigation-v2') ? [navBox] : [] };\n"
                "const win = { getComputedStyle: () => ({ display: 'block', visibility: 'visible' }) };\n"
                "const r1 = fn(doc, win, true, false);\n"
                "const r2 = fn(doc, win, false, true);\n"
                "console.log(JSON.stringify({ r1, r2, clicks }));\n"
            )
            proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            import json as _json
            parsed = _json.loads(proc.stdout.strip())
            self.assertTrue(parsed["r1"]["expanded"])
            self.assertFalse(parsed["r1"]["clicked"])
            self.assertTrue(parsed["r2"]["clicked"])
            self.assertEqual(parsed["clicks"], 1)

            # 6. no_concrete_chat_url rotation (not_sent rotates, ambiguous does not) + liveDelegateTab without URL logs ok
            self.assertIn("extendedUrlWait", worker_src)
            self.assertIn("stillGeneratingNoUrl", worker_src)
            self.assertIn("reason: 'no_concrete_chat_url'", worker_src)
            self.assertIn("afterFirstToggle", worker_src)
            self.assertIn('button[aria-label*="主菜单"]', worker_src)

            rot_calls = []

            def fake_no_url_not_sent(payload, timeout_s, proc=None, guard_account=""):
                rot_calls.append(payload["account_id"])
                if len(rot_calls) == 1:
                    return {
                        "ok": False,
                        "reason": "no_concrete_chat_url",
                        "submission_state": "not_sent",
                        "chatUrl": f"{gem_base}/app",
                        "error": "bounce",
                    }
                return {"ok": True, "reason": "dispatched", "chatUrl": f"{gem_base}/app/recovered123"}

            with mock.patch.dict(
                os.environ,
                {"MCP_GEMINI_WEB_ACCOUNTS": "acct-2,acct-3", "MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-1"},
                clear=False,
            ), mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-2", "acct-3"]), \
                 mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_no_url_not_sent), \
                 mock.patch.object(headless_resume, "_register_delegate_watch"), \
                 mock.patch.object(headless_resume, "_record_event"), \
                 mock.patch.object(headless_resume, "_emit_activity"):
                res_rot = headless_resume.dispatch_delegate_task(task_id="dt-nourl-rot", prompt_text="p")
            self.assertTrue(res_rot["ok"])
            self.assertEqual(len(rot_calls), 2)

            ambig_calls = []

            def fake_no_url_ambig(payload, timeout_s, proc=None, guard_account=""):
                ambig_calls.append(payload["account_id"])
                return {
                    "ok": False,
                    "reason": "no_concrete_chat_url",
                    "submission_state": "ambiguous",
                    "chatUrl": f"{gem_base}/app",
                    "error": "stopped without url",
                }

            with mock.patch.dict(
                os.environ,
                {"MCP_GEMINI_WEB_ACCOUNTS": "acct-2,acct-3", "MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-1"},
                clear=False,
            ), mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-2", "acct-3"]), \
                 mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(headless_resume, "_worker_rpc", side_effect=fake_no_url_ambig), \
                 mock.patch.object(headless_resume, "_register_delegate_watch"), \
                 mock.patch.object(headless_resume, "_record_event"), \
                 mock.patch.object(headless_resume, "_emit_activity"):
                res_ambig = headless_resume.dispatch_delegate_task(task_id="dt-nourl-amb", prompt_text="p")
            self.assertFalse(res_ambig["ok"])
            self.assertEqual(len(ambig_calls), 1)

            live_emitted = []
            with mock.patch.dict(
                os.environ,
                {"MCP_GEMINI_WEB_ACCOUNTS": "acct-2", "MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS": "acct-1,acct-3"},
                clear=False,
            ), mock.patch.object(headless_resume, "_resolve_aistudio_account_order", return_value=["acct-2"]), \
                 mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(
                     headless_resume,
                     "_worker_rpc",
                     return_value={"ok": True, "reason": "dispatched", "chatUrl": f"{gem_base}/app", "liveDelegateTab": True},
                 ), \
                 mock.patch.object(headless_resume, "_register_delegate_watch"), \
                 mock.patch.object(headless_resume, "_record_event"), \
                 mock.patch.object(
                     headless_resume,
                     "_emit_activity",
                     side_effect=lambda *a, **kw: live_emitted.append((a[2], kw.get("status"))),
                 ):
                res_live = headless_resume.dispatch_delegate_task(task_id="dt-nourl-live", prompt_text="p")
            self.assertTrue(res_live["ok"])
            self.assertTrue(any("已保留常驻标签页继续执行" in m and st == "ok" for m, st in live_emitted), live_emitted)
            closed_live = []
            with mock.patch.object(
                headless_resume,
                "_schedule_close_delegate_tab_async",
                side_effect=lambda **kw: closed_live.append(kw),
            ):
                self.assertTrue(headless_resume.retire_delegate_task("dt-nourl-live"))
            self.assertEqual(len(closed_live), 1)
            self.assertEqual(closed_live[0]["task_id"], "dt-nourl-live")
            self.assertEqual(closed_live[0]["url"], "")
            headless_resume._DELEGATE_CHAT_BY_TASK.pop("dt-nourl-live", None)

            # 7. Node test for zh-CN 主菜单 toggleBtn + convCount/toggleAria diag
            zh_script = (
                "const fs = require('fs');\n"
                f"const src = fs.readFileSync({str(worker_path)!r}, 'utf8');\n"
                "const start = src.indexOf('function inspectGeminiSidebarStateInPage(');\n"
                "let depth = 0, end = -1, inBody = false;\n"
                "for (let i = start; i < src.length; i++) {\n"
                "  if (src[i] === '{') { depth++; inBody = true; }\n"
                "  else if (src[i] === '}') { depth--; if (inBody && depth === 0) { end = i + 1; break; } }\n"
                "}\n"
                "const fn = new Function(src.slice(start, end) + '; return inspectGeminiSidebarStateInPage;')();\n"
                "let clicks = 0;\n"
                "const zhBtn = { tagName: 'BUTTON', getAttribute: (k) => k === 'aria-label' ? '主菜单' : '', getBoundingClientRect: () => ({ left: 10, width: 32, height: 32 }), click: () => { clicks++; } };\n"
                "const convItem = { tagName: 'DIV', getAttribute: (k) => k === 'data-test-id' ? 'conversation' : '', getBoundingClientRect: () => ({ left: 20, width: 200, height: 36 }) };\n"
                "const doc = { querySelectorAll: (sel) => sel.includes('主菜单') ? [zhBtn] : sel.includes('data-test-id=\"conversation\"') ? [convItem] : [] };\n"
                "const win = { getComputedStyle: () => ({ display: 'block', visibility: 'visible' }) };\n"
                "console.log(JSON.stringify(fn(doc, win, true, false)));\n"
            )
            proc_zh = subprocess.run(["node", "-e", zh_script], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc_zh.returncode, 0, proc_zh.stderr)
            parsed_zh = _json.loads(proc_zh.stdout.strip())
            self.assertTrue(parsed_zh["hasToggle"])
            self.assertTrue(parsed_zh["clicked"])
            self.assertEqual(parsed_zh["convCount"], 1)
            self.assertEqual(parsed_zh["toggleAria"], "主菜单")

            # 7b. Regression: Gemini lr26/ia-redesign nests <bard-sidenav> inside <main class="chat-app">;
            #     sidebar links/conversations inside <bard-sidenav> must NOT be excluded by isInMain/isInMainContent,
            #     while chat-body links directly inside <main> (outside sidenav) must still be excluded.
            lr26_script = (
                "const fs = require('fs');\n"
                f"const src = fs.readFileSync({str(worker_path)!r}, 'utf8');\n"
                "function extractFn(sig) {\n"
                "  const start = src.indexOf(sig);\n"
                "  let depth = 0, end = -1, inBody = false;\n"
                "  for (let i = start; i < src.length; i++) {\n"
                "    if (src[i] === '{') { depth++; inBody = true; }\n"
                "    else if (src[i] === '}') { depth--; if (inBody && depth === 0) { end = i + 1; break; } }\n"
                "  }\n"
                "  return src.slice(start, end);\n"
                "}\n"
                "const { inspectGeminiSidebarStateInPage, runDeleteGeminiChatInPage } = new Function(\n"
                "  extractFn('function inspectGeminiSidebarStateInPage(') + '\\n' +\n"
                "  extractFn('async function runDeleteGeminiChatInPage(') +\n"
                "  '\\nreturn { inspectGeminiSidebarStateInPage, runDeleteGeminiChatInPage };'\n"
                ")();\n"
                "const mainEl = { tagName: 'MAIN', getAttribute: () => '', parentElement: null };\n"
                "const sidenavEl = { tagName: 'BARD-SIDENAV', getAttribute: () => '侧边导航栏', parentElement: mainEl, getBoundingClientRect: () => ({ left: 0, top: 0, width: 288, height: 900 }), querySelectorAll: () => [] };\n"
                "const navContentEl = { tagName: 'SIDE-NAVIGATION-CONTENT', getAttribute: () => '', parentElement: sidenavEl };\n"
                "const sideLink = { tagName: 'A', parentElement: navContentEl, getAttribute: (k) => k === 'href' ? '/app/lr26chat1234' : '', getBoundingClientRect: () => ({ left: 16, top: 140, width: 240, height: 32 }) };\n"
                "const bodyLink = { tagName: 'A', parentElement: mainEl, getAttribute: (k) => k === 'href' ? '/app/bodylink1234' : '', getBoundingClientRect: () => ({ left: 120, top: 240, width: 200, height: 24 }) };\n"
                "const convItem = { tagName: 'GEM-NAV-LIST-ITEM', parentElement: navContentEl, getAttribute: () => '', getBoundingClientRect: () => ({ left: 12, top: 140, width: 260, height: 36 }) };\n"
                "const iconOnlyBtn = { tagName: 'BUTTON', parentElement: navContentEl, getAttribute: () => '', getBoundingClientRect: () => ({ left: 244, top: 8, width: 36, height: 36 }), querySelector: () => ({ getAttribute: (k) => k === 'fonticon' ? 'side_nav' : '' }), click: () => {} };\n"
                "const doc = {\n"
                "  querySelectorAll: (sel) => {\n"
                "    if (sel.includes('a[href*=\"/app/\"]')) return [sideLink, bodyLink];\n"
                "    if (sel.includes('gem-nav-list-item')) return [convItem];\n"
                "    if (sel.includes('bard-sidenav')) return [sidenavEl];\n"
                "    if (sel === 'button') return [iconOnlyBtn];\n"
                "    return [];\n"
                "  },\n"
                "  querySelector: () => null,\n"
                "};\n"
                "const win = { location: { origin: 'https://gemini.google.com' }, getComputedStyle: () => ({ display: 'block', visibility: 'visible' }) };\n"
                "const st = inspectGeminiSidebarStateInPage(doc, win, true, false);\n"
                "(async () => {\n"
                "  const bodyRes = await runDeleteGeminiChatInPage(doc, win, 'bodylink1234', 600, 1);\n"
                "  console.log(JSON.stringify({ st, bodyRes }));\n"
                "})();\n"
            )
            proc_lr26 = subprocess.run(["node", "-e", lr26_script], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc_lr26.returncode, 0, proc_lr26.stderr)
            parsed_lr26 = _json.loads(proc_lr26.stdout.strip())
            self.assertEqual(parsed_lr26["st"]["linkCount"], 1)
            self.assertEqual(parsed_lr26["st"]["convCount"], 1)
            self.assertTrue(parsed_lr26["st"]["expanded"])
            self.assertTrue(parsed_lr26["st"]["hasToggle"])
            self.assertFalse(parsed_lr26["st"]["clicked"])
            self.assertEqual(parsed_lr26["bodyRes"]["reason"], "not_found")

            # 8. Cross-dispatch stale composer draft hygiene: clearGeminiComposerDraft enforces totalDeadline,
            #    in-page /app + non-generating guards, and clears leftover drafts pre-lock and on bounce-back.
            worker_src = worker_path.read_text(encoding="utf-8")
            self.assertIn("const clearGeminiComposerDraft = async () =>", worker_src)
            self.assertIn("const remaining = totalDeadline - Date.now() - 1500;", worker_src)
            self.assertIn("if (remaining < 1000) return false;", worker_src)
            self.assertIn("if (!(${GEMINI_HOME_URL_RE.toString()}).test(location.href || '')) return false;", worker_src)
            self.assertIn("el.dispatchEvent(new Event('input', { bubbles: true }));", worker_src)
            clear_def_idx = worker_src.find("const clearGeminiComposerDraft = async () =>")
            settled_idx = worker_src.find("await waitForGeminiSettled(cdp, activeNavAt", clear_def_idx)
            pre_lock_clear_idx = worker_src.find("if (await clearGeminiComposerDraft()) await sleep(300);", clear_def_idx)
            self.assertGreater(pre_lock_clear_idx, clear_def_idx)
            self.assertLess(pre_lock_clear_idx, settled_idx)
            bounce_idx = worker_src.find("if (promptStillInComposer)")
            bounce_clear_idx = worker_src.find("await clearGeminiComposerDraft();", bounce_idx)
            self.assertGreater(bounce_idx, 0)
            self.assertGreater(bounce_clear_idx, bounce_idx)
        finally:
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._WATCHED_SESSIONS.update(orig_sessions)
            headless_resume._GEMINI_WEB_DISPATCH_BUSY.clear()
            headless_resume._GEMINI_WEB_DISPATCH_BUSY.update(orig_busy)
            headless_resume._AISTUDIO_BUSY.clear()
            headless_resume._AISTUDIO_BUSY.update(orig_ai_busy)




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
