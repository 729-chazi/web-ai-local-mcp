"""Offline regression coverage for caller-supplied cap and local review policy."""
import argparse
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent


class TestDelegateRoundPolicy(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("delegate_round_policy", ROOT / "scripts/delegate-to-gemini.py")
        self.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cli)
        # Fake model text must not be written into the real raw-debug directory.
        parse_json = self.cli._extract_json_object_from_text
        self.cli._extract_json_object_from_text = lambda raw_text, *, save_debug=True: parse_json(raw_text, save_debug=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.policy = self.root / "manual.json"
        self.audit = self.root / "audit.jsonl"
        self.policy_patch = patch.object(self.cli, "_round_policy_path", return_value=self.policy)
        self.policy_patch.start()
        self.addCleanup(self.policy_patch.stop)
        self.audit_patch = patch.object(self.cli, "_round_audit_path", return_value=self.audit)
        self.audit_patch.start()
        self.addCleanup(self.audit_patch.stop)
        for i in range(1, 10):
            (self.root / f"proof{i}.py").write_text(f"evidence_{i} = {i}\n", encoding="utf-8")
        self.args = self.cli.build_parser().parse_args(["--mode", "review", "--explore-rounds", "6", "--timeout", "600", "--no-rules"])

    def _fake(self, count, calls):
        def ask(n):
            return json.dumps({"requests": [{"tool": "read", "path": f"proof{n}.py"}]})
        n = 0
        def fake(opener, method, url, origin, payload, timeout, secret):
            nonlocal n
            route = url.rsplit("/", 1)[-1]
            calls.append((route, payload))
            if route == "aistudio-web":
                return 200, {"ok": True, "session_id": "fake", "text": ask(1)}
            if route == "close":
                return 200, {"ok": True}
            n += 1
            if n == count:
                return 200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "offline fixture"})}
            return 200, {"ok": True, "text": ask(n + 1)}
        return fake

    def _run(self, count, fn=None):
        calls = []
        with patch.object(self.cli, "_http_json", side_effect=self._fake(count, calls)):
            code, output = (fn or self.cli._run_aistudio_web)(
                args=self.args, prompt_text="SECRET_MARKER_FAKE_TEXT", cwd=self.root,
                validated_attachments=[], context_files=[], model="fake", http_opener=None,
                secret="", extra_secrets=[], run_id="abc1")
        return code, output, calls

    def test_legacy_six_cannot_end_a_nine_round_review(self):
        code, out, calls = self._run(9)
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertEqual(out["explore_rounds"], {"used": 9, "planned": None, "max": None})
        self.assertEqual(out["explore_policy"]["requested"], 6)
        self.assertIsNone(out["explore_policy"]["effective"])
        self.assertTrue(out["explore_policy"]["requested_ignored"])
        self.assertEqual(out["explore_policy"]["stop_reason"], "final_report")
        self.assertEqual(len([x for x in calls if x[0] == "followup"]), 9)
        self.assertTrue(all("/6" not in p.get("round_info", "") for _, p in calls))
        self.assertIn("no fixed total number of lookup rounds", calls[0][1]["prompt"])

    def test_ordinary_zero_and_positive_flags_do_not_disable_review(self):
        for limit in (0, 1, 2, 6, 8, 99):
            args = self.cli.build_parser().parse_args(["--mode", "review", "--explore-rounds", str(limit)])
            self.assertIsNone(self.cli._explore_round_limit(args))

    def test_manual_policy_separate_from_cli_cap(self):
        self.policy.write_text('{"round_limit": 3}', encoding="utf-8")
        self.policy.chmod(0o600)
        with patch.object(self.cli, "_round_policy_path", return_value=self.policy):
            code, out, calls = self._run(3)
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertEqual(out["explore_rounds"]["max"], 3)
        self.assertEqual(out["explore_policy"]["source"], "manual_config")
        self.assertEqual(out["explore_policy"]["requested"], 6)
        self.assertEqual(out["explore_policy"]["stop_reason"], "final_report_at_manual_limit")

    def test_audit_keeps_numeric_policy_and_stop_without_prompts(self):
        with patch.object(self.cli, "_round_policy_path", return_value=self.policy), patch.object(
            self.cli, "_round_audit_path", return_value=self.audit
        ):
            code, out, _ = self._run(9, self.cli._run_aistudio_attempt)
        self.assertEqual(code, self.cli.EXIT_PASSED)
        text = self.audit.read_text(encoding="utf-8")
        records = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([r["event"] for r in records], ["start", "finish"])
        self.assertEqual(records[-1]["requested"], 6)
        self.assertIsNone(records[-1]["effective"])
        self.assertEqual(records[-1]["rounds_used"], 9)
        self.assertEqual(records[-1]["stop_reason"], "final_report")
        self.assertNotIn("SECRET_MARKER_FAKE_TEXT", text)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn("proof1.py", text)

    def test_malformed_manual_policy_does_not_start_remote_review(self):
        self.policy.write_text('{"round_limit": true}', encoding="utf-8")
        self.policy.chmod(0o600)
        with patch.object(self.cli, "_round_policy_path", return_value=self.policy):
            with patch.object(self.cli, "_http_json") as http:
                with self.assertRaises(self.cli.AiStudioFallbackError) as error:
                    self.cli._run_aistudio_web(
                        args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                        context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
                    )
        self.assertEqual(error.exception.reason, "delegate_round_policy_invalid")
        http.assert_not_called()

    def test_manual_zero_preserves_single_shot_only_when_configured(self):
        self.policy.write_text('{"round_limit": 0}', encoding="utf-8")
        self.policy.chmod(0o600)
        def fake(opener, method, url, origin, payload, timeout, secret):
            self.assertTrue(url.endswith("/aistudio-web"))
            self.assertFalse(payload["keep_session"])
            return 200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "single shot ok"})}
        with patch.object(self.cli, "_http_json", side_effect=fake):
            code, out = self.cli._run_aistudio_web(
                args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertNotIn("explore_rounds", out)
        self.assertEqual(out["explore_policy"]["effective"], 0)
        self.assertEqual(out["explore_policy"]["stop_reason"], "single_shot_final")

    def test_internal_json_retry_stays_single_shot_without_forging_request(self):
        self.args._json_only_retry = True
        code_policy = self.cli._resolve_explore_policy(self.args)
        self.assertEqual(code_policy, {"requested": 6, "effective": 0,
                                      "source": "internal_json_retry", "requested_ignored": True})

    def test_progress_stop_still_audits_incomplete(self):
        req = json.dumps({"requests": [{"tool": "read", "path": "proof1.py"}]})
        n = 0
        def fake(opener, method, url, origin, payload, timeout, secret):
            nonlocal n
            route = url.rsplit("/", 1)[-1]
            if route == "aistudio-web":
                return 200, {"ok": True, "session_id": "fake", "text": req}
            if route == "close":
                return 200, {"ok": True}
            n += 1
            return 200, {"ok": True, "text": req if n < 3 else json.dumps({"status": "passed"})}
        with patch.object(self.cli, "_http_json", side_effect=fake), patch.object(
            self.cli, "_round_audit_path", return_value=self.audit
        ):
            code, out = self.cli._run_aistudio_attempt(
                args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
                run_id="abc2",
            )
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertFalse(out["review_complete"])
        self.assertEqual(out["explore_policy"]["stop_reason"], "no_progress")
        self.assertEqual(json.loads(self.audit.read_text().splitlines()[-1])["stop_reason"], "no_progress")
        self.assertEqual(n, 3)

    def test_policy_error_in_auto_does_not_fall_back_to_another_provider(self):
        import io
        self.policy.write_text('{"round_limit": 99}', encoding="utf-8")
        self.policy.chmod(0o600)
        stdout = io.StringIO()
        with patch.object(self.cli, "_round_audit_path", return_value=self.audit), patch.object(
            self.cli, "_post_aistudio"
        ) as web, patch.object(self.cli, "_run_gemini_web") as other, patch.object(
            self.cli, "_delegate_fallback_setting", return_value="any"
        ), patch("sys.stdout", stdout):
            code = self.cli.main(["--backend", "auto", "--mode", "review", "--cwd", str(self.root),
                                  "--prompt", "offline", "--no-rules", "--no-detach"])
        self.assertEqual(code, self.cli.EXIT_ERROR)
        self.assertEqual(json.loads(stdout.getvalue())["error"], "delegate_round_policy_invalid")
        web.assert_not_called()
        other.assert_not_called()

    def test_model_reported_unchecked_never_becomes_passed(self):
        def fake(*args, **kwargs):
            return 200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "partial review", "unchecked": ["Real-device interaction"]})}
        with patch.object(self.cli, "_http_json", side_effect=fake):
            code, out = self.cli._run_aistudio_web(
                args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertFalse(out["review_complete"])
        self.assertEqual(out["unchecked"], ["Real-device interaction"])
        self.assertEqual(out["explore_policy"]["stop_reason"], "model_reported_unchecked")

    def test_after_reading_evidence_bad_format_cannot_reopen_initial_review(self):
        import io
        sent = []
        def fake(opener, method, url, origin, payload, timeout, secret):
            route = url.rsplit("/", 1)[-1]
            sent.append(route)
            if route == "aistudio-web":
                if sent.count(route) > 1:
                    return 200, {"ok": True, "text": '{"status":"passed"}'}
                return 200, {"ok": True, "session_id": "fake", "text": '{"requests":[{"tool":"read","path":"proof1.py"}]}'}
            if route == "followup":
                return 200, {"ok": True, "text": "I could not produce a valid report."}
            return 200, {"ok": True}
        stdout = io.StringIO()
        with patch.object(self.cli, "_http_json", side_effect=fake), patch.object(
            self.cli, "_round_audit_path", return_value=self.audit
        ), patch("sys.stdout", stdout):
            code = self.cli.main(["--backend", "aistudio-web", "--mode", "review", "--cwd", str(self.root),
                                  "--prompt", "offline", "--no-rules", "--no-detach"])
        out = json.loads(stdout.getvalue())
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertFalse(out["review_complete"])
        self.assertEqual(out["explore_policy"]["stop_reason"], "invalid_final")
        self.assertEqual(sent, ["aistudio-web", "followup", "close"])

    def test_first_bad_format_retry_uses_original_remaining_budget(self):
        import io
        now = [100.0]
        sent = []
        def fake(opener, method, url, origin, payload, timeout, secret):
            route = url.rsplit("/", 1)[-1]
            sent.append((route, payload, now[0] + timeout))
            if len(sent) == 1:
                now[0] = 140.0
                return 200, {"ok": True, "text": "Not JSON yet"}
            return 200, {"ok": True, "text": '{"status":"passed","summary":"format retry ok"}'}
        stdout = io.StringIO()
        with patch.object(self.cli, "_http_json", side_effect=fake), patch.object(
            self.cli, "_round_audit_path", return_value=self.audit
        ), patch.object(self.cli.time, "monotonic", side_effect=lambda: now[0]), patch("sys.stdout", stdout):
            code = self.cli.main(["--backend", "aistudio-web", "--mode", "review", "--cwd", str(self.root),
                                  "--prompt", "offline", "--timeout", "60", "--no-rules", "--no-detach"])
        out = json.loads(stdout.getvalue())
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0][1]["run_id"], sent[1][1]["run_id"])
        self.assertTrue(sent[1][1]["keep_session"])
        self.assertIn("requests", sent[1][1]["prompt"])
        self.assertLessEqual(sent[1][2], 160.0)
        self.assertEqual(out["explore_policy"]["stop_reason"], "format_retry_final")
        self.assertIsNone(out["explore_policy"]["format_retry_effective"])

    def test_timeout_rejects_nonfinite_and_nonpositive_before_remote_call(self):
        import io
        for value in ("inf", "-inf", "nan", "0", "-1"):
            with self.subTest(value=value), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.cli.build_parser().parse_args(["--timeout", value])
        self.assertEqual(self.cli.build_parser().parse_args(["--timeout", "60"]).timeout, 60)

    def test_duplicate_manual_keys_rejected(self):
        self.policy.write_text('{"round_limit": 1, "round_limit": null}', encoding="utf-8")
        self.policy.chmod(0o600)
        with self.assertRaises(self.cli.AiStudioFallbackError) as error:
            self.cli._resolve_explore_policy(self.args)
        self.assertEqual(error.exception.reason, "delegate_round_policy_invalid")

    def test_audit_unknown_provider_reason_is_not_logged(self):
        with patch.object(self.cli, "_round_audit_path", return_value=self.audit), patch.object(
            self.cli, "_run_aistudio_web", side_effect=self.cli.AiStudioFallbackError("private_provider_reason", "unrelated")
        ):
            with self.assertRaises(self.cli.AiStudioFallbackError):
                self.cli._run_aistudio_attempt(args=self.args, run_id="abc3")
        text = self.audit.read_text()
        self.assertNotIn("private_provider_reason", text)
        self.assertEqual(json.loads(text.splitlines()[-1])["stop_reason"], "remote_error")

    def test_first_response_without_status_but_with_unchecked_is_not_retried_to_green(self):
        calls = []
        def fake(opener, method, url, origin, payload, timeout, secret):
            route = url.rsplit("/", 1)[-1]
            calls.append(route)
            if len(calls) == 1:
                return 200, {"ok": True, "text": '{"unchecked":["Original missing evidence"]}'}
            return 200, {"ok": True, "text": '{"status":"passed","unchecked":[]}'}
        with patch.object(self.cli, "_http_json", side_effect=fake):
            code, out = self.cli._run_aistudio_web(
                args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertFalse(out["review_complete"])
        self.assertIn("Original missing evidence", out["unchecked"])
        self.assertEqual(calls, ["aistudio-web"])

    def test_known_failed_lookup_cannot_be_overridden_by_empty_model_unchecked(self):
        calls = []
        def fake(opener, method, url, origin, payload, timeout, secret):
            route = url.rsplit("/", 1)[-1]
            calls.append(route)
            if route == "aistudio-web":
                return 200, {"ok": True, "session_id": "fake", "text": '{"requests":[{"tool":"read","path":"missing.py"}]}'}
            if route == "followup":
                return 200, {"ok": True, "text": '{"status":"passed","unchecked":[]}'}
            return 200, {"ok": True}
        with patch.object(self.cli, "_http_json", side_effect=fake):
            code, out = self.cli._run_aistudio_web(
                args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertFalse(out["review_complete"])
        self.assertTrue(any("missing.py" in item for item in out["unchecked"]))
        self.assertEqual(out["explore_policy"]["stop_reason"], "unfulfilled_evidence")

    def test_failed_lookup_followed_by_success_can_clear_unfulfilled(self):
        n=0
        request = '{"requests":[{"tool":"read","path":"missing.py"}]}'
        def fake(opener, method, url, origin, payload, timeout, secret):
            nonlocal n
            route = url.rsplit("/", 1)[-1]
            if route == "aistudio-web":
                return 200, {"ok": True, "session_id": "fake", "text": request}
            if route == "followup":
                n += 1
                if n == 1:
                    (self.root/"missing.py").write_text("verified = 1\n")
                    return 200, {"ok": True, "text": request}
                return 200, {"ok": True, "text": '{"status":"passed","summary":"verified missing.py","unchecked":[]}'}
            return 200, {"ok": True}
        with patch.object(self.cli, "_http_json", side_effect=fake):
            code, out = self.cli._run_aistudio_web(
                args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertNotIn("unchecked", out)

    def test_report_with_status_but_pending_requests_is_not_complete(self):
        def fake(*args, **kwargs):
            return 200, {"ok": True, "text": '{"status":"passed","requests":[{"tool":"read","path":"proof1.py"}]}'}
        with patch.object(self.cli, "_http_json", side_effect=fake):
            code, out = self.cli._run_aistudio_web(
                args=self.args, prompt_text="offline", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertFalse(out["review_complete"])
        self.assertTrue(any("proof1.py" in item for item in out["unchecked"]))

    def test_first_bad_format_retry_keeps_explore_tools_and_runs_followups(self):
        import io
        sent = []
        def fake(opener, method, url, origin, payload, timeout, secret):
            route = url.rsplit("/", 1)[-1]
            sent.append((route, payload))
            if route == "aistudio-web":
                if len(sent) == 1:
                    return 200, {"ok": True, "session_id": "s1", "text": "Not JSON yet"}
                return 200, {"ok": True, "session_id": "s2", "text": '{"requests":[{"tool":"read","path":"proof1.py"}]}'}
            if route == "close":
                return 200, {"ok": True}
            return 200, {"ok": True, "text": '{"status":"passed","summary":"checked proof1"}'}
        stdout = io.StringIO()
        with patch.object(self.cli, "_http_json", side_effect=fake), patch.object(
            self.cli, "_round_audit_path", return_value=self.audit
        ), patch("sys.stdout", stdout):
            code = self.cli.main(["--backend", "aistudio-web", "--mode", "review", "--cwd", str(self.root),
                                  "--prompt", "offline", "--no-rules", "--no-detach"])
        out = json.loads(stdout.getvalue())
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertEqual(out["explore_rounds"]["used"], 1)
        self.assertEqual(out["explore_policy"]["stop_reason"], "final_report")
        self.assertTrue(out["explore_policy"]["format_retry_used"])
        self.assertEqual(sent[1][0], "close")
        self.assertEqual(sent[1][1]["session_id"], "s1")
        self.assertEqual(sent[2][0], "aistudio-web")
        self.assertTrue(sent[2][1]["keep_session"])
        self.assertEqual(sent[3][0], "followup")
        self.assertEqual(sent[3][1]["session_id"], "s2")
        self.assertTrue(out.get("explored"))

    def test_git_diff_truncation_lists_omitted_files_and_prioritizes_small_code_files(self):
        import subprocess
        repo = self.root / "gitrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "A_Catalog.xcstrings").write_text("{}", encoding="utf-8")
        (repo / "M_Medium.swift").write_text("let m = 1\n", encoding="utf-8")
        (repo / "Z_Small.swift").write_text("let a = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        big_entries = ",\n".join(f'"{i}": "{("x" * 180)}"' for i in range(400))
        (repo / "A_Catalog.xcstrings").write_text("{\n" + big_entries + "\n}\n", encoding="utf-8")
        (repo / "M_Medium.swift").write_text("// " + ("m" * 190) + "\n", encoding="utf-8")
        (repo / "Z_Small.swift").write_text("let a = 2\n", encoding="utf-8")
        with patch.object(self.cli, "MAX_DIFF_CHARS", 400), patch.object(
            self.cli, "MAX_CHANGED_FILES_BUDGET_CHARS", 200
        ):
            ctx = self.cli._collect_git_and_file_context(repo, [], auto_context=False, extra_secrets=[])
        self.assertIn("#### Z_Small.swift", ctx)
        self.assertIn("#### M_Medium.swift", ctx)
        self.assertNotIn("#### A_Catalog.xcstrings", ctx)
        self.assertIn("A_Catalog.xcstrings (over the context budget; use read)", ctx)
        self.assertIn("use diff/read tool for incomplete or omitted files: A_Catalog.xcstrings, M_Medium.swift, Z_Small.swift", ctx)

    def test_design_system_tokens_allowed_while_secret_tokens_blocked(self):
        import sys
        spec = importlib.util.spec_from_file_location("task_bus_under_test", ROOT / "task_bus.py")
        tb = importlib.util.module_from_spec(spec)
        sys.modules["task_bus_under_test"] = tb
        spec.loader.exec_module(tb)
        for checker in (self.cli._is_sensitive_path_local, tb._is_sensitive_attachment_path):
            self.assertFalse(checker(self.root / "DesignSystem" / "Tokens.swift"))
            self.assertFalse(checker(self.root / "theme" / "tokens.json"))
            self.assertTrue(checker(self.root / "auth" / "tokens.json"))
            self.assertTrue(checker(self.root / "secrets" / "Tokens.swift"))
            self.assertTrue(checker(self.root / "api_token.swift"))
            self.assertTrue(checker(self.root / "token.txt"))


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


