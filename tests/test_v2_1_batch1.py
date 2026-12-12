import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import code_outline
import secrets_guard
import server

REDACT_TOKEN = "[RED" + "ACTED"


def _run(coro):
    return asyncio.run(coro)


class TestBatch1Sha256CasAndContinuation(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v21_b1_cas_")
        self.root = Path(self.tmpdir.name)
        self.sample = self.root / "demo.py"
        self.sample.write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")
        self.expected_sha16 = hashlib.sha256(self.sample.read_bytes()).hexdigest()[:16]

    def tearDown(self):
        server.set_permission_mode(self._orig_mode)
        self.tmpdir.cleanup()

    def test_read_file_header_contains_raw_bytes_sha256(self):
        out = _run(server.read_file(path=str(self.sample)))
        self.assertIn(f"sha256:{self.expected_sha16}", out)

        info_out = _run(server.read_file(path=str(self.sample), mode="info"))
        self.assertIn(f"sha256:{self.expected_sha16}", info_out)

        tail_out = _run(server.read_file(path=str(self.sample), start_line=-2))
        self.assertIn(f"sha256:{self.expected_sha16}", tail_out)

        empty_file = self.root / "empty.txt"
        empty_file.write_bytes(b"")
        empty_sha16 = hashlib.sha256(b"").hexdigest()[:16]
        empty_out = _run(server.read_file(path=str(empty_file)))
        self.assertIn(f"sha256:{empty_sha16}", empty_out)

    def test_edit_file_single_and_batch_cas(self):
        _run(server.read_file(path=str(self.sample)))
        # Single edit with matching sha256:<16hex>
        ok_res = _run(
            server.edit_file(
                path=str(self.sample),
                old_text="alpha = 1",
                new_text="alpha = 10",
                expected_sha256=f"sha256:{self.expected_sha16}",
            )
        )
        self.assertIn("已修改文件", ok_res)
        new_sha16 = hashlib.sha256(self.sample.read_bytes()).hexdigest()[:16]
        self.assertIn(f"sha256:{new_sha16}", ok_res)
        self.assertNotEqual(new_sha16, self.expected_sha16)

        # Stale expected_sha256 MUST fail without modifying file
        stale_res = _run(
            server.edit_file(
                path=str(self.sample),
                old_text="beta = 2",
                new_text="beta = 20",
                expected_sha256=f"sha256:{self.expected_sha16}",
            )
        )
        self.assertIn("乐观锁", stale_res)
        self.assertIn("beta = 2", self.sample.read_text(encoding="utf-8"))

        # Invalid expected_sha256 format MUST fail
        bad_fmt = _run(
            server.edit_file(
                path=str(self.sample),
                old_text="beta = 2",
                new_text="beta = 20",
                expected_sha256="not-a-hex",
            )
        )
        self.assertIn("格式无效", bad_fmt)

        # Batch edits on single file inheriting top-level expected_sha256 (bare hex)
        batch_ok = _run(
            server.edit_file(
                path=str(self.sample),
                expected_sha256=new_sha16,
                edits=[
                    {"old_text": "beta = 2", "new_text": "beta = 22"},
                    {"old_text": "gamma = 3", "new_text": "gamma = 33"},
                ],
            )
        )
        self.assertIn("批量原子修改完成", batch_ok)
        self.assertIn("gamma = 33", self.sample.read_text(encoding="utf-8"))

        # Batch edits across 2 files: stale CAS on 2nd file aborts ENTIRE batch atomically
        other = self.root / "other.py"
        other.write_text("x = 1\n", encoding="utf-8")
        sha_sample_cur = hashlib.sha256(self.sample.read_bytes()).hexdigest()[:16]
        batch_abort = _run(
            server.edit_file(
                edits=[
                    {
                        "path": str(self.sample),
                        "old_text": "alpha = 10",
                        "new_text": "alpha = 999",
                        "expected_sha256": f"sha256:{sha_sample_cur}",
                    },
                    {
                        "path": str(other),
                        "old_text": "x = 1",
                        "new_text": "x = 2",
                        "expected_sha256": "0" * 16,
                    },
                ]
            )
        )
        self.assertIn("乐观锁", batch_abort)
        self.assertIn("alpha = 10", self.sample.read_text(encoding="utf-8"))
        self.assertIn("x = 1", other.read_text(encoding="utf-8"))

        # Top-level expected_sha256 rejected when edits span multiple files
        multi_top_err = _run(
            server.edit_file(
                expected_sha256=sha_sample_cur,
                edits=[
                    {"path": str(self.sample), "old_text": "alpha = 10", "new_text": "alpha = 11"},
                    {"path": str(other), "old_text": "x = 1", "new_text": "x = 2"},
                ],
            )
        )
        self.assertIn("多个文件", multi_top_err)

    def test_read_file_truncation_continuation_json(self):
        big = self.root / "big.txt"
        lines = [f"row_{i:04d} " + ("x" * 60) for i in range(1, 121)]
        big.write_text("\n".join(lines) + "\n", encoding="utf-8")

        out = _run(server.read_file(path=str(big), max_bytes=1500))
        m = re.search(r"^\[CONTINUATION\] (\{.*\})$", out, re.MULTILINE)
        self.assertIsNotNone(m, f"Missing [CONTINUATION] JSON in:\n{out}")
        payload = json.loads(m.group(1))
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["total_lines"], 120)
        self.assertEqual(payload["remaining_start_line"], payload["last_output_line"] + 1)

        # Resume from remaining_start_line
        next_out = _run(
            server.read_file(path=str(big), start_line=payload["remaining_start_line"], max_bytes=1500)
        )
        expected_next_row = f"row_{payload['remaining_start_line']:04d}"
        self.assertIn(expected_next_row, next_out)

        # Tail truncation also emits structured continuation JSON
        tail_out = _run(server.read_file(path=str(big), start_line=-120, max_bytes=1500))
        tm = re.search(r"^\[CONTINUATION\] (\{.*\})$", tail_out, re.MULTILINE)
        self.assertIsNotNone(tm, f"Missing tail [CONTINUATION] JSON in:\n{tail_out}")
        tpayload = json.loads(tm.group(1))
        self.assertEqual(tpayload["direction"], "tail")
        self.assertEqual(tpayload["total_lines"], 120)
        self.assertEqual(tpayload["last_output_line"], 120)
        self.assertLessEqual(tpayload["remaining_start_line"], tpayload["remaining_end_line"])

        # Single super-long line tail truncation MUST NOT produce an infinite-loop range (1..1)
        one_long = self.root / "one_long.txt"
        one_long.write_text("Z" * 5000 + "\n", encoding="utf-8")
        ol_out = _run(server.read_file(path=str(one_long), start_line=-10, max_bytes=1024))
        om = re.search(r"^\[CONTINUATION\] (\{.*\})$", ol_out, re.MULTILINE)
        self.assertIsNotNone(om)
        opayload = json.loads(om.group(1))
        self.assertIsNone(opayload["remaining_start_line"])
        self.assertIsNone(opayload["remaining_end_line"])


class TestBatch1SecretsAndRedactedWriteGuard(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v21_b1_sec_")
        self.root = Path(self.tmpdir.name)

    def tearDown(self):
        server.set_permission_mode(self._orig_mode)
        secrets_guard.register_runtime_mcp_secret("")
        self.tmpdir.cleanup()

    def test_runtime_and_file_mcp_secret_redacted_simultaneously(self):
        fake_secret_file = self.root / ".mcp_secret"
        file_secret = "FileMcpSecretLiteral9876543210AB"
        env_secret = "EnvMcpSecretLiteral1234567890XYZ"
        rt_secret = "RuntimeMcpSecretLiteralABCDEF1234"
        fake_secret_file.write_text(file_secret + "\n", encoding="utf-8")

        with (
            mock.patch.object(secrets_guard, "_MCP_SECRET_FILE", fake_secret_file),
            mock.patch.dict(os.environ, {"MCP_SECRET": env_secret}, clear=False),
        ):
            secrets_guard.register_runtime_mcp_secret(rt_secret)
            sample = f"f={file_secret} e={env_secret} r={rt_secret}"
            redacted = secrets_guard.redact_secrets(sample)
            self.assertNotIn(file_secret, redacted)
            self.assertNotIn(env_secret, redacted)
            self.assertNotIn(rt_secret, redacted)
            self.assertIn(f"{REDACT_TOKEN}:MCP_SECRET]", redacted)

    def test_write_file_and_edit_file_reject_new_redacted_placeholders(self):
        cfg = self.root / "config.env"
        cfg.write_text("API_KEY=real_value_12345\nDEBUG=1\n", encoding="utf-8")

        # write_file creating new file with placeholder MUST be blocked
        new_f = self.root / "bad.env"
        w_new = _run(server.write_file(path=str(new_f), content=f"TOKEN={REDACT_TOKEN}:TOKEN]\n"))
        self.assertIn("安全拦截", w_new)
        self.assertFalse(new_f.exists())

        # write_file overwriting existing file with newly added placeholder MUST be blocked
        w_over = _run(
            server.write_file(path=str(cfg), content=f"API_KEY={REDACT_TOKEN}:API_KEY]\nDEBUG=1\n", overwrite=True)
        )
        self.assertIn("安全拦截", w_over)
        self.assertIn("real_value_12345", cfg.read_text(encoding="utf-8"))

        # edit_file single introducing placeholder MUST be blocked
        e_single = _run(
            server.edit_file(
                path=str(cfg),
                old_text="API_KEY=real_value_12345",
                new_text=f"API_KEY={REDACT_TOKEN}:API_KEY]",
            )
        )
        self.assertIn("安全拦截", e_single)
        self.assertIn("real_value_12345", cfg.read_text(encoding="utf-8"))

        # edit_file batch introducing placeholder MUST abort entire batch
        e_batch = _run(
            server.edit_file(
                path=str(cfg),
                edits=[
                    {"old_text": "DEBUG=1", "new_text": "DEBUG=0"},
                    {"old_text": "API_KEY=real_value_12345", "new_text": f"API_KEY={REDACT_TOKEN}:API_KEY]"},
                ],
            )
        )
        self.assertIn("安全拦截", e_batch)
        self.assertIn("DEBUG=1", cfg.read_text(encoding="utf-8"))

        # Editing a file that ALREADY contains a placeholder without increasing count is allowed
        doc = self.root / "guard_doc.txt"
        doc.write_text(f"pattern={REDACT_TOKEN}:KEY]\nversion=1\nSECRET=real999\n", encoding="utf-8")
        _run(server.read_file(path=str(doc)))
        e_ok = _run(server.edit_file(path=str(doc), old_text="version=1", new_text="version=2"))
        self.assertIn("已修改文件", e_ok)
        self.assertIn("version=2", doc.read_text(encoding="utf-8"))

        # Swap-bypass: removing an existing placeholder while introducing one elsewhere MUST be blocked
        e_swap = _run(
            server.edit_file(
                path=str(doc),
                edits=[
                    {"old_text": f"pattern={REDACT_TOKEN}:KEY]", "new_text": "pattern=clean"},
                    {"old_text": "SECRET=real999", "new_text": f"SECRET={REDACT_TOKEN}:SECRET]"},
                ],
            )
        )
        self.assertIn("安全拦截", e_swap)
        self.assertIn("SECRET=real999", doc.read_text(encoding="utf-8"))


class TestBatch1OutlineAndDiffSymbolSummary(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v21_b1_out_")
        self.root = Path(self.tmpdir.name)

    def tearDown(self):
        server.set_permission_mode(self._orig_mode)
        self.tmpdir.cleanup()

    def test_outline_always_includes_lstart_lend_and_multiline_sig(self):
        py_f = self.root / "one_liner.py"
        py_f.write_text("def tiny(): return 1\n", encoding="utf-8")
        out = _run(server.read_file(path=str(py_f), mode="outline"))
        self.assertIn("(L1-L1)", out)

        swift_f = self.root / "Multi.swift"
        swift_f.write_text(
            "struct Foo {\n"
            "    func longSig(\n"
            "        a: Int,\n"
            "        b: Int,\n"
            "        c: Int,\n"
            "        d: Int,\n"
            "        e: Int,\n"
            "        f: Int,\n"
            "        g: Int,\n"
            "        h: Int\n"
            "    ) -> Int {\n"
            "        return a + b\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        lang, syms, _ = code_outline.extract_outline(swift_f, swift_f.read_text(encoding="utf-8"))
        self.assertEqual(lang, "swift")
        fn_sym = next(s for s in syms if s.name == "longSig")
        self.assertEqual((fn_sym.start_line, fn_sym.end_line), (2, 13))

    def test_large_diff_includes_symbol_summary_and_small_diff_omits_it(self):
        py_f = self.root / "service.py"
        old_lines = [
            "class Worker:",
            "    def run(self):",
            "        total = 0",
            "        return total",
            "",
        ]
        py_f.write_text("\n".join(old_lines), encoding="utf-8")
        _run(server.read_file(path=str(py_f)))
        with mock.patch.dict(os.environ, {"MCP_REDTEAM_ENABLED": "0"}):
            _run(
                server.work_gate(
                    action="submit_plan",
                    goal="unit test large diff",
                    current_state="read demo.py",
                    alternatives="single edit",
                    sibling_scan="N/A: isolated unit test",
                    planned_files=[str(py_f)],
                    verify_plan="unittest",
                )
            )

        # Small 1-line edit -> NO [SYMBOL SUMMARY]
        small_res = _run(
            server.edit_file(path=str(py_f), old_text="total = 0", new_text="total = 1")
        )
        self.assertNotIn("[SYMBOL SUMMARY]", small_res)

        # Large edit (>= 20 diff lines) modifying Worker.run and adding helper_fn -> HAS [SYMBOL SUMMARY]
        expanded = "\n".join(
            [
                "        total = 1",
                *[f"        total += {i}" for i in range(1, 18)],
                "        return total",
                "",
                "def helper_fn(v):",
                "    return v * 2",
            ]
        )
        large_res = _run(
            server.edit_file(
                path=str(py_f),
                old_text="        total = 1\n        return total",
                new_text=expanded,
            )
        )
        self.assertIn("[SYMBOL SUMMARY]", large_res)
        self.assertIn("modified: Worker.run", large_res)
        self.assertIn("added: helper_fn", large_res)

        # Regression: hunk containing deleted '--' line ('---') or added '++' line ('+++') must not drift line numbers
        fake_diff = [
            "--- a/demo.js",
            "+++ b/demo.js",
            "@@ -1,3 +1,3 @@",
            "---old_comment",
            "+++counter;",
            " keep1",
            " keep2",
        ]
        rem_lns, add_lns = code_outline._extract_changed_lines_from_unified_diff(fake_diff)
        self.assertEqual(rem_lns, [1])
        self.assertEqual(add_lns, [1])


class TestBatch1PreflightAndAsgiSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v21_b1_sec2_")
        self.root = Path(self.tmpdir.name)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_inspect_project_deterministic_preflight(self):
        (self.root / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
        (self.root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        wf_dir = self.root / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text("name: CI\n", encoding="utf-8")
        (wf_dir / "release.yaml").write_text("name: Release\n", encoding="utf-8")

        subprocess.run(["git", "init", "-q"], cwd=str(self.root), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(self.root), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.root), check=True)
        subprocess.run(["git", "add", "package.json"], cwd=str(self.root), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(self.root), check=True)
        # Create 1 staged, 1 untracked
        (self.root / "staged.txt").write_text("s\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged.txt"], cwd=str(self.root), check=True)

        # Modify tracked file without staging (leading space in ` M package.json` must be preserved)
        (self.root / "package.json").write_text('{"name":"demo-mod"}\n', encoding="utf-8")

        out = _run(server.inspect_project(path=str(self.root)))
        self.assertIn("## 确定性预检", out)
        self.assertIn("package.json", out)
        self.assertIn("pnpm-lock.yaml", out)
        self.assertIn("ci.yml, release.yaml", out)
        self.assertIn("Git 脏状态：脏", out)
        self.assertIn("暂存 1 / 未暂存 1", out)

    def test_middleware_constant_time_mcp_secret_and_body_cap(self):
        async def _echo_app(scope, receive, send):
            chunks = []
            while True:
                msg = await receive()
                chunks.append(msg.get("body", b""))
                if not msg.get("more_body", False):
                    break
            body = b"OK:" + str(sum(len(c) for c in chunks)).encode("ascii")
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-length", str(len(body)).encode("ascii"))],
                }
            )
            await send({"type": "http.response.body", "body": body})

        async def _swallow_app(scope, receive, send):
            try:
                while True:
                    msg = await receive()
                    if not msg.get("more_body", False):
                        break
            except Exception:
                await send({"type": "http.response.start", "status": 500, "headers": []})
                await send({"type": "http.response.body", "body": b"500"})

        async def _call(mw, path, *, client="127.0.0.1", headers=None, chunks=None):
            sent = []
            queue = list(chunks or [b""])

            async def receive():
                if queue:
                    c = queue.pop(0)
                    return {"type": "http.request", "body": c, "more_body": bool(queue)}
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                sent.append(msg)

            scope = {
                "type": "http",
                "method": "POST",
                "path": path,
                "client": (client, 54321),
                "headers": headers or [],
            }
            await mw(scope, receive, send)
            status = next(m["status"] for m in sent if m["type"] == "http.response.start")
            body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            return status, body

        mw = server._LanReadOnlyGateMiddleware(_echo_app, mcp_path="/mcp/SuperSecretKey1234567890abcdef", max_body_bytes=2048)

        # Wrong secret on loopback -> 404
        st, _ = _run(_call(mw, "/mcp/WrongSecretKey1234567890abcdef"))
        self.assertEqual(st, 404)

        # Wrong secret via Tunnel -> 403
        st, _ = _run(
            _call(mw, "/mcp/WrongSecretKey1234567890abcdef", headers=[(b"cf-connecting-ip", b"1.2.3.4")])
        )
        self.assertEqual(st, 403)

        # Exact secret via Tunnel -> 200
        st, body = _run(
            _call(
                mw,
                "/mcp/SuperSecretKey1234567890abcdef",
                headers=[(b"cf-connecting-ip", b"1.2.3.4"), (b"content-length", b"5")],
                chunks=[b"hello"],
            )
        )
        self.assertEqual(st, 200)
        self.assertEqual(body, b"OK:5")

        # Content-Length > limit -> 413
        st, _ = _run(
            _call(
                mw,
                "/mcp/SuperSecretKey1234567890abcdef",
                headers=[(b"content-length", b"9999")],
                chunks=[b"a" * 10],
            )
        )
        self.assertEqual(st, 413)

        # Malformed Content-Length -> 400
        st, _ = _run(
            _call(
                mw,
                "/mcp/SuperSecretKey1234567890abcdef",
                headers=[(b"content-length", b"abc")],
            )
        )
        self.assertEqual(st, 400)

        # Conflicting Content-Length headers -> 400
        st, _ = _run(
            _call(
                mw,
                "/mcp/SuperSecretKey1234567890abcdef",
                headers=[(b"content-length", b"10"), (b"content-length", b"20")],
            )
        )
        self.assertEqual(st, 400)

        # Chunked streaming body > limit -> 413 (even when downstream swallows exceptions into 500)
        mw_swallow = server._LanReadOnlyGateMiddleware(
            _swallow_app, mcp_path="/mcp/SuperSecretKey1234567890abcdef", max_body_bytes=2048
        )
        st, _ = _run(
            _call(
                mw_swallow,
                "/mcp/SuperSecretKey1234567890abcdef",
                chunks=[b"x" * 1500, b"y" * 1000],
            )
        )
        self.assertEqual(st, 413)

        # If response already started before body overflow, _BodyTooLargeError MUST propagate
        async def _stream_after_start(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            while True:
                msg = await receive()
                if not msg.get("more_body", False):
                    break

        mw_started = server._LanReadOnlyGateMiddleware(
            _stream_after_start, mcp_path="/mcp/SuperSecretKey1234567890abcdef", max_body_bytes=1024
        )
        with self.assertRaises(server._BodyTooLargeError):
            _run(
                _call(
                    mw_started,
                    "/mcp/SuperSecretKey1234567890abcdef",
                    chunks=[b"a" * 800, b"b" * 800],
                )
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
