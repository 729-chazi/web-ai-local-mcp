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

    def test_repo_tree_filters_vendor_and_caps_untouched_large_subdirs(self):
        all_lines = (
            [f"third_party/libfoo/f{i}.c" for i in range(10)]
            + [f"Packages/ArchiveLib/src/file_{i}.h" for i in range(25)]
            + ["src/billing_engine.py", "src/checkout_service.py", "docs/notes.md"]
        )
        selected, omitted = delegate_cli._select_repo_tree_paths(
            all_lines,
            ["src/billing_engine.py"],
            self.repo,
            max_paths=50,
            max_untouched_subdir=12,
        )
        # Vendor dir is skipped; changed dir files come first; untouched Packages/ArchiveLib capped at 12
        self.assertFalse(any(p.startswith("third_party/") for p in selected))
        self.assertEqual(selected[:2], ["src/billing_engine.py", "src/checkout_service.py"])
        archive_kept = [p for p in selected if p.startswith("Packages/ArchiveLib/")]
        self.assertEqual(len(archive_kept), 12)
        self.assertGreater(omitted, 0)
        # Guard max_paths <= 0 returns empty list cleanly
        self.assertEqual(delegate_cli._select_repo_tree_paths(all_lines, ["src/billing_engine.py"], self.repo, max_paths=0), ([], len(all_lines)))

    def test_repo_tree_normalizes_changed_paths_for_subdirectory_cwd(self):
        sub_cwd = self.repo / "src"
        all_lines = (
            [f"submod/untouched/f{i}.py" for i in range(16)]
            + [f"vendor/patched_pkg/file_{i}.py" for i in range(3)]
            + ["billing_engine.py", "checkout_service.py"]
        )
        # git diff/status emit paths relative to repo_root ("src/..."), while git ls-files in sub_cwd emits paths relative to sub_cwd
        selected, _ = delegate_cli._select_repo_tree_paths(
            all_lines,
            ["src/vendor/patched_pkg/file_0.py", "src/submod/untouched/f0.py"],
            sub_cwd,
            repo_root=self.repo,
            max_paths=50,
            max_untouched_subdir=12,
        )
        # Changed file in skipped vendor dir is preserved; changed subdir is not capped at 12 and gets priority 0
        self.assertIn("vendor/patched_pkg/file_0.py", selected)
        self.assertNotIn("vendor/patched_pkg/file_1.py", selected)
        submod_kept = [p for p in selected if p.startswith("submod/untouched/")]
        self.assertEqual(len(submod_kept), 16)
        self.assertEqual(selected[0], "submod/untouched/f0.py")

    def test_soft_limit_slims_optional_auto_context_without_truncating_explicit_files(self):
        # Add a large caller file so auto_context exceeds 8 KiB while prompt exceeds a lowered soft limit
        big_caller = self.repo / "src" / "huge_caller.py"
        big_caller.write_text("from billing_engine import calculate_invoice_total\n" + ("# padding line\n" * 1200), encoding="utf-8")
        subprocess.run(["git", "add", "src/huge_caller.py"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add caller"], cwd=self.repo, check=True, capture_output=True)
        explicit_ctx = self.repo / "spec.md"
        explicit_ctx.write_text("EXPLICIT_SPEC_MARKER\n" + ("S" * 4000), encoding="utf-8")

        captured_payloads = []
        def fake_http(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            captured_payloads.append(payload)
            return 200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "slim ok"})}

        args = delegate_cli.build_parser().parse_args(["--mode", "review", "--cwd", str(self.repo), "--no-rules"])
        with mock.patch.object(delegate_cli, "SOFT_AISTUDIO_WEB_PROMPT_BYTES", 6000), \
             mock.patch.object(delegate_cli, "_http_json", side_effect=fake_http):
            code, out = delegate_cli._run_aistudio_web(
                args=args, prompt_text="check billing", cwd=self.repo, validated_attachments=[],
                context_files=[explicit_ctx], model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, delegate_cli.EXIT_PASSED)
        sent_prompt = captured_payloads[0]["prompt"]
        self.assertIn("EXPLICIT_SPEC_MARKER", sent_prompt)
        self.assertIn("Use `read` tool as needed", sent_prompt)
        self.assertIn("src/huge_caller.py", sent_prompt)
        self.assertNotIn("# padding line\n# padding line", sent_prompt)

    def test_failure_output_includes_structured_diagnosis_and_context_stats(self):
        diag = delegate_cli._build_failure_diagnosis(
            "aistudio_web_permission_denied",
            "AI Studio 账号 acct-1 权限遭拒",
            "unknown",
            {"input_bytes": 320 * 1024, "soft_limit_bytes": 260 * 1024, "top_files": [{"path": "src/big.swift", "bytes": 90 * 1024}]},
        )
        self.assertEqual(diag["category"], "upstream_transient_rejection")
        self.assertFalse(diag["is_local_permission_error"])
        self.assertIn("NOT a local filesystem", diag["likely_cause"])
        self.assertIn("src/big.swift", diag["likely_cause"])
        self.assertTrue(any("--path" in a for a in diag["recommended_actions"]))

        diag_403 = delegate_cli._build_failure_diagnosis("aistudio_web_forbidden", "forbidden", "unknown")
        self.assertEqual(diag_403["category"], "local_mcp_auth_failed")
        self.assertTrue(diag_403["is_local_permission_error"])

        diag_off = delegate_cli._build_failure_diagnosis("aistudio_web_delegate_disabled", "disabled", "not_sent")
        self.assertEqual(diag_off["category"], "delegate_disabled")
        self.assertFalse(diag_off["is_local_permission_error"])

        # Verify end-to-end CLI error output carries diagnosis + context_stats + next_actions
        buf = io.StringIO()
        def fake_post(*args, **kwargs):
            return 502, {"ok": False, "reason": "permission_denied", "error": "permission denied", "submission_state": "unknown"}

        with mock.patch.object(delegate_cli, "_http_json", side_effect=fake_post), \
             mock.patch("sys.stdout", buf):
            rc = delegate_cli.main([
                "--backend", "aistudio-web", "--mode", "review", "--cwd", str(self.repo),
                "--prompt", "check", "--no-rules", "--no-detach",
            ])
        self.assertEqual(rc, delegate_cli.EXIT_ERROR)
        emitted = json.loads(buf.getvalue())
        self.assertEqual(emitted.get("error"), "aistudio_web_permission_denied")
        self.assertEqual(emitted.get("diagnosis", {}).get("category"), "upstream_transient_rejection")
        self.assertFalse(emitted.get("diagnosis", {}).get("is_local_permission_error"))
        self.assertIn("input_bytes", emitted.get("context_stats", {}))
        self.assertTrue(emitted.get("next_actions"))

        # Guard input_bytes == 0 omits misleading "(0 KiB)" and --format text prints diagnosis + recommended actions
        diag_zero = delegate_cli._build_failure_diagnosis("aistudio_web_prompt_too_large", "too large", "not_sent", None)
        self.assertNotIn("0 KiB", diag_zero["likely_cause"])
        text_buf = io.StringIO()
        with mock.patch("sys.stdout", text_buf):
            delegate_cli._emit_output(
                {
                    "ok": False,
                    "state": "failed",
                    "error": "aistudio_web_quota_exceeded",
                    "message": "quota hit",
                    "diagnosis": delegate_cli._build_failure_diagnosis("aistudio_web_quota_exceeded", "quota hit", "rejected"),
                },
                "text",
            )
        text_out = text_buf.getvalue()
        self.assertIn("Diagnosis (quota_exhausted):", text_out)
        self.assertIn("Recommended actions:", text_out)

    def test_context_stats_propagates_on_format_retry_and_session_replay_failure(self):
        # 1) Turn-1 format-retry failure re-raises with context_stats attached
        calls = []
        def fake_retry_fail(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            calls.append(url)
            if len(calls) == 1:
                return 200, {"ok": True, "text": "not valid json prose"}
            return 502, {"ok": False, "reason": "permission_denied", "error": "permission denied", "submission_state": "rejected"}

        args = delegate_cli.build_parser().parse_args(["--mode", "review", "--cwd", str(self.repo), "--no-rules"])
        with mock.patch.object(delegate_cli, "_http_json", side_effect=fake_retry_fail):
            with self.assertRaises(delegate_cli.AiStudioFallbackError) as cm:
                delegate_cli._run_aistudio_web(
                    args=args, prompt_text="check retry", cwd=self.repo, validated_attachments=[],
                    context_files=[], model="Pro", http_opener=None, secret="", extra_secrets=[],
                )
        self.assertIsInstance(cm.exception.context_stats, dict)
        self.assertGreater(int(cm.exception.context_stats.get("input_bytes") or 0), 0)

        # 2) Session-replay failure re-raises with replay prompt input_bytes attached
        replay_calls = []
        def fake_replay_fail(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            replay_calls.append((url, len(str((payload or {}).get("prompt") or "").encode("utf-8"))))
            if len(replay_calls) == 1:
                return 200, {
                    "ok": True,
                    "session_id": "s-test-1",
                    "account_id": "acct-1",
                    "submission_state": "confirmed",
                    "text": json.dumps({"requests": [{"tool": "read", "path": "src/billing_engine.py", "start": 1, "end": 10}]}),
                }
            if url.endswith("/followup"):
                return 410, {"ok": False, "reason": "session_gone", "error": "session gone", "submission_state": "not_sent"}
            return 502, {"ok": False, "reason": "permission_denied", "error": "permission denied", "submission_state": "rejected"}

        with mock.patch.object(delegate_cli, "_http_json", side_effect=fake_replay_fail):
            with self.assertRaises(delegate_cli.AiStudioFallbackError) as cm2:
                delegate_cli._run_aistudio_web(
                    args=args, prompt_text="check replay", cwd=self.repo, validated_attachments=[],
                    context_files=[], model="Pro", http_opener=None, secret="", extra_secrets=[],
                )
        self.assertIsInstance(cm2.exception.context_stats, dict)
        self.assertEqual(cm2.exception.context_stats.get("input_bytes"), replay_calls[-1][1])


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
