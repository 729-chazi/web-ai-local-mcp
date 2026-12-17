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

    def tearDown(self):
        headless_resume.reset_aistudio_quota_state()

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
                return {"ok": False, "reason": "quota_exceeded", "error": "quota limit", "account_id": acct}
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
                return {"ok": False, "needs_human": True, "reason": "auth_required", "error": "not logged in", "account_id": acct}
            return {"ok": False, "reason": "run_not_started", "error": "did not start", "account_id": acct}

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
                return {"ok": False, "reason": "generation_failed", "error": "Failed to generate content", "account_id": acct}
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
                return {"ok": False, "reason": "permission_denied", "error": "permission denied", "account_id": acct}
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
        t_values = iter([1000.0, 1000.0, 1050.0])
        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}, clear=False), mock.patch.object(
            headless_resume.time, "monotonic", side_effect=lambda: next(t_values, 1050.0)
        ), mock.patch.object(
            headless_resume,
            "_run_aistudio_web_single",
            return_value={"ok": False, "reason": "timeout", "error": "timed out", "account_id": "acct-3"},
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

        # Verify delegate-to-gemini.py maps --thinking high -> Neon 高
        spec = importlib.util.spec_from_file_location("delegate_cli_v24", REPO_ROOT / "scripts" / "delegate-to-gemini.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="high", model="")), "Neon 高")
        self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="medium", model="")), "Neon 中")
        self.assertEqual(mod._gemini_web_lock_model_for_args(argparse.Namespace(thinking="low", model="")), "Neon 低")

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

        # Verify get_pending_task logs category='mutation' with mode + run_id
        recorded.clear()
        server._DELEGATE_TASK_META["dt-99aabb"] = {
            "mode": "visual-acceptance",
            "run_id": "e5f6",
            "project_hint": str(REPO_ROOT),
        }
        fake_task = {
            "task_id": "dt-99aabb",
            "mode": "visual-acceptance",
            "cwd": str(REPO_ROOT),
            "prompt": "check ui",
            "attachments": [],
        }
        with mock.patch.object(server, "bus_claim_pending_task", return_value=fake_task), mock.patch.object(
            server, "bus_format_task_for_agent", return_value="TASK"
        ), mock.patch.object(server, "record_activity", side_effect=_cap_record):
            out_txt = server._get_pending_task_impl(task_id="dt-99aabb")
        self.assertEqual(out_txt, "TASK")
        self.assertEqual(recorded[0][0], "get_pending_task")
        self.assertEqual(recorded[0][2].get("category"), "mutation")
        self.assertIn("[视觉验收 #e5f6]", recorded[0][1])


if __name__ == "__main__":
    unittest.main()
