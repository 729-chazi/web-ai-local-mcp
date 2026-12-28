import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import headless_resume
import local_subagent

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestAiStudioMultiAccountRotation(unittest.TestCase):
    def setUp(self):
        headless_resume.reset_aistudio_quota_state()
        headless_resume._SOFT_COOLDOWN.clear()

    def tearDown(self):
        headless_resume.reset_aistudio_quota_state()
        headless_resume._SOFT_COOLDOWN.clear()

    def test_resolve_order_from_external_accounts_json(self):
        with tempfile.TemporaryDirectory() as td:
            acc_file = Path(td) / "accounts.json"
            acc_file.write_text(
                json.dumps(
                    {
                        "activeAccount": "acct-3",
                        "accountOrder": ["acct-3", "acct-1", "acct-2", "acct-disabled", "acct-blocked"],
                        "accounts": [
                            {"id": "acct-1", "enabled": True, "disabledTiers": ["gemini-ask", "aistudio-api"]},
                            {"id": "acct-2", "enabled": True, "disabledTiers": ["aistudio-api"]},
                            {"id": "acct-3", "enabled": True, "disabledTiers": ["gemini-web", "aistudio-api"]},
                            {"id": "acct-disabled", "enabled": False, "disabledTiers": []},
                            {"id": "acct-blocked", "enabled": True, "disabledTiers": ["aistudio-web"]},
                            {"id": "acct-extra", "enabled": True, "disabledTiers": []},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR": td,
                "MCP_AISTUDIO_ACCOUNTS": "",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(
                    headless_resume._resolve_aistudio_account_order(""),
                    ["acct-3", "acct-1", "acct-2", "acct-extra"],
                )
                self.assertEqual(
                    headless_resume._resolve_aistudio_account_order("auto"),
                    ["acct-3", "acct-1", "acct-2", "acct-extra"],
                )
                # Explicit account bypasses rotation
                self.assertEqual(headless_resume._resolve_aistudio_account_order("acct-2"), ["acct-2"])

    def test_env_override_and_invalid_explicit_account(self):
        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-2, acct-3, acct-2, bad id!"}, clear=False):
            self.assertEqual(headless_resume._resolve_aistudio_account_order(""), ["acct-2", "acct-3"])

        res = headless_resume.run_aistudio_web_task(prompt_text="hello", account_id="bad/acct")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "invalid_account")

    def test_quota_failover_and_in_memory_skip_same_pt_day(self):
        calls: list[str] = []

        def _fake_single(*, acct, clean_prompt, attachments, model, thinking, timeout_seconds, keep_session=False):
            calls.append(acct)
            if acct == "acct-3":
                return {"ok": False, "reason": "quota_exceeded", "error": "quota limit", "account_id": acct, "submission_state": "rejected"}
            return {"ok": True, "text": f"ok from {acct}", "model": model, "thinking": thinking, "account_id": acct}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1,acct-2"}, clear=False), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=_fake_single
        ), mock.patch.object(headless_resume, "_current_pt_day", return_value="2026-12-11"):
            res1 = headless_resume.run_aistudio_web_task(prompt_text="review diff")
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["account_id"], "acct-1")
            self.assertEqual(calls, ["acct-3", "acct-1"])

            # Second call on the same PT day skips acct-3 without invoking Chrome
            calls.clear()
            res2 = headless_resume.run_aistudio_web_task(prompt_text="review diff 2")
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["account_id"], "acct-1")
            self.assertEqual(calls, ["acct-1"])
            self.assertEqual(res2["attempts"][0], {"account_id": "acct-3", "status": "skipped", "reason": "quota_exhausted_today"})

        # Next PT day resets automatically
        calls.clear()
        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}, clear=False), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", return_value={"ok": True, "text": "fresh", "account_id": "acct-3"}
        ) as m_single, mock.patch.object(headless_resume, "_current_pt_day", return_value="2026-12-12"):
            res3 = headless_resume.run_aistudio_web_task(prompt_text="next day")
            self.assertTrue(res3["ok"])
            self.assertEqual(res3["account_id"], "acct-3")
            self.assertEqual(m_single.call_args.kwargs["acct"], "acct-3")

    def test_external_quota_state_skip_and_all_exhausted_instant_return(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "quota-state.json").write_text(
                json.dumps(
                    {
                        "accounts": {
                            "acct-3": {"tiers": {"aistudio-web": {"exhaustedDate": "2026-12-11"}}},
                            "acct-1": {"tiers": {"aistudio-web": {"exhausted": True, "date": "2026-12-11"}}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR": td,
                "MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1",
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                headless_resume, "_current_pt_day", return_value="2026-12-11"
            ), mock.patch.object(headless_resume, "_run_aistudio_web_single") as m_single:
                res = headless_resume.run_aistudio_web_task(prompt_text="check quota")
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], "quota_exceeded")
                self.assertEqual(m_single.call_count, 0)

    def test_auth_and_run_not_started_failover_preserves_needs_human(self):
        def _fake_fail(*, acct, clean_prompt, attachments, model, thinking, timeout_seconds, keep_session=False):
            if acct == "acct-3":
                return {"ok": False, "needs_human": True, "reason": "auth_required", "error": "not logged in", "account_id": acct, "submission_state": "not_sent"}
            return {"ok": False, "reason": "run_not_started", "error": "did not start", "account_id": acct, "submission_state": "not_sent"}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}, clear=False), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=_fake_fail
        ):
            res = headless_resume.run_aistudio_web_task(prompt_text="review")
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("needs_human"))
            self.assertEqual(len(res["attempts"]), 2)

    def test_local_subagent_reports_actual_rotated_account(self):
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
            headless_resume,
            "run_aistudio_web_task",
            return_value={"ok": True, "text": "Rotated OK", "model": "Pro", "thinking": "high", "account_id": "acct-3"},
        ):
            os.environ.pop("LOCAL_MCP_EXTERNAL_AI_CMD", None)
            out = asyncio.run(
                local_subagent.run_parallel_web_subagents(
                    [{"id": "t1", "role": "Reviewer", "prompt": "Review this", "files": []}],
                    backend="aistudio_web",
                )
            )
        self.assertEqual(out["succeeded"], 1)
        self.assertEqual(out["results"][0]["account_id"], "acct-3")

    def test_generation_failed_rotates_to_next_account(self):
        def _fake(*, acct, clean_prompt, attachments, model, thinking, timeout_seconds, keep_session=False):
            if acct == "acct-3":
                return {"ok": False, "reason": "generation_failed", "error": "Failed to generate content", "account_id": acct, "submission_state": "rejected"}
            return {"ok": True, "text": "acct-1 ok", "account_id": acct}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}, clear=False), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=_fake
        ):
            res = headless_resume.run_aistudio_web_task(prompt_text="review", timeout_seconds=120.0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["account_id"], "acct-1")

    def test_permission_denied_and_timeout_rotation_and_budget_exhausted(self):
        # permission_denied rotates from acct-3 -> acct-1
        seen: list[tuple[str, float]] = []

        def _fake_perm(*, acct, clean_prompt, attachments, model, thinking, timeout_seconds, keep_session=False):
            seen.append((acct, timeout_seconds))
            if acct == "acct-3":
                return {"ok": False, "reason": "permission_denied", "error": "permission denied", "account_id": acct, "submission_state": "rejected"}
            return {"ok": True, "text": "acct-1 ok", "account_id": acct}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}, clear=False), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=_fake_perm
        ):
            res = headless_resume.run_aistudio_web_task(prompt_text="review", timeout_seconds=120.0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["account_id"], "acct-1")
        # First attempt reserved budget for rotation (120 * 0.75 = 90s)
        self.assertLessEqual(seen[0][1], 90.5)

        # Mid-rotation budget_exhausted skips remaining accounts
        headless_resume._SOFT_COOLDOWN.clear()
        t_values = iter([1000.0, 1000.0, 1050.0])
        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}, clear=False), mock.patch.object(
            headless_resume.time, "monotonic", side_effect=lambda: next(t_values, 1050.0)
        ), mock.patch.object(
            headless_resume,
            "_run_aistudio_web_single",
            return_value={"ok": False, "reason": "timeout", "error": "timed out", "account_id": "acct-3", "submission_state": "not_sent"},
        ):
            res_b = headless_resume.run_aistudio_web_task(prompt_text="review", timeout_seconds=60.0)
        self.assertFalse(res_b["ok"])
        self.assertEqual(res_b["attempts"][-1], {"account_id": "acct-1", "status": "skipped", "reason": "budget_exhausted"})

        # Single-account quota_exceeded returns account_id cleanly
        with mock.patch.object(
            headless_resume,
            "_run_aistudio_web_single",
            return_value={"ok": False, "reason": "quota_exceeded", "error": "quota", "account_id": "acct-9"},
        ):
            res_q = headless_resume.run_aistudio_web_task(prompt_text="review", account_id="acct-9")
        self.assertFalse(res_q["ok"])
        self.assertEqual(res_q["reason"], "quota_exceeded")
        self.assertEqual(res_q["account_id"], "acct-9")

    def test_watcher_profiles_fallback_ordering_and_delegate_account_id_propagation(self):
        import argparse
        import importlib.util

        with tempfile.TemporaryDirectory() as fake_home:
            wp = Path(fake_home) / ".gemini-local-mcp" / "watcher-profiles"
            (wp / "acct-3").mkdir(parents=True)
            (wp / "acct-1").mkdir(parents=True)
            (wp / "acct-2").mkdir(parents=True)
            (wp / "bad dir!").mkdir(parents=True)
            env = {"MCP_AISTUDIO_ACCOUNTS": "", "LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR": ""}
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                headless_resume.Path, "home", return_value=Path(fake_home)
            ):
                self.assertEqual(headless_resume._resolve_aistudio_account_order(""), ["acct-1", "acct-2", "acct-3"])

        # Verify delegate-to-gemini.py propagates account_id from aistudio-web response
        spec = importlib.util.spec_from_file_location("delegate_cli", REPO_ROOT / "scripts" / "delegate-to-gemini.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._read_manual_round_limit = lambda: None
        mod._append_round_audit = lambda *a, **k: None
        mod._configured_rule_files = lambda: []  # 不读开发机 .env 里的全局规则文件
        args = argparse.Namespace(
            host="127.0.0.1",
            port=8765,
            test_cmd="",
            auto_context=False,
            max_auto_context=0,
            mode="review",
            account="",
            thinking="high",
            timeout=60.0,
        )
        fake_resp = {
            "ok": True,
            "account_id": "acct-3",
            "model": "Pro",
            "thinking": "high",
            "text": json.dumps({"status": "passed", "summary": "all good", "tests_passed": True}),
        }
        with mock.patch.object(mod, "_http_json", return_value=(200, fake_resp)):
            code, out = mod._run_aistudio_web(
                args=args,
                prompt_text="check",
                cwd=REPO_ROOT,
                validated_attachments=[],
                context_files=[],
                model="gemini-2.5-pro",
                http_opener=mock.MagicMock(),
                secret="sec",
                extra_secrets=[],
            )
        self.assertEqual(code, 0)
        self.assertEqual(out["account_id"], "acct-3")

    def test_quota_exhausted_persists_across_restarts_and_expires_after_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td)
            hook_events: list[tuple[str, str, str]] = []
            headless_resume.set_activity_hook(lambda action, target, summary, **_kw: hook_events.append((action, target, summary)))
            try:
                with mock.patch.object(headless_resume, "_WATCHER_CONFIG_DIR", cfg_dir):
                    headless_resume.reset_aistudio_quota_state(clear_disk=True)
                    headless_resume._AISTUDIO_QUOTA_LOADED = False
                    with mock.patch.object(headless_resume, "_current_pt_day", return_value="2026-12-17"), mock.patch.object(
                        headless_resume.time, "time", return_value=1000.0
                    ):
                        headless_resume._mark_aistudio_account_exhausted_today("acct-3")
                        self.assertTrue((cfg_dir / "aistudio_quota_exhausted.json").is_file())
                        # Simulate server hot-restart clearing in-memory quota state within 1h cooldown
                        headless_resume._AISTUDIO_QUOTA_EXHAUSTED.clear()
                        headless_resume._AISTUDIO_QUOTA_LOADED = False
                    with mock.patch.object(headless_resume, "_current_pt_day", return_value="2026-12-17"), mock.patch.object(
                        headless_resume.time, "time", return_value=2000.0
                    ):
                        self.assertTrue(headless_resume._is_aistudio_account_exhausted_today("acct-3"))
                    # After 1h cooldown on the same PT day, acct-3 automatically unlocks
                    with mock.patch.object(headless_resume, "_current_pt_day", return_value="2026-12-17"), mock.patch.object(
                        headless_resume.time, "time", return_value=4700.0
                    ):
                        self.assertFalse(headless_resume._is_aistudio_account_exhausted_today("acct-3"))
                    # Activity hook receives live rotation events
                    headless_resume._emit_activity("delegate_aistudio_web", "acct-3", "测试打点")
                    self.assertEqual(hook_events, [("delegate_aistudio_web", "acct-3", "测试打点")])
            finally:
                headless_resume.set_activity_hook(None)

    def test_worker_uses_cdp_insert_text_and_run_text_fallback(self):
        src = (REPO_ROOT / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        self.assertIn("textarea[aria-label=\"Enter a prompt\"]", src)
        self.assertIn("await cdp.send('Input.insertText', { text: cleanPrompt }, insertTimeout);", src)
        self.assertIn("/^Run\\\\b/i.test(txt)", src)
        self.assertIn("ms-chat-turn[data-turn-role=\"Model\"]", src)
        self.assertNotIn("document.body?.innerText", src)

    def test_monitor_run_id_round_info_and_gemini_web_visibility(self):
        import argparse
        import asyncio
        import importlib.util
        import server
        from tests.test_v2_2_2_model_lock import _make_watcher_req

        self.assertEqual(
            headless_resume.format_delegate_mode_tag("visual-acceptance", "a1b2"),
            "[视觉验收 #a1b2] ",
        )
        self.assertEqual(
            headless_resume.format_delegate_mode_tag("verify-and-review"),
            "[代码审查] ",
        )

        # Verify delegate-to-gemini.py maps --thinking high/medium/low -> <base> 高/中/低 (default Pro, honoring MCP_HEADLESS_LOCK_MODEL)
        spec = importlib.util.spec_from_file_location("delegate_cli_v24", REPO_ROOT / "scripts" / "delegate-to-gemini.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(mod, "_parse_env_file_map", return_value={}):
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="high", model="")), "Pro 高")
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="medium", model="")), "Pro 中")
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="low", model="")), "Pro 低")
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="high", model="gemini-3.1-pro-preview")), "Pro 高")
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="high", model="gemini-3.1-flash-preview")), "Flash")
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="", model="")), "Pro")
        with mock.patch.dict(os.environ, {"MCP_HEADLESS_LOCK_MODEL": "CustomModel 高"}, clear=False):
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="high", model="gemini-3.1-pro-preview")), "CustomModel 高")
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="medium", model="")), "CustomModel 中")
        with mock.patch.dict(os.environ, {"MCP_HEADLESS_LOCK_MODEL": "off"}, clear=False):
            self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="high", model="")), "off")
        self.assertEqual(headless_resume._aistudio_model_quota_key("Pro"), "")
        self.assertEqual(headless_resume._aistudio_model_quota_key("Pro 高"), "")
        self.assertNotEqual(
            headless_resume._aistudio_model_quota_key("gemini-4-pro-preview"),
            headless_resume._aistudio_model_quota_key("gemini-3.1-pro-preview"),
        )

        # Verify /activity/delegate/aistudio-web/followup logs mode #run_id + round_info
        recorded: list[tuple[str, str, dict]] = []

        def _cap_record(action, target, summary, **kwargs):
            recorded.append((action, summary, kwargs))

        req_fu = _make_watcher_req(
            "/activity/delegate/aistudio-web/followup",
            {
                "session_id": "s-test-1",
                "mode": "verify-and-review",
                "run_id": "c3d4",
                "round_info": "第 2/8 轮 · search:Timeline",
                "prompt": "next check",
            },
        )
        with mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
            server, "_is_delegate_authorized", return_value=True
        ), mock.patch.object(
            server, "aistudio_followup", return_value={"ok": True, "reason": "completed"}
        ), mock.patch.object(server, "record_activity", side_effect=_cap_record):
            resp = asyncio.run(server.activity_delegate_aistudio_followup(req_fu))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(any("[代码审查 #c3d4]" in s and "第 2/8 轮 · search:Timeline" in s for _, s, _ in recorded))

        # A distinct dirty project must not leak its Gate to a clean delegated project.
        from orchestrator import guard as orch_guard

        with tempfile.TemporaryDirectory() as td:
            proj_a = Path(td) / "monitor_dirty_project"
            proj_b = Path(td) / "monitor_review_project"
            (proj_a / ".git").mkdir(parents=True)
            (proj_b / ".git").mkdir(parents=True)
            sid = "default"
            gsid_a = server._scope_sid_for_path(sid, proj_a, remember=False)
            gsid_b = server._scope_sid_for_path(sid, proj_b, remember=False)
            self.assertNotEqual(gsid_a, gsid_b)
            task_id = "dt-99aabb"
            fake_task = {
                "task_id": task_id,
                "mode": "visual-acceptance",
                "cwd": str(proj_b.resolve()),
                "prompt": "check ui",
                "attachments": [],
            }
            try:
                with mock.patch.dict(server._LAST_GATE_SCOPE_BY_SID, clear=True), mock.patch.dict(
                    server._DELEGATE_TASK_META,
                    {task_id: {
                        "mode": "visual-acceptance",
                        "run_id": "e5f6",
                        "project_hint": str(proj_b),
                    }},
                ), mock.patch.object(
                    server, "bus_get_task_gate_context", return_value=server._capture_delegate_task_gate(proj_b.resolve())
                ), mock.patch.object(
                    server, "bus_claim_pending_task", return_value=fake_task
                ), mock.patch.object(
                    server, "bus_format_task_for_agent", return_value="TASK"
                ), mock.patch.object(
                    server, "record_activity", side_effect=_cap_record
                ):
                    orch_guard.record_file_mutated(gsid_a, [proj_a / "dirty.py"])
                    server._remember_gate_scope(sid, gsid_a)
                    self.assertIn("monitor_dirty_project", orch_guard.format_heartbeat(gsid_a))
                    self.assertEqual(orch_guard.format_heartbeat(gsid_b), "")
                    recorded.clear()
                    out_txt = server._get_pending_task_impl(task_id=task_id)
                    self.assertEqual(out_txt, "TASK")
                    self.assertEqual(recorded[0][0], "get_pending_task")
                    self.assertEqual(recorded[0][2].get("category"), "mutation")
                    self.assertIn("[视觉验收 #e5f6]", recorded[0][1])
            finally:
                orch_guard.reset_session(gsid_a)
                orch_guard.reset_session(gsid_b)

    def test_gemini_web_claim_and_report_gate_use_task_scope(self):
        import server
        from orchestrator import guard as orch_guard

        # Positive and negative controls for exactly the same task/cwd:
        # a dirty unrelated project must not leak; a dirty task project must remain visible.
        with tempfile.TemporaryDirectory() as td:
            proj_a = Path(td) / "other_gate_project"
            proj_b = Path(td) / "task_gate_project"
            (proj_a / ".git").mkdir(parents=True)
            (proj_b / ".git").mkdir(parents=True)
            sid = "default"
            gsid_a = server._scope_sid_for_path(sid, proj_a, remember=False)
            gsid_b = server._scope_sid_for_path(sid, proj_b, remember=False)
            self.assertNotEqual(gsid_a, gsid_b)
            fake_task = {
                "task_id": "dt-scope-control",
                "mode": "verify-and-review",
                "cwd": str(proj_b.resolve()),
                "state": "passed",
                "report_bytes": 31,
            }
            try:
                with mock.patch.dict(server._LAST_GATE_SCOPE_BY_SID, clear=True), mock.patch.object(
                    server, "bus_get_task_gate_context", return_value=server._capture_delegate_task_gate(proj_b.resolve())
                ), mock.patch.object(
                    server, "bus_claim_pending_task", return_value=fake_task
                ), mock.patch.object(
                    server, "bus_format_task_for_agent", return_value="TASK"
                ), mock.patch.object(
                    server, "bus_report_task_done", return_value=fake_task
                ), mock.patch.object(server, "record_activity"):
                    orch_guard.record_file_mutated(gsid_a, [proj_a / "dirty.py"])
                    server._remember_gate_scope(sid, gsid_a)
                    self.assertIn("other_gate_project", orch_guard.format_heartbeat(gsid_a))
                    for changed in (False, True):
                        if changed:
                            orch_guard.record_file_mutated(gsid_b, [proj_b / "dirty.py", proj_b / "other.py"])
                        with self.subTest(changed=changed):
                            claimed = server._get_pending_task_impl(task_id=fake_task["task_id"])
                            reported = server._report_task_done_impl(
                                task_id=fake_task["task_id"], status="passed", summary="done",
                            )
                            self.assertIn("TASK", claimed)
                            self.assertIn("已成功回传委派任务", reported)
                            for operation, out in (("claim", claimed), ("report", reported)):
                                with self.subTest(operation=operation):
                                    self.assertNotIn("other_gate_project", out)
                                    if changed:
                                        self.assertIn("task_gate_project", out)
                                        self.assertIn("已改 2 代码文件", out)
                                    else:
                                        self.assertNotIn("[Gate:", out)
                            # Claim/report are read/notification paths; don't move the user's last project focus.
                            self.assertEqual(server._get_last_gate_sid(sid), gsid_a)
                    # Scope validation succeeded, then the final key generator
                    # unexpectedly resolved to a different canonical project.
                    with mock.patch.object(server, "make_project_session_id", return_value=gsid_a):
                        claimed = server._get_pending_task_impl(task_id=fake_task["task_id"])
                        reported = server._report_task_done_impl(
                            task_id=fake_task["task_id"], status="passed", summary="done",
                        )
                    self.assertIn("TASK", claimed)
                    self.assertIn("已成功回传委派任务", reported)
                    for operation, out in (("claim", claimed), ("report", reported)):
                        with self.subTest(operation=operation, changed_key=True):
                            self.assertNotIn("[Gate:", out)
            finally:
                orch_guard.reset_session(gsid_a)
                orch_guard.reset_session(gsid_b)


    def test_gemini_web_task_success_survives_unavailable_cwd(self):
        import server
        from orchestrator import guard as orch_guard

        # A task's canonical directory may disappear or be replaced after
        # dispatch, including a symlink that now points to a dirty other project.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            parent = root / "dirty_parent"
            (parent / ".git").mkdir(parents=True)
            other = root / "dirty_other"
            (other / ".git").mkdir(parents=True)
            sid = "default"
            gsid_parent = server._scope_sid_for_path(sid, parent, remember=False)
            gsid_other = server._scope_sid_for_path(sid, other, remember=False)
            self.assertNotEqual(gsid_parent, gsid_other)
            missing = parent / "removed_task"
            retargeted = parent / "retargeted_task"
            loop = parent / "loop_task"
            live = parent / "live_task"
            contexts = {}
            for path in (missing, retargeted, loop, live):
                path.mkdir()
                contexts[str(path)] = server._capture_delegate_task_gate(path)
                self.assertIsNotNone(contexts[str(path)])
            missing.rmdir()
            retargeted.rmdir()
            retargeted.symlink_to(other, target_is_directory=True)
            loop.rmdir()
            loop.symlink_to(loop, target_is_directory=True)
            fake_task = {
                "task_id": "dt-unavailable-cwd",
                "mode": "verify-and-review",
                "state": "passed",
                "report_bytes": 31,
            }
            try:
                with mock.patch.dict(server._LAST_GATE_SCOPE_BY_SID, clear=True), mock.patch.object(
                    server, "bus_get_task_gate_context", side_effect=lambda _: contexts[fake_task["cwd"]]
                ), mock.patch.object(
                    server, "bus_claim_pending_task", side_effect=lambda **_: dict(fake_task)
                ), mock.patch.object(
                    server, "bus_format_task_for_agent", return_value="TASK"
                ), mock.patch.object(
                    server, "bus_report_task_done", side_effect=lambda **_: dict(fake_task)
                ), mock.patch.object(
                    server, "record_activity"
                ), mock.patch.object(
                    server, "consume_steering_notes", return_value="SESSION-NOTICE"
                ) as notify:
                    orch_guard.record_file_mutated(gsid_parent, [parent / "dirty.py"])
                    orch_guard.record_file_mutated(gsid_other, [other / "dirty.py"])
                    server._remember_gate_scope(sid, gsid_other)
                    for case, cwd in (("removed", missing), ("retargeted", retargeted),
                                      ("symlink_loop", loop), ("scope_error", live)):
                        fake_task["cwd"] = str(cwd)  # canonical spelling before dispatch
                        resolver = server._resolve_project_scope
                        with mock.patch.object(
                            server, "_resolve_project_scope",
                            side_effect=RuntimeError("fixture resolve failed") if case == "scope_error" else resolver,
                        ):
                            for operation in ("claim", "report"):
                                with self.subTest(case=case, operation=operation):
                                    before = notify.call_count
                                    if operation == "claim":
                                        out = server._get_pending_task_impl(task_id=fake_task["task_id"])
                                        self.assertIn("TASK", out)
                                    else:
                                        out = server._report_task_done_impl(
                                            task_id=fake_task["task_id"], status="passed", summary="done",
                                        )
                                        self.assertIn("已成功回传委派任务", out)
                                    self.assertNotIn("[Gate:", out)
                                    self.assertIn("SESSION-NOTICE", out)
                                    self.assertEqual(notify.call_count, before + 1)
                                    self.assertEqual(server._get_last_gate_sid(sid), gsid_other)
            finally:
                orch_guard.reset_session(gsid_parent)
                orch_guard.reset_session(gsid_other)


    def test_gemini_web_task_scope_identity_is_frozen_at_registration(self):
        import server
        import task_bus
        from orchestrator import guard as orch_guard
        from tests.test_v2_2_2_model_lock import _make_watcher_req

        # This uses the real local task registry/claim/report, with real fake
        # directories and no CDP dispatch, remote HTTP, or external model.
        task_bus.clear_all_tasks_for_testing()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            dirty_a = root / "unrelated_project"
            (dirty_a / ".git").mkdir(parents=True)
            sid = "default"
            gate_a = server._scope_sid_for_path(sid, dirty_a, remember=False)
            activated = {gate_a}
            try:
                with mock.patch.dict(server._LAST_GATE_SCOPE_BY_SID, clear=True), mock.patch.dict(
                    server._DELEGATE_TASK_META, clear=True
                ), mock.patch.object(server, "ENABLE_DELEGATE", True), mock.patch.object(
                    server, "_is_delegate_authorized", return_value=True
                ), mock.patch.object(server, "record_activity"), mock.patch.object(
                    server, "dispatch_delegate_task"
                ) as no_dispatch:
                    orch_guard.record_file_mutated(gate_a, [dirty_a / "dirty.py"])
                    server._remember_gate_scope(sid, gate_a)
                    for case in ("stable", "cwd_rebuilt", "root_rebuilt", "scope_changed", "legacy_no_context"):
                        project = root / f"project_{case}"
                        (project / ".git").mkdir(parents=True)
                        cwd = project / "source"
                        cwd.mkdir()
                        gate = server._scope_sid_for_path(sid, cwd, remember=False)
                        activated.add(gate)
                        self.assertNotEqual(gate, gate_a)
                        orch_guard.record_file_mutated(gate, [project / "dirty.py"])
                        if case == "legacy_no_context":
                            created = task_bus.create_task(mode="review", prompt="offline fixture", cwd=str(cwd))
                        else:
                            req = _make_watcher_req("/activity/delegate/tasks", {
                                "mode": "review", "prompt": "offline fixture", "cwd": str(cwd),
                                "dispatch": False,
                            })
                            resp = asyncio.run(server.activity_delegate_create_task(req))
                            self.assertEqual(resp.status_code, 201)
                            created = json.loads(resp.body)["task"]
                        # Public protocol remains unchanged; internal identity is not exposed.
                        self.assertNotIn("gate_context", created)
                        tid = created["task_id"]
                        old_cwd_ino = cwd.stat().st_ino
                        old_root_ino = project.stat().st_ino
                        if case == "cwd_rebuilt":
                            cwd.rename(project / "old_source")
                            cwd.mkdir()
                            self.assertNotEqual(cwd.stat().st_ino, old_cwd_ino)
                        elif case == "root_rebuilt":
                            moved = root / "previous_project_root"
                            project.rename(moved)
                            (project / ".git").mkdir(parents=True)
                            (moved / "source").rename(cwd)
                            self.assertEqual(cwd.stat().st_ino, old_cwd_ino)
                            self.assertNotEqual(project.stat().st_ino, old_root_ino)
                        elif case == "scope_changed":
                            (project / ".git").rmdir()
                            (cwd / ".git").mkdir()
                            changed_gate = server._scope_sid_for_path(sid, cwd, remember=False)
                            self.assertNotEqual(changed_gate, gate)
                            activated.add(changed_gate)
                            orch_guard.record_file_mutated(changed_gate, [cwd / "new_gate.py"])
                        claimed = server._get_pending_task_impl(task_id=tid)
                        self.assertEqual(task_bus.get_task(tid)["state"], "running")
                        reported = server._report_task_done_impl(task_id=tid, status="passed", summary="done")
                        self.assertEqual(task_bus.get_task(tid)["state"], "passed")
                        for operation, out in (("claim", claimed), ("report", reported)):
                            with self.subTest(case=case, operation=operation):
                                self.assertNotIn("unrelated_project", out)
                                if case == "stable":
                                    self.assertIn("project_stable", out)
                                    self.assertIn("[Gate:", out)
                                else:
                                    self.assertNotIn("[Gate:", out)
                        self.assertEqual(server._get_last_gate_sid(sid), gate_a)
                    no_dispatch.assert_not_called()
            finally:
                for gate in activated:
                    orch_guard.reset_session(gate)
                task_bus.clear_all_tasks_for_testing()


    def test_ask_local_ai_and_local_subagent_respect_env_default_model(self):
        import inspect
        import server

        sig = inspect.signature(server.ask_local_ai)
        self.assertEqual(sig.parameters["model"].default, "")

        # Built-in headless AI Studio Web honors AI_STUDIO_MODEL (including display names with spaces)
        # without being overridden by a stale hardcoded default or REST alias mapping.
        with mock.patch.dict(
            os.environ,
            {"AI_STUDIO_MODEL": "Pro", "GEMINI_MODEL": "fallback-model"},
            clear=False,
        ), mock.patch.object(
            headless_resume,
            "run_aistudio_web_task",
            return_value={"ok": True, "text": "Env Model OK", "account_id": "acct-3"},
        ) as m_web:
            os.environ.pop("LOCAL_MCP_EXTERNAL_AI_CMD", None)
            out = asyncio.run(
                local_subagent.run_parallel_web_subagents(
                    [{"id": "t1", "prompt": "Review diff"}],
                    backend="aistudio_web",
                )
            )
        self.assertEqual(out["succeeded"], 1)
        self.assertEqual(m_web.call_args.kwargs["model"], "Pro")
        self.assertEqual(m_web.call_args.kwargs["thinking"], "high")

        with mock.patch.dict(
            os.environ,
            {"AI_STUDIO_MODEL": "Custom Model Pro"},
            clear=False,
        ), mock.patch.object(
            headless_resume,
            "run_aistudio_web_task",
            return_value={"ok": True, "text": "Display Name OK", "account_id": "acct-1"},
        ) as m_web_space:
            os.environ.pop("LOCAL_MCP_EXTERNAL_AI_CMD", None)
            out2 = asyncio.run(
                local_subagent.run_parallel_web_subagents(
                    [{"id": "t1", "prompt": "Review diff"}],
                    backend="aistudio_web",
                    model="default",
                )
            )
        self.assertEqual(out2["succeeded"], 1)
        self.assertEqual(m_web_space.call_args.kwargs["model"], "Custom Model Pro")

        # Falls back to GEMINI_MODEL when AI_STUDIO_MODEL is unset, then DEFAULT_MODEL when both are unset
        with mock.patch.dict(os.environ, {"AI_STUDIO_MODEL": "", "GEMINI_MODEL": "gemini-3.1-pro-preview"}, clear=False):
            m_env, lvl = local_subagent._resolve_model_and_thinking("", "HIGH")
            self.assertEqual((m_env, lvl), ("gemini-3.1-pro-preview", "HIGH"))

        with mock.patch.dict(os.environ, {"AI_STUDIO_MODEL": "", "GEMINI_MODEL": ""}, clear=False):
            m_def, lvl = local_subagent._resolve_model_and_thinking("", "HIGH")
            self.assertEqual((m_def, lvl), (local_subagent.DEFAULT_MODEL, "HIGH"))

        # Literal "default" in env is skipped rather than passed through verbatim
        with mock.patch.dict(os.environ, {"AI_STUDIO_MODEL": "default", "GEMINI_MODEL": ""}, clear=False):
            m_w, _ = local_subagent._resolve_model_and_thinking("", "HIGH")
            self.assertEqual(m_w, local_subagent.DEFAULT_MODEL)

        # _WEB_MODEL_NAME_RE rejects trailing/embedded newlines; REST API backends ("api"/"rest") are removed and rejected
        with self.assertRaises(ValueError):
            local_subagent._resolve_model_and_thinking("bad\nmodel", "HIGH")
        self.assertIsNone(local_subagent._WEB_MODEL_NAME_RE.fullmatch("Pro\n"))
        for banned_backend in ("api", "rest", "API"):
            with self.assertRaises(ValueError):
                local_subagent._resolve_backend(banned_backend)

        # Runtime execution of server.ask_local_ai: forwards model="" for web and rejects removed api/rest backends
        captured_perm: list[str] = []
        fake_report = {
            "backend": "aistudio_web",
            "account_id": "acct-3",
            "model": "AI Studio Web",
            "total": 1,
            "succeeded": 1,
            "failed": 0,
            "elapsed_seconds": 0.1,
            "results": [{"id": "ask-1", "role": "本地 AI 视觉/文件分析", "status": "ok", "elapsed_seconds": 0.1, "text": "OK"}],
        }

        def _cap_perm(tool, target, **_kw):
            captured_perm.append(target)
            return None

        with mock.patch.dict(
            os.environ,
            {"AI_STUDIO_MODEL": "Custom Model Pro", "GEMINI_MODEL": "gemini-3.1-pro-preview"},
            clear=False,
        ), mock.patch.object(server, "_check_permission", side_effect=_cap_perm), mock.patch.object(
            server, "record_activity"
        ), mock.patch.object(
            server, "run_parallel_web_subagents", new=mock.AsyncMock(return_value=fake_report)
        ) as m_run:
            asyncio.run(server.ask_local_ai(prompt="check ui"))
            self.assertEqual(m_run.call_args.kwargs["model"], "")
            self.assertIn("aistudio_web", captured_perm[-1])

        with mock.patch.object(server, "_check_permission", side_effect=_cap_perm), mock.patch.object(
            server, "record_activity"
        ):
            err_msg = asyncio.run(server.ask_local_ai(prompt="check api", backend="api"))
            self.assertIn("错误：", err_msg)
            self.assertIn("REST API", err_msg)
            err_msg2 = asyncio.run(server.ask_local_ai(prompt="check rest", backend="rest"))
            self.assertIn("错误：", err_msg2)

    def test_accurate_retry_log_last_account_log_and_fail_fast_if_busy(self):
        emitted: list[str] = []
        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-1,acct-3,acct-2"}, clear=False), \
             mock.patch.object(headless_resume, "_current_pt_day", return_value="2026-12-19"), \
             mock.patch.object(headless_resume, "_aistudio_account_quota_hold", side_effect=lambda acct, *_a: {"quota_kind": "daily"} if acct in ("acct-1", "acct-3") else None), \
             mock.patch.object(
                 headless_resume,
                 "_run_aistudio_web_single",
                 return_value={"ok": False, "reason": "account_busy", "account_id": "acct-2", "error": "busy", "submission_state": "not_sent"},
             ), mock.patch.object(
                 headless_resume,
                 "_emit_activity",
                 side_effect=lambda _t, _tg, summary, **_kw: emitted.append(summary),
             ):
            res = headless_resume.run_aistudio_web_task(prompt_text="review", timeout_seconds=180.0, model="Pro")
        self.assertFalse(res["ok"])
        joined = "\n".join(emitted)
        self.assertNotIn("各号均遇浏览器偶发故障", joined)
        self.assertIn("acct-2:account_busy", joined)
        self.assertIn("配额冷却跳过 2 个号", joined)
        self.assertIn("本轮已无其他可切账号", joined)

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-1,acct-2"}, clear=False), \
             mock.patch.object(headless_resume, "_aistudio_account_quota_hold", side_effect=lambda acct, *_a: {"quota_kind": "daily"} if acct == "acct-1" else None), \
             mock.patch.object(headless_resume, "_run_aistudio_web_single") as m_single:
            headless_resume._aistudio_busy_add("acct-2", 1)
            try:
                res_ff = headless_resume.run_aistudio_web_task(
                    prompt_text="redteam", timeout_seconds=55.0, model="Pro", fail_fast_if_busy=True
                )
            finally:
                headless_resume._aistudio_busy_add("acct-2", -1)
        self.assertFalse(res_ff["ok"])
        self.assertEqual(res_ff["reason"], "account_busy")
        self.assertEqual(m_single.call_count, 0)

    def test_short_fail_fast_budget_and_cooled_tail_do_not_starve_attempt_timeout(self) -> None:
        # 1. fail_fast_if_busy with 85s total budget gives the first healthy account full budget (no 0.75 chop to ~63s/41s)
        seen_timeouts: list[float] = []

        def fake_single(**kw):
            seen_timeouts.append(float(kw["timeout_seconds"]))
            return {"ok": True, "text": '{"verdict":"pass"}', "account_id": kw["acct"]}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-2"}, clear=False), \
             mock.patch.object(headless_resume, "_aistudio_account_quota_hold", return_value=None), \
             mock.patch.object(headless_resume, "_run_aistudio_web_single", side_effect=fake_single), \
             mock.patch.object(headless_resume, "_emit_activity"):
            res = headless_resume.run_aistudio_web_task(
                prompt_text="redteam", timeout_seconds=85.0, model="Pro", fail_fast_if_busy=True
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen_timeouts), 1)
        self.assertGreaterEqual(seen_timeouts[0], 83.0)

        # 2. Regular rotation where remaining tail account is quota-cooled gives the only usable account full budget
        seen_timeouts.clear()
        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-2,acct-1"}, clear=False), \
             mock.patch.object(
                 headless_resume,
                 "_aistudio_account_quota_hold",
                 side_effect=lambda acct, *_a: {"quota_kind": "daily"} if acct == "acct-1" else None,
             ), \
             mock.patch.object(headless_resume, "_run_aistudio_web_single", side_effect=fake_single), \
             mock.patch.object(headless_resume, "_emit_activity"):
            res2 = headless_resume.run_aistudio_web_task(
                prompt_text="review", timeout_seconds=120.0, model="Pro", fail_fast_if_busy=False
            )
        self.assertTrue(res2["ok"])
        self.assertEqual(len(seen_timeouts), 1)
        self.assertGreaterEqual(seen_timeouts[0], 118.0)


if __name__ == "__main__":
    unittest.main()
