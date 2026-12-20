import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock


def _load_cli():
    cli_path = Path(__file__).resolve().parent.parent / "scripts" / "delegate-to-gemini.py"
    spec = importlib.util.spec_from_file_location("delegate_to_gemini_v221", cli_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    # Fake model text must not be written into the real raw-debug directory.
    parse_json = mod._extract_json_object_from_text
    mod._extract_json_object_from_text = lambda raw_text, *, save_debug=True: parse_json(raw_text, save_debug=False)
    mod._read_manual_round_limit = lambda: None
    mod._append_round_audit = lambda *a, **k: None
    # 测试不读开发机 .env 里的全局规则文件（v2.4.1 起每次复审会带上）
    mod._configured_rule_files = lambda: []
    return mod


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
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, payload = item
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


def _ai_studio_ok_response(report_obj: dict, *, include_thought: bool = True) -> tuple[int, dict]:
    parts = []
    if include_thought:
        parts.append({"thought": True, "text": "internal reasoning chain"})
    parts.append({"text": json.dumps(report_obj, ensure_ascii=False)})
    return (
        200,
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": parts,
                    }
                }
            ]
        },
    )


class TestDelegateAiStudioPriority(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name)
        subprocess.run(["git", "init"], cwd=self.cwd, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.cwd, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.cwd, capture_output=True, check=True)
        (self.cwd / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.cwd, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.cwd, capture_output=True, check=True)
        # Modify app.py so git diff is non-empty
        (self.cwd / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_uses_ai_studio_with_high_thinking_and_attachments(self):
        png_path = self.cwd / "shot.png"
        png_bytes = b"\x89PNG\r\n\x1a\nfake"
        png_path.write_bytes(png_bytes)
        ctx_path = self.cwd / "types.py"
        ctx_path.write_text("Number = int\n", encoding="utf-8")

        ext_opener = _ScriptedOpener(
            [
                _ai_studio_ok_response(
                    {
                        "status": "passed",
                        "summary": "Tests and diff look clean.",
                        "tests_passed": True,
                        "blockers": [],
                        "mediums": [],
                        "minors": [],
                        "next_actions": [],
                        "artifacts": ["app.py"],
                    }
                )
            ]
        )
        local_opener = _ScriptedOpener([])

        buf = io.StringIO()
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AI_STUDIO_API_KEY", "AI_STUDIO_API_KEY_FILE", "AI_STUDIO_MODEL", "GEMINI_MODEL")
        }
        env["GEMINI_API_KEY"] = "AIzaTestFakeKey1234567890"

        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            self.cli, "_parse_env_file_map", return_value={}
        ), mock.patch.object(sys, "stdout", buf):
            code = self.cli.main(
                [
                    "--backend",
                    "ai-studio",
                    "--cwd",
                    str(self.cwd),
                    "--test-cmd",
                    "python3 -c 'print(42)'",
                    "--attach",
                    str(png_path),
                    "--context-file",
                    str(ctx_path),
                    "--prompt",
                    "Review add()",
                ],
                opener=local_opener,
                external_opener=ext_opener,
            )

        self.assertEqual(code, 0)
        self.assertEqual(len(local_opener.calls), 0)
        self.assertEqual(len(ext_opener.calls), 1)
        call = ext_opener.calls[0]
        self.assertIn("models/gemini-2.5-pro:generateContent", call["url"])
        self.assertNotIn("AIzaTestFakeKey1234567890", call["url"])
        self.assertEqual(call["headers"]["x-goog-api-key"], "AIzaTestFakeKey1234567890")
        self.assertEqual(call["body"]["generationConfig"]["thinkingConfig"], {"thinkingBudget": 8192})

        parts = call["body"]["contents"][0]["parts"]
        prompt_blob = parts[0]["text"]
        self.assertIn("Exit code: 0 (passed=True)", prompt_blob)
        self.assertIn("return int(a) + int(b)", prompt_blob)
        self.assertIn("Number = int", prompt_blob)
        self.assertEqual(parts[1]["inlineData"]["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(parts[1]["inlineData"]["data"]), png_bytes)

        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["backend"], "ai-studio")
        self.assertEqual(out["model"], "gemini-2.5-pro")
        self.assertEqual(out["thinking"], "high")
        self.assertTrue(out["tests_passed"])

    def test_failed_local_test_cmd_overrides_optimistic_model_status(self):
        ext_opener = _ScriptedOpener(
            [
                _ai_studio_ok_response(
                    {
                        "status": "passed",
                        "summary": "Looks fine",
                        "tests_passed": True,
                        "blockers": [],
                        "mediums": [],
                        "minors": [],
                        "next_actions": [],
                        "artifacts": [],
                    }
                )
            ]
        )
        buf = io.StringIO()
        env = {"GEMINI_API_KEY": "AIzaTestFakeKey1234567890"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "stdout", buf):
            code = self.cli.main(
                [
                    "--backend",
                    "ai-studio",
                    "--model",
                    "gemini-2.5-pro",
                    "--thinking",
                    "medium",
                    "--cwd",
                    str(self.cwd),
                    "--test-cmd",
                    "python3 -c 'import sys; sys.exit(3)'",
                ],
                external_opener=ext_opener,
            )

        self.assertEqual(code, 1)
        # Verify gemini-2.5* uses thinkingBudget instead of thinkingLevel
        self.assertEqual(
            ext_opener.calls[0]["body"]["generationConfig"]["thinkingConfig"],
            {"thinkingBudget": 4096},
        )
        out = json.loads(buf.getvalue())
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "failed")
        self.assertFalse(out["tests_passed"])
        self.assertTrue(len(out["blockers"]) >= 1)

    def test_auto_uses_aistudio_web_and_falls_back_to_gemini_web_on_quota(self):
        # 1) Auto mode prioritizes aistudio-web (aistudio.google.com Pro daily free pro-high quota, no API key needed)
        local_ok = _ScriptedOpener(
            [
                (
                    200,
                    {
                        "ok": True,
                        "model": "Pro",
                        "thinking": "high",
                        "text": json.dumps(
                            {
                                "status": "passed",
                                "summary": "AI Studio Web pro-high review passed.",
                                "tests_passed": True,
                                "blockers": [],
                                "mediums": [],
                                "minors": [],
                                "next_actions": [],
                                "artifacts": [],
                            }
                        ),
                    },
                )
            ]
        )
        buf_ok = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            self.cli, "_parse_env_file_map", return_value={}
        ), mock.patch.object(sys, "stdout", buf_ok):
            code_ok = self.cli.main(
                ["--backend", "auto", "--cwd", str(self.cwd), "--prompt", "Check"],
                opener=local_ok,
            )
        self.assertEqual(code_ok, 0)
        out_ok = json.loads(buf_ok.getvalue())
        self.assertEqual(out_ok["backend"], "aistudio-web")
        self.assertEqual(out_ok["model"], "Pro")
        self.assertIn("/activity/delegate/aistudio-web", local_ok.calls[0]["url"])

        # 2) Quota exceeded on aistudio-web -> auto-fallback to gemini-web
        local_fb = _ScriptedOpener(
            [
                (502, {"ok": False, "reason": "quota_exceeded", "error": "Daily quota reached", "submission_state": "rejected"}),
                (201, {"ok": True, "task": {"task_id": "dlg_fb1", "state": "pending"}}),
                (
                    200,
                    {
                        "ok": True,
                        "task": {
                            "task_id": "dlg_fb1",
                            "state": "passed",
                            "report": {"status": "passed", "summary": "Web fallback ok."},
                        },
                    },
                ),
            ]
        )
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            self.cli, "_parse_env_file_map", return_value={}
        ), mock.patch.object(sys, "stdout", buf):
            code = self.cli.main(
                ["--backend", "auto", "--cwd", str(self.cwd), "--prompt", "Check"],
                opener=local_fb,
            )
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["backend"], "gemini-web")
        self.assertEqual(out["fallback_reason"], "aistudio_web_quota_exceeded")

        local_fb2 = _ScriptedOpener(
            [
                urllib.error.URLError(ConnectionRefusedError("temp error")),
                (201, {"ok": True, "task": {"task_id": "dlg_fb2", "state": "pending"}}),
                (
                    200,
                    {
                        "ok": True,
                        "task": {
                            "task_id": "dlg_fb2",
                            "state": "passed",
                            "report": {"status": "passed", "summary": "Web fallback ok 2."},
                        },
                    },
                ),
            ]
        )
        # 3) URLError on aistudio-web -> fallback only when DELEGATE_GEMINI_FALLBACK=any (default: quota only)
        buf2 = io.StringIO()
        with mock.patch.dict(os.environ, {"DELEGATE_GEMINI_FALLBACK": "any"}, clear=True), mock.patch.object(
            self.cli, "_parse_env_file_map", return_value={}
        ), mock.patch.object(sys, "stdout", buf2):
            code2 = self.cli.main(
                ["--backend", "auto", "--cwd", str(self.cwd), "--prompt", "Check"],
                opener=local_fb2,
            )
        self.assertEqual(code2, 0)
        out2 = json.loads(buf2.getvalue())
        self.assertEqual(out2["backend"], "gemini-web")
        self.assertEqual(out2["fallback_reason"], "aistudio_web_connection_failed")

    def test_forced_ai_studio_does_not_fallback_and_forced_gemini_web_skips_ai_studio(self):
        ext_opener = _ScriptedOpener([(429, {"error": {"message": "Rate limit"}})])
        local_opener = _ScriptedOpener([])
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaTestFakeKey1234567890"}, clear=True), mock.patch.object(
            sys, "stdout", buf
        ):
            code = self.cli.main(
                ["--backend", "ai-studio", "--cwd", str(self.cwd), "--prompt", "Check"],
                opener=local_opener,
                external_opener=ext_opener,
            )
        self.assertEqual(code, 2)
        self.assertEqual(len(local_opener.calls), 0)

        # Forced gemini-web skips AI Studio even with key present
        local_opener2 = _ScriptedOpener(
            [
                (201, {"ok": True, "task": {"task_id": "dlg_gw", "state": "pending"}}),
                (
                    200,
                    {
                        "ok": True,
                        "task": {"task_id": "dlg_gw", "state": "passed", "report": {"status": "passed", "summary": "ok"}},
                    },
                ),
            ]
        )
        ext_opener2 = _ScriptedOpener([])
        buf2 = io.StringIO()
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaTestFakeKey1234567890"}, clear=True), mock.patch.object(
            sys, "stdout", buf2
        ):
            code2 = self.cli.main(
                ["--backend", "gemini-web", "--cwd", str(self.cwd), "--prompt", "Check"],
                opener=local_opener2,
                external_opener=ext_opener2,
            )
        self.assertEqual(code2, 0)
        self.assertEqual(len(ext_opener2.calls), 0)
        self.assertEqual(len(local_opener2.calls), 2)

    def test_key_file_resolution_redaction_and_report_size_cap(self):
        key_file = self.cwd / "my_aistudio_key.txt"
        key_file.write_text("AIzaSecretKeyFromFile987654321\n", encoding="utf-8")

        huge_minors = [f"minor issue {i} " + ("x" * 200) for i in range(15)]
        ext_opener = _ScriptedOpener(
            [
                _ai_studio_ok_response(
                    {
                        "status": "passed",
                        "summary": "Leaked key AIzaSecretKeyFromFile987654321 in summary",
                        "tests_passed": None,
                        "blockers": [],
                        "mediums": [],
                        "minors": huge_minors,
                        "next_actions": [],
                        "artifacts": [],
                    }
                )
            ]
        )
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"AI_STUDIO_API_KEY_FILE": str(key_file)}, clear=True), mock.patch.object(
            sys, "stdout", buf
        ):
            code = self.cli.main(
                ["--backend", "ai-studio", "--cwd", str(self.cwd), "--prompt", "Check"],
                external_opener=ext_opener,
            )
        self.assertEqual(code, 0)
        raw_out = buf.getvalue()
        self.assertNotIn("AIzaSecretKeyFromFile987654321", raw_out)
        self.assertIn("[REDACTED:AI_STUDIO_API_KEY]", raw_out)

        out = json.loads(raw_out)
        report_only = {
            k: out[k]
            for k in ("status", "summary", "tests_passed", "blockers", "mediums", "minors", "next_actions", "artifacts")
        }
        encoded = json.dumps(report_only, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded), self.cli.MAX_REPORT_BYTES)

    def test_sensitive_context_file_rejected_before_backend(self):
        env_file = self.cwd / ".env"
        env_file.write_text("SECRET=123\n", encoding="utf-8")
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            code = self.cli.main(
                ["--backend", "auto", "--cwd", str(self.cwd), "--context-file", str(env_file)]
            )
        self.assertEqual(code, 2)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["error"], "invalid_attachment")

        # Also block aistudio-apikey.txt and .pem files
        apikey_file = self.cwd / "aistudio-apikey.txt"
        apikey_file.write_text("AIza12345678901234567890", encoding="utf-8")
        buf2 = io.StringIO()
        with mock.patch.object(sys, "stdout", buf2):
            code2 = self.cli.main(
                ["--backend", "auto", "--cwd", str(self.cwd), "--attach", str(apikey_file)]
            )
        self.assertEqual(code2, 2)

        pem_file = self.cwd / "cert.pem"
        pem_file.write_text("-----BEGIN PRIVATE KEY-----", encoding="utf-8")
        buf3 = io.StringIO()
        with mock.patch.object(sys, "stdout", buf3):
            code3 = self.cli.main(
                ["--backend", "auto", "--cwd", str(self.cwd), "--context-file", str(pem_file)]
            )
        self.assertEqual(code3, 2)

    def test_relative_attach_with_cwd_and_models_prefix_and_fatal_400(self):
        shot = self.cwd / "rel_shot.png"
        shot.write_bytes(b"\x89PNG\r\n\x1a\nrel")

        # 1) Relative --attach resolves against --cwd, models/ prefix is stripped, and 400 fails fast
        ext_opener = _ScriptedOpener([(400, {"error": {"message": "Invalid model argument"}})])
        local_opener = _ScriptedOpener([])
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaTestFakeKey1234567890"}, clear=True), mock.patch.object(
            sys, "stdout", buf
        ):
            code = self.cli.main(
                [
                    "--backend",
                    "ai-studio",
                    "--model",
                    "models/gemini-2.5-pro",
                    "--cwd",
                    str(self.cwd),
                    "--attach",
                    "rel_shot.png",
                    "--prompt",
                    "Check",
                ],
                opener=local_opener,
                external_opener=ext_opener,
            )
        self.assertEqual(code, 2)
        self.assertEqual(len(local_opener.calls), 0)
        self.assertIn("models/gemini-2.5-pro:generateContent", ext_opener.calls[0]["url"])
        self.assertNotIn("models/models", ext_opener.calls[0]["url"])
        self.assertEqual(
            ext_opener.calls[0]["body"]["generationConfig"]["thinkingConfig"],
            {"thinkingBudget": 8192},
        )
        out = json.loads(buf.getvalue())
        self.assertEqual(out["error"], "ai_studio_http_400")

    def test_oversized_payload_rejects_before_running_test_cmd_in_ai_studio(self):
        big_png = self.cwd / "big.png"
        big_png.write_bytes(b"\x89PNG" + b"0" * (16 * 1024 * 1024))
        marker = self.cwd / "ran_test.txt"

        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaTestFakeKey1234567890"}, clear=True), mock.patch.object(
            sys, "stdout", buf
        ):
            code = self.cli.main(
                [
                    "--backend",
                    "ai-studio",
                    "--cwd",
                    str(self.cwd),
                    "--attach",
                    "big.png",
                    "--test-cmd",
                    f"touch {marker}",
                ],
            )
        self.assertEqual(code, 2)
        self.assertFalse(marker.exists())
        out = json.loads(buf.getvalue())
        self.assertEqual(out["error"], "payload_too_large")

    def test_fit_report_to_budget_preserves_truncated_single_blocker_and_terminates(self):
        huge = {
            "status": "failed",
            "summary": "S" * 500,
            "tests_passed": False,
            "blockers": ["B" * 4000],
            "mediums": [],
            "minors": [],
            "next_actions": [],
            "artifacts": [],
        }
        fitted = self.cli._fit_report_to_budget(huge, max_bytes=512)
        encoded = json.dumps(fitted, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded), 512)
        self.assertFalse(fitted.get("report_complete", True))
        self.assertEqual(fitted.get("report_limit_hit"), "size")
        self.assertEqual((fitted.get("report_omitted_counts") or {}).get("blockers"), 1)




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
