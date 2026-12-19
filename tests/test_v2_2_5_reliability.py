import importlib.util
import os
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
            '"hooks/dev-guard.sh:10 on echo "${x:-"\'"}" ; echo "\'", the inner quote closes it",'
            '"hooks/dev-guard.sh:20 ignores quote (\'"\' or "\'") and "foo": "bar", for 100 items"'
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
        nav = src.index("url: 'https://aistudio.google.com/prompts/new_chat' }, 20000")
        window = src[nav - 200 : nav + 400]
        self.assertIn("try {", window)
        self.assertIn("reason: 'ui_not_ready'", window)
        self.assertIn("ui_not_ready", headless_resume._AISTUDIO_ROTATABLE_FAILURES)


if __name__ == "__main__":
    unittest.main()
