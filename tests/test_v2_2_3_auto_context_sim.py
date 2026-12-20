import asyncio
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import server


def _load_delegate_cli():
    script_path = REPO_ROOT / "scripts" / "delegate-to-gemini.py"
    spec = importlib.util.spec_from_file_location("delegate_to_gemini_v223", str(script_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Fake model text must not be written into the real raw-debug directory.
    parse_json = mod._extract_json_object_from_text
    mod._extract_json_object_from_text = lambda raw_text, *, save_debug=True: parse_json(raw_text, save_debug=False)
    mod._read_manual_round_limit = lambda: None
    mod._append_round_audit = lambda *a, **k: None
    # 测试不读开发机 .env 里的全局规则文件（v2.4.1 起每次复审会带上）
    mod._configured_rule_files = lambda: []
    return mod


delegate_cli = _load_delegate_cli()


class _FakeRequest:
    def __init__(self, body_dict, headers=None, client_host="127.0.0.1"):
        self._body = body_dict
        self.headers = headers or {
            "content-type": "application/json",
            "origin": "http://127.0.0.1:8765",
            "sec-fetch-site": "same-origin",
        }
        self.client = types.SimpleNamespace(host=client_host)
        self.url = types.SimpleNamespace(path="/activity/delegate/aistudio-web")

    async def json(self):
        return self._body


class TestAutoContextDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_autocontext_test_")
        self.repo = Path(self.tmpdir.name)
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.repo), check=True)

        (self.repo / "src").mkdir()
        (self.repo / "src" / "billing_engine.py").write_text(
            "def calculate_invoice_total(items):\n    return sum(items)\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "checkout_service.py").write_text(
            "from billing_engine import calculate_invoice_total\n\n"
            "def process_checkout(cart):\n    return calculate_invoice_total(cart)\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "账单调用方.py").write_text(
            "from billing_engine import calculate_invoice_total\n"
            "def run_cn(x):\n    return calculate_invoice_total(x)\n",
            encoding="utf-8",
        )
        (self.repo / "package-lock.json").write_text(
            '{"name": "calculate_invoice_total"}\n',
            encoding="utf-8",
        )
        (self.repo / ".env.中文密钥").write_text(
            "KEY=calculate_invoice_total\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(self.repo), check=True)

        # Modify billing_engine.py
        (self.repo / "src" / "billing_engine.py").write_text(
            "def calculate_invoice_total(items, tax_rate=0.0):\n"
            "    return sum(items) * (1.0 + tax_rate)\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_extract_diff_symbols_finds_def_and_stem(self):
        diff = (
            "--- a/src/billing_engine.py\n"
            "+++ b/src/billing_engine.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-def calculate_invoice_total(items):\n"
            "+def calculate_invoice_total(items, tax_rate=0.0):\n"
        )
        syms = delegate_cli._extract_diff_symbols(diff, ["src/billing_engine.py"])
        self.assertIn("calculate_invoice_total", syms)
        self.assertIn("billing_engine", syms)

    def test_auto_context_discovers_ascii_and_non_ascii_callers_and_excludes_lock_and_secrets(self):
        ctx = delegate_cli._collect_git_and_file_context(
            self.repo,
            [],
            auto_context=True,
            max_auto_context=12,
        )
        self.assertIn("### Auto-Discovered Cross-File Callers & References", ctx)
        self.assertIn("src/checkout_service.py", ctx)
        self.assertIn("process_checkout", ctx)
        self.assertIn("src/账单调用方.py", ctx)
        self.assertIn("### Repository File Tree (git ls-files)", ctx)
        # Lockfile and sensitive non-ASCII secret file must never be packed or listed
        self.assertNotIn("#### package-lock.json", ctx)
        self.assertNotIn(".env.中文密钥", ctx)

    def test_subdir_cwd_excludes_changed_file_from_auto_context(self):
        sub_cwd = self.repo / "src"
        ctx = delegate_cli._collect_git_and_file_context(
            sub_cwd,
            [],
            auto_context=True,
            max_auto_context=12,
        )
        self.assertIn("### Auto-Discovered Cross-File Callers & References", ctx)
        auto_section = ctx.split("### Auto-Discovered Cross-File Callers & References", 1)[1]
        self.assertIn("checkout_service.py", auto_section)
        self.assertNotIn("#### billing_engine.py", auto_section)

    def test_max_auto_context_zero_skips_callers_but_keeps_repo_tree(self):
        ctx = delegate_cli._collect_git_and_file_context(
            self.repo,
            [],
            auto_context=True,
            max_auto_context=0,
        )
        self.assertNotIn("### Auto-Discovered Cross-File Callers & References", ctx)
        self.assertIn("### Repository File Tree (git ls-files)", ctx)

    def test_no_auto_context_disables_caller_discovery_and_repo_tree(self):
        ctx = delegate_cli._collect_git_and_file_context(
            self.repo,
            [],
            auto_context=False,
            max_auto_context=12,
        )
        self.assertNotIn("### Auto-Discovered Cross-File Callers & References", ctx)
        self.assertNotIn("### Repository File Tree (git ls-files)", ctx)

    def test_negative_max_auto_context_rejected_by_main(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = delegate_cli.main(["--cwd", str(self.repo), "--max-auto-context", "-1", "--prompt", "hi"])
        self.assertEqual(rc, delegate_cli.EXIT_ERROR)
        self.assertEqual(json.loads(buf.getvalue()).get("error"), "invalid_argument")

    def test_context_file_cap_raised_to_20(self):
        self.assertEqual(delegate_cli.MAX_CONTEXT_FILES, 20)
        files = []
        for i in range(15):
            f = self.repo / f"extra_{i}.txt"
            f.write_text(f"hello {i}", encoding="utf-8")
            files.append(str(f))
        validated = delegate_cli._validate_context_files(files, self.repo)
        self.assertEqual(len(validated), 15)

    def test_truncate_utf8_bytes_respects_normal_and_tiny_budgets(self):
        text = "中文测试" * 100
        out = delegate_cli._truncate_utf8_bytes(text, 120)
        self.assertLessEqual(len(out.encode("utf-8")), 120)
        self.assertIn("truncated", out)
        tiny = delegate_cli._truncate_utf8_bytes(text, 10)
        self.assertLessEqual(len(tiny.encode("utf-8")), 10)
        self.assertEqual(delegate_cli._truncate_utf8_bytes(text, 0), "")

    def test_redaction_happens_before_truncation(self):
        secret_val = "sk_test_1234567890ABCDEF1234567890"
        big_file = self.repo / "big_ctx.txt"
        # Place secret right across the truncation boundary (25 chars before cutoff, 34-char secret)
        prefix = "A" * (delegate_cli.MAX_CONTEXT_FILE_BYTES - 25)
        big_file.write_text(prefix + secret_val + "ZZZZ", encoding="utf-8")
        ctx = delegate_cli._collect_git_and_file_context(
            self.repo,
            [big_file],
            auto_context=False,
            extra_secrets=[("CUSTOM_SECRET", secret_val)],
        )
        self.assertNotIn("sk_test_1234", ctx)
        expected_marker = "[" + "REDACTED:CUSTOM_SECRET]"
        self.assertIn(expected_marker, ctx)


class TestSimulatorAutoCapture(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_sim_test_")
        self.cwd = Path(self.tmpdir.name)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_invalid_device_bundle_wait_and_save_paths_rejected(self):
        with self.assertRaises(ValueError):
            delegate_cli._capture_ios_simulator(cwd=self.cwd, device="--deadbeef")
        with self.assertRaises(ValueError):
            delegate_cli._capture_ios_simulator(cwd=self.cwd, device="-12345678")
        with self.assertRaises(ValueError):
            delegate_cli._capture_ios_simulator(cwd=self.cwd, bundle_id="com.bad;rm -rf /")
        with self.assertRaises(ValueError):
            delegate_cli._capture_ios_simulator(cwd=self.cwd, save_path="shot.jpg")
        for bad_wait in (float("nan"), float("inf"), float("-inf"), -0.5):
            with self.assertRaises(ValueError):
                delegate_cli._capture_ios_simulator(cwd=self.cwd, wait_seconds=bad_wait)

    def test_sim_save_rejects_symlink_and_directory(self):
        outside = tempfile.NamedTemporaryFile(prefix="outside_target_", suffix=".txt", delete=False)
        outside.write(b"do not overwrite")
        outside.close()
        try:
            symlink_png = self.cwd / "evil.png"
            os.symlink(outside.name, symlink_png)
            with self.assertRaises(ValueError):
                delegate_cli._capture_ios_simulator(cwd=self.cwd, save_path=str(symlink_png))
        finally:
            Path(outside.name).unlink(missing_ok=True)

        dir_png = self.cwd / "folder.png"
        dir_png.mkdir()
        with self.assertRaises(ValueError):
            delegate_cli._capture_ios_simulator(cwd=self.cwd, save_path=str(dir_png))

    def test_sim_capture_launches_with_args_and_screenshots_temp_file(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:4] == ["xcrun", "simctl", "io", "booted"]:
                out_file = Path(cmd[5])
                out_file.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(delegate_cli.subprocess, "run", side_effect=fake_run), mock.patch.object(
            delegate_cli.time, "sleep"
        ) as mock_sleep:
            png_path, is_temp = delegate_cli._capture_ios_simulator(
                cwd=self.cwd,
                device="booted",
                bundle_id="com.example.DemoApp",
                launch_args=["-ui-screen", "badges"],
                wait_seconds=45.0,
            )
            try:
                self.assertTrue(is_temp)
                self.assertTrue(Path(png_path).is_file())
                self.assertEqual(
                    calls[0],
                    [
                        "xcrun",
                        "simctl",
                        "launch",
                        "--terminate-running-process",
                        "booted",
                        "com.example.DemoApp",
                        "-ui-screen",
                        "badges",
                    ],
                )
                self.assertEqual(calls[1][:5], ["xcrun", "simctl", "io", "booted", "screenshot"])
                # Clamped at 30.0s
                mock_sleep.assert_called_once_with(30.0)
            finally:
                Path(png_path).unlink(missing_ok=True)

    def test_main_sim_capture_cleans_temp_file_even_when_validation_fails(self):
        created_tmp = []

        def fake_run(cmd, **kwargs):
            if cmd[:4] == ["xcrun", "simctl", "io", "booted"]:
                p = Path(cmd[5])
                p.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
                created_tmp.append(p)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        orig_validate = delegate_cli._validate_attachments_local
        call_count = {"n": 0}

        def failing_second_validate(raw_paths, cwd):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise ValueError("Simulated attachment validation error")
            return orig_validate(raw_paths, cwd)

        buf = io.StringIO()
        with mock.patch.object(delegate_cli.subprocess, "run", side_effect=fake_run), mock.patch.object(
            delegate_cli, "_validate_attachments_local", side_effect=failing_second_validate
        ), mock.patch("sys.stdout", buf):
            rc = delegate_cli.main(
                ["--cwd", str(self.cwd), "--sim-capture", "--prompt", "Check UI"]
            )

        self.assertEqual(rc, delegate_cli.EXIT_ERROR)
        self.assertEqual(len(created_tmp), 1)
        self.assertFalse(created_tmp[0].exists())

    def test_main_sim_capture_rejects_when_6_attachments_already_present(self):
        atts = []
        for i in range(6):
            p = self.cwd / f"img_{i}.png"
            p.write_bytes(b"\x89PNG\r\n\x1a\nOK")
            atts.extend(["--attach", str(p)])
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = delegate_cli.main(["--cwd", str(self.cwd), *atts, "--sim-capture", "--prompt", "hi"])
        self.assertEqual(rc, delegate_cli.EXIT_ERROR)
        self.assertEqual(json.loads(buf.getvalue()).get("error"), "invalid_attachment")

    def test_main_sim_capture_survives_aistudio_fallback_to_gemini_web_and_cleans_up(self):
        created_tmp = []
        gemini_web_attachments = []

        def fake_run(cmd, **kwargs):
            if cmd[:4] == ["xcrun", "simctl", "io", "booted"]:
                p = Path(cmd[5])
                p.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
                created_tmp.append(p)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        bound = {}

        def fake_http_json(_opener, method, url, origin, payload=None, **_kwargs):
            if url.endswith("/activity/delegate/aistudio-web"):
                return 429, {"ok": False, "reason": "quota_exceeded", "error": "daily quota reached", "submission_state": "rejected"}
            if url.endswith("/activity/delegate/tasks") and method == "POST":
                atts = payload.get("attachments") or []
                gemini_web_attachments.extend(atts)
                # File must still exist during fallback dispatch
                self.assertEqual(len(atts), 1)
                self.assertTrue(Path(atts[0]).is_file())
                bound.update(
                    token=str(payload.get("control_request_token") or ""),
                    cwd=payload.get("cwd") or "",
                    mode=payload.get("mode") or "visual-acceptance",
                    prompt=str(payload.get("prompt") or "").strip(),
                    account_id=str(payload.get("account_id") or ""),
                )
                return 201, {
                    "ok": True,
                    "control_request_token": bound["token"],
                    "task": {
                        "task_id": "dt-0000fb01",
                        "created_at": "2026-12-20 12:00:00",
                        "cwd": bound["cwd"],
                        "mode": bound["mode"],
                        "prompt": bound["prompt"],
                        "account_id": bound["account_id"],
                        "state": "pending",
                        "is_terminal": False,
                    },
                }
            if "/activity/delegate/tasks/dt-0000fb01" in url and method == "GET":
                return 200, {
                    "ok": True,
                    "control_request_token": bound["token"],
                    "task": {
                        "task_id": "dt-0000fb01",
                        "created_at": "2026-12-20 12:00:00",
                        "cwd": bound["cwd"],
                        "mode": bound["mode"],
                        "prompt": bound["prompt"],
                        "account_id": bound["account_id"],
                        "state": "passed",
                        "is_terminal": True,
                        "report": {
                            "task_id": "dt-0000fb01",
                            "status": "passed",
                            "summary": "Gemini Web fallback verified screenshot.",
                            "tests_passed": True,
                            "blockers": [],
                            "mediums": [],
                            "minors": [],
                            "next_actions": [],
                            "artifacts": [],
                        },
                    },
                }
            raise AssertionError(f"Unexpected URL: {method} {url}")

        buf = io.StringIO()
        with mock.patch.object(delegate_cli.subprocess, "run", side_effect=fake_run), mock.patch.object(
            delegate_cli, "_http_json", side_effect=fake_http_json
        ), mock.patch("sys.stdout", buf):
            rc = delegate_cli.main(
                [
                    "--mode",
                    "visual-acceptance",
                    "--cwd",
                    str(self.cwd),
                    "--sim-capture",
                    "--prompt",
                    "Check fallback.",
                ]
            )

        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out.get("backend"), "gemini-web")
        self.assertEqual(len(gemini_web_attachments), 1)
        self.assertEqual(len(created_tmp), 1)
        self.assertFalse(created_tmp[0].exists())

    def test_main_sim_save_preserves_file_and_reports_in_json_and_text(self):
        save_target = self.cwd / "shots" / "badges.png"

        def fake_run(cmd, **kwargs):
            if cmd[:4] == ["xcrun", "simctl", "io", "booted"]:
                Path(cmd[5]).write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        def fake_http_json(_opener, method, url, origin, payload=None, **_kwargs):
            return 200, {
                "ok": True,
                "model": "Pro",
                "thinking": "high",
                "text": json.dumps(
                    {
                        "status": "passed",
                        "summary": "Saved screenshot passed.",
                        "tests_passed": True,
                        "blockers": [],
                        "mediums": [],
                        "minors": [],
                        "next_actions": [],
                        "artifacts": [],
                    }
                ),
            }

        buf = io.StringIO()
        with mock.patch.object(delegate_cli.subprocess, "run", side_effect=fake_run), mock.patch.object(
            delegate_cli, "_http_json", side_effect=fake_http_json
        ), mock.patch("sys.stdout", buf):
            rc = delegate_cli.main(
                [
                    "--mode",
                    "visual-acceptance",
                    "--cwd",
                    str(self.cwd),
                    "--sim-capture",
                    "--sim-save",
                    "shots/badges.png",
                    "--format",
                    "text",
                    "--prompt",
                    "Check badges.",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertTrue(save_target.is_file())
        self.assertIn(f"sim_screenshot={save_target.resolve()}", buf.getvalue())


class TestServerAiStudioPromptCeiling(unittest.TestCase):
    def test_load_dotenv_defaults_sets_missing_keys_and_preserves_existing(self):
        with tempfile.TemporaryDirectory(prefix="mcp_dotenv_test_") as td:
            env_file = Path(td) / ".env"
            env_file.write_text(
                "# comment\n"
                "MCP_TEST_DOTENV_NEW=1\n"
                'export MCP_TEST_DOTENV_QUOTED="Pro"\n'
                "MCP_TEST_DOTENV_EXISTING=from_file\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"MCP_TEST_DOTENV_EXISTING": "from_env"}, clear=False):
                os.environ.pop("MCP_TEST_DOTENV_NEW", None)
                os.environ.pop("MCP_TEST_DOTENV_QUOTED", None)
                server._load_dotenv_defaults(env_file)
                self.assertEqual(os.environ.get("MCP_TEST_DOTENV_NEW"), "1")
                self.assertEqual(os.environ.get("MCP_TEST_DOTENV_QUOTED"), "Pro")
                self.assertEqual(os.environ.get("MCP_TEST_DOTENV_EXISTING"), "from_env")

    def test_aistudio_web_route_allows_512k_and_rejects_over_512k(self):
        orig_enable = server.ENABLE_DELEGATE
        server.ENABLE_DELEGATE = True
        try:
            with mock.patch.object(server, "_is_delegate_authorized", return_value=True), mock.patch.object(
                server, "run_aistudio_web_task", return_value={"ok": True, "text": "{}"}
            ) as mock_run:
                # Exactly 512 KiB passes
                req_ok = _FakeRequest({"prompt": "a" * (512 * 1024)})
                resp_ok = asyncio.run(server.activity_delegate_aistudio_web(req_ok))
                self.assertEqual(resp_ok.status_code, 200)
                mock_run.assert_called_once()

                # 512 KiB + 1 byte is rejected with 400 prompt_too_large
                req_big = _FakeRequest({"prompt": "a" * (512 * 1024 + 1)})
                resp_big = asyncio.run(server.activity_delegate_aistudio_web(req_big))
                self.assertEqual(resp_big.status_code, 400)
                self.assertIn("prompt_too_large", resp_big.body.decode("utf-8"))
        finally:
            server.ENABLE_DELEGATE = orig_enable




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
