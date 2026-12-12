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
