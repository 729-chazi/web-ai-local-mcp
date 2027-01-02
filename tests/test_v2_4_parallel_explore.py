"""v2.4: parallel accounts, multi-turn repo exploration, whole-rotation retry, multi-screen capture."""

import argparse
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import headless_resume

REPO_ROOT = Path(__file__).resolve().parent.parent

# A stand-in worker: answers each command after the delay it asks for, so replies come back out of order.
_FAKE_WORKER = textwrap.dedent(
    """
    import json, sys, threading, time
    lock = threading.Lock()
    def handle(req):
        time.sleep(float(req.get("delay", 0)))
        if req.get("cmd") == "die":
            import os; os._exit(3)
        with lock:
            sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "echo": req.get("tag")}) + "\\n")
            sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if line:
            threading.Thread(target=handle, args=(json.loads(line),), daemon=True).start()
    """
)


def _load_cli(real_rules: bool = False):
    spec = importlib.util.spec_from_file_location("delegate_cli_v24", REPO_ROOT / "scripts" / "delegate-to-gemini.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._read_manual_round_limit = lambda: None
    mod._append_round_audit = lambda *a, **k: None
    if not real_rules:
        mod._configured_rule_files = lambda: []  # 不读开发机 .env 里的全局规则文件
    return mod


class TestWorkerRpcMultiplexing(unittest.TestCase):
    def setUp(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _FAKE_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )

    def tearDown(self):
        try:
            self.proc.kill()
            self.proc.wait(timeout=2)
        except Exception:
            pass
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except Exception:
                pass

    def test_two_calls_overlap_and_get_their_own_replies(self):
        results = {}

        def call(tag, delay):
            results[tag] = headless_resume._worker_rpc(
                {"cmd": "aistudio_web", "tag": tag, "delay": delay}, 10.0, proc=self.proc
            )

        t0 = time.monotonic()
        threads = [threading.Thread(target=call, args=("slow", 1.2)), threading.Thread(target=call, args=("fast", 0.2))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.monotonic() - t0
        self.assertEqual(results["slow"]["echo"], "slow")
        self.assertEqual(results["fast"]["echo"], "fast")
        self.assertLess(elapsed, 2.0, "两个号的任务应同时跑，而不是排队相加")

    def test_timeout_leaves_worker_alive_and_dead_worker_fails_fast(self):
        with self.assertRaises(TimeoutError):
            headless_resume._worker_rpc({"cmd": "x", "delay": 2}, 0.3, proc=self.proc)
        self.assertIsNone(self.proc.poll(), "超时不能杀掉工作进程：别的号可能正在里面跑")
        t0 = time.monotonic()
        with self.assertRaises(RuntimeError):
            headless_resume._worker_rpc({"cmd": "die"}, 10.0, proc=self.proc)
        self.assertLess(time.monotonic() - t0, 5.0)


class TestBusyAccountsAndRetry(unittest.TestCase):
    def setUp(self):
        headless_resume._AISTUDIO_BUSY.clear()
        headless_resume._AISTUDIO_SESSIONS.clear()
        headless_resume._SOFT_COOLDOWN.clear()

    def tearDown(self):
        headless_resume._AISTUDIO_BUSY.clear()
        headless_resume._AISTUDIO_SESSIONS.clear()
        headless_resume._SOFT_COOLDOWN.clear()

    def test_idle_accounts_go_first(self):
        headless_resume._AISTUDIO_BUSY["acct-3"] = 1
        self.assertEqual(headless_resume._order_by_idle(["acct-3", "acct-1", "acct-2"]), ["acct-1", "acct-2", "acct-3"])

    def test_concurrent_tasks_take_different_accounts(self):
        seen = []
        gate = threading.Event()

        def fake_single(*, acct, clean_prompt, attachments, model, thinking, timeout_seconds, keep_session=False):
            seen.append(acct)
            gate.wait(2)
            return {"ok": True, "text": "{}", "account_id": acct}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1,acct-2"}), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=fake_single
        ):
            threads = [
                threading.Thread(target=headless_resume.run_aistudio_web_task, kwargs={"prompt_text": f"p{i}"})
                for i in range(3)
            ]
            for t in threads:
                t.start()
                time.sleep(0.15)
            gate.set()
            for t in threads:
                t.join()
        self.assertEqual(sorted(seen), ["acct-1", "acct-2", "acct-3"])
        self.assertEqual(headless_resume._AISTUDIO_BUSY, {})

    def test_all_accounts_flaky_get_one_more_full_rotation(self):
        calls = []

        def fake_single(*, acct, clean_prompt, attachments, model, thinking, timeout_seconds, keep_session=False):
            calls.append(acct)
            if len(calls) <= 2:
                return {"ok": False, "reason": "ui_not_ready", "error": "no composer", "account_id": acct}
            return {"ok": True, "text": "{}", "account_id": acct}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=fake_single
        ):
            res = headless_resume.run_aistudio_web_task(prompt_text="review", timeout_seconds=600)
        self.assertTrue(res["ok"])
        self.assertEqual(calls, ["acct-3", "acct-1", "acct-3"])
        self.assertEqual([a["status"] for a in res["attempts"]], ["failed", "failed", "ok"])

    def test_quota_on_every_account_is_not_retried(self):
        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}), mock.patch.object(
            headless_resume,
            "_run_aistudio_web_single",
            side_effect=lambda **kw: {"ok": False, "reason": "quota_exceeded", "account_id": kw["acct"], "submission_state": "rejected"},
        ), mock.patch.object(headless_resume, "_mark_aistudio_account_exhausted_today"):
            res = headless_resume.run_aistudio_web_task(prompt_text="review", timeout_seconds=600)
        self.assertEqual(res["reason"], "quota_exceeded")
        self.assertEqual(len(res["attempts"]), 2)

    def test_kept_session_holds_account_until_closed(self):
        live = mock.Mock()
        live.poll.return_value = None
        with mock.patch.object(headless_resume, "_WORKER_PROC", live), mock.patch.dict(
            os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3,acct-1"}
        ), mock.patch.object(
            headless_resume,
            "_run_aistudio_web_single",
            side_effect=lambda **kw: {"ok": True, "text": "{}", "session_id": "s-1", "account_id": kw["acct"], "_proc": live},
        ):
            res = headless_resume.run_aistudio_web_task(prompt_text="review", keep_session=True)
        self.assertEqual(res["session_id"], "s-1")
        self.assertEqual(headless_resume._AISTUDIO_BUSY.get("acct-3"), 1)
        self.assertEqual(headless_resume._order_by_idle(["acct-3", "acct-1"]), ["acct-1", "acct-3"])

        with mock.patch.object(headless_resume, "_worker_rpc", return_value={"ok": True, "text": "more", "id": "x"}):
            fu = headless_resume.aistudio_followup(session_id="s-1", prompt_text="here are the files")
        self.assertTrue(fu["ok"])
        self.assertEqual(fu["account_id"], "acct-3")

        with mock.patch.object(headless_resume, "_worker_rpc", return_value={"ok": True, "closed": True}):
            headless_resume.aistudio_close_session(session_id="s-1")
        self.assertEqual(headless_resume._AISTUDIO_BUSY, {})
        gone = headless_resume.aistudio_followup(session_id="s-1", prompt_text="again")
        self.assertEqual(gone["reason"], "session_gone")

    def test_worker_death_frees_kept_sessions(self):
        dead = mock.Mock()
        dead.poll.return_value = 1
        headless_resume._AISTUDIO_SESSIONS["s-2"] = {"account_id": "acct-2", "last_used": time.monotonic(), "proc": dead}
        headless_resume._AISTUDIO_BUSY["acct-2"] = 1
        self.assertEqual(headless_resume._order_by_idle(["acct-2", "acct-1"]), ["acct-2", "acct-1"])
        self.assertEqual(headless_resume._AISTUDIO_BUSY, {})
        res = headless_resume.aistudio_followup(session_id="s-2", prompt_text="x")
        self.assertEqual(res["reason"], "session_gone")

    def test_reservation_is_atomic_and_explicit_dead_proc_is_not_replaced(self):
        picks = []
        barrier = threading.Barrier(3)

        def grab():
            barrier.wait()
            picks.append(headless_resume._reserve_next_account(["acct-3", "acct-1", "acct-2"]))

        threads = [threading.Thread(target=grab) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(picks), ["acct-1", "acct-2", "acct-3"])
        dead = mock.Mock()
        dead.poll.return_value = 0
        with mock.patch.object(headless_resume, "_ensure_worker_locked") as spawn:
            with self.assertRaises(RuntimeError):
                headless_resume._worker_rpc({"cmd": "x"}, 1.0, proc=dead)
        spawn.assert_not_called()

    def test_login_close_clears_that_accounts_sessions(self):
        headless_resume._AISTUDIO_SESSIONS["s-9"] = {"account_id": "acct-1", "last_used": time.monotonic(), "proc": None}
        headless_resume._AISTUDIO_BUSY["acct-1"] = 1
        live = mock.Mock()
        live.poll.return_value = None
        with tempfile.TemporaryDirectory() as cfg, mock.patch.object(
            headless_resume, "_WATCHER_CONFIG_DIR", Path(cfg)
        ), mock.patch.object(headless_resume, "_WORKER_PROC", live), mock.patch.object(
            headless_resume, "_worker_rpc", return_value={"ok": True}
        ), mock.patch.object(headless_resume, "_find_chrome_binary", return_value="/bin/true"), mock.patch.object(
            headless_resume, "_is_profile_locked_by_live_process", return_value=True
        ):
            headless_resume.launch_watcher_login("acct-1")
        self.assertEqual(headless_resume._AISTUDIO_SESSIONS, {})
        self.assertEqual(headless_resume._AISTUDIO_BUSY, {})

    def test_guard_is_checked_under_the_write_lock(self):
        live = mock.Mock()
        live.poll.return_value = None
        with headless_resume._login_window("acct-2"):
            with self.assertRaises(headless_resume._AccountBusy):
                headless_resume._worker_rpc({"cmd": "x"}, 1.0, proc=live, guard_account="acct-2")
        live.stdin.write.assert_not_called()

    def test_session_not_kept_when_login_opened_during_the_task(self):
        live = mock.Mock()
        live.poll.return_value = None

        def single(**kw):
            with headless_resume._login_window(kw["acct"]):
                pass  # 任务进行中有人开过登录窗口，关掉了这个号的浏览器
            return {"ok": True, "text": "{}", "session_id": "s-7", "account_id": kw["acct"], "_proc": live}

        with mock.patch.dict(os.environ, {"MCP_AISTUDIO_ACCOUNTS": "acct-3"}), mock.patch.object(
            headless_resume, "_run_aistudio_web_single", side_effect=single
        ):
            res = headless_resume.run_aistudio_web_task(prompt_text="review", keep_session=True)
        self.assertTrue(res["ok"])
        self.assertNotIn("session_id", res)
        self.assertEqual(headless_resume._AISTUDIO_SESSIONS, {})
        self.assertEqual(headless_resume._AISTUDIO_BUSY, {})

    def test_login_window_blocks_the_account(self):
        with headless_resume._login_window("acct-1"):
            res = headless_resume._run_aistudio_web_single(
                acct="acct-1", clean_prompt="p", attachments=[], model="Pro", thinking="high", timeout_seconds=30
            )
        self.assertEqual(res["reason"], "account_busy")


class TestRepoTools(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "src").mkdir()
        (self.root / "src" / "a.py").write_text("".join(f"line {i}\n" for i in range(1, 901)), encoding="utf-8")
        (self.root / "src" / "b.py").write_text("def handle_add_plan():\n    pass\n", encoding="utf-8")
        (self.root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "src"], cwd=self.root, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=self.root, check=True
        )
        self.tools = self.cli.delegate_explore.RepoTools(
            self.root, is_sensitive=self.cli._is_sensitive_path_local, redact=lambda t: t
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_is_numbered_and_capped(self):
        out = self.tools.read({"path": "src/a.py", "start": 10, "end": 2000})
        self.assertIn("   10  line 10", out)
        self.assertIn("lines 10-409 of 900", out)

    def test_escape_and_sensitive_paths_are_refused(self):
        text, summary = self.tools.run(
            [
                {"tool": "read", "path": "../../etc/passwd"},
                {"tool": "read", "path": ".env"},
                {"tool": "rm", "path": "src"},
            ]
        )
        self.assertEqual(text.count("ERROR:"), 3)
        self.assertTrue(all(s.endswith("(error)") for s in summary))
        self.assertTrue((self.root / "src").exists())

    def test_grep_ls_and_git(self):
        self.assertIn("src/b.py:1:def handle_add_plan", self.tools.grep({"pattern": "handle_add_plan"}))
        self.assertIn("a.py", self.tools.ls({"path": "src"}))
        self.assertNotIn(".env", self.tools.ls({"path": "."}))
        self.assertIn("init", self.tools.git_log({}))
        with self.assertRaises(ValueError):
            self.tools.git_show({"rev": "--output=/tmp/x"})

    def test_review_fixes_symlink_git_internals_bounds_and_redaction(self):
        outside = Path(self.tmp.name).parent / f"outside-{os.getpid()}.txt"
        outside.write_text("leak-me\n", encoding="utf-8")
        try:
            (self.root / "src" / "link.txt").symlink_to(outside)
            plain = self.cli.delegate_explore.RepoTools(
                self.root, is_sensitive=self.cli._is_sensitive_path_local, redact=lambda t: t
            )
            plain._is_git = False
            self.assertNotIn("leak-me", plain.grep({"pattern": "leak"}))
            text, _ = self.tools.run([{"tool": "read", "path": "src/link.txt"}])
            self.assertIn("ERROR", text)
        finally:
            outside.unlink()
        text, _ = self.tools.run(
            [
                {"tool": "read", "path": ".git/config"},
                {"tool": "read", "path": "src/b.py", "start": 99},
                {"tool": "read", "path": "src/b.py", "start": [1]},
                {"tool": "grep", "pattern": "("},
                {"tool": "git_show", "rev": "HEAD~5..HEAD"},
            ]
        )
        self.assertEqual(text.count("ERROR:"), 4)
        self.assertIn("past the end", text)
        blob = subprocess.run(["git", "rev-parse", "HEAD:src/b.py"], cwd=self.root, capture_output=True, text=True).stdout.strip()
        with self.assertRaises(ValueError):
            self.tools.git_show({"rev": blob})
        # 先打码再截断：跨越截断点的密钥也要被认出来
        secret = "sk-" + "A" * 40
        redacting = self.cli.delegate_explore.RepoTools(
            self.root, is_sensitive=self.cli._is_sensitive_path_local, redact=lambda t: t.replace(secret, "[X]")
        )
        # 让密钥正好跨在 40 KiB 截断点上：表头 26 字节 + 两行行号前缀 14 字节 + 换行 1 字节，密钥从截断点前 20 字节开始
        filler = "x" * (self.cli.delegate_explore.MAX_ITEM_BYTES - 26 - 15 - 20)
        (self.root / "src" / "big.py").write_text(filler + "\n" + secret + "\n", encoding="utf-8")
        text, _ = redacting.run([{"tool": "read", "path": "src/big.py"}])
        self.assertNotIn("sk-AAAA", text)

    def test_git_show_withholds_sensitive_patch(self):
        (self.root / "id_rsa").write_text("PRIVATE\n", encoding="utf-8")
        (self.root / "src" / "c.py").write_text("ok = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "-f", "id_rsa", "src/c.py"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "two"], cwd=self.root, check=True)
        out = self.tools.git_show({"rev": "HEAD"})
        self.assertIn("ok = 1", out)
        self.assertNotIn("PRIVATE", out)

    def test_ls_hides_bad_symlinks(self):
        (self.root / "src" / "loop").symlink_to(self.root / "src" / "loop")
        (self.root / "src" / "out").symlink_to("/etc")
        (self.root / "src" / "gitcfg").symlink_to(self.root / ".git" / "config")
        (self.root / "src" / "dangling").symlink_to(self.root / "src" / "missing.py")
        listing = self.tools.ls({"path": "src"})
        for name in ("loop", "out", "gitcfg", "dangling"):
            self.assertNotIn(name, listing)
        self.assertIn("a.py", listing)

    def test_root_glob_grep_and_diff_header_with_spaces(self):
        self.assertIn("src/b.py:1:", self.tools.grep({"pattern": "handle_add_plan", "glob": "*.py"}))
        ex = self.cli.delegate_explore
        self.assertEqual(ex._diff_header_paths("diff --git a/my dir/id_rsa b/my dir/id_rsa"), ["my dir/id_rsa"])
        self.assertIn("new.env", ex._diff_header_paths("diff --git a/old b/new.env"))
        self.assertEqual(ex._diff_header_paths('diff --git "a/x\\"y.pem" "b/x\\"y.pem"'), ['x"y.pem', 'x"y.pem'])
        self.assertIsNone(ex._diff_header_paths('diff --git "a/broken'))
        self.assertIsNone(ex._diff_header_paths('diff --git a/my dir/foo.txt "b/dir/a\\"b/.env"'))
        self.assertIsNone(ex._diff_header_paths("diff --git id_rsa id_rsa"))

    def test_request_block_vs_final_report(self):
        ex = self.cli.delegate_explore
        self.assertEqual(ex.extract_requests({"requests": [{"tool": "read", "path": "a"}]})[0]["tool"], "read")
        self.assertIsNone(ex.extract_requests({"status": "passed", "requests": [{"tool": "read"}]}))
        self.assertIsNone(ex.extract_requests({"requests": []}))


class TestCliExploreLoop(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "app.py").write_text("def total():\n    return 41 + 1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _args(self, rounds):
        return argparse.Namespace(
            host="127.0.0.1", port=8765, test_cmd="", auto_context=False, max_auto_context=0, mode="review",
            account="", thinking="high", timeout=60.0, base="", path=[], explore_rounds=rounds,
        )

    def test_reviewer_reads_a_file_then_answers(self):
        calls = []
        replies = [
            (200, {"ok": True, "session_id": "s-9", "account_id": "acct-1",
                   "text": json.dumps({"requests": [{"tool": "read", "path": "app.py"}], "why": "check total"})}),
            (200, {"ok": True, "account_id": "acct-1",
                   "text": json.dumps({"status": "passed", "summary": "total is fine", "tests_passed": True})}),
            (200, {"ok": True, "closed": True}),
        ]

        def fake_http(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            calls.append((url, payload))
            return replies.pop(0)

        with mock.patch.object(self.cli, "_http_json", side_effect=fake_http):
            code, out = self.cli._run_aistudio_web(
                args=self._args(3), prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertEqual(out["explored"], ["read app.py"])
        self.assertTrue(calls[0][1]["keep_session"])
        self.assertIn("read-only repo tools", calls[0][1]["prompt"])
        self.assertTrue(calls[1][0].endswith("/aistudio-web/followup"))
        self.assertIn("return 41 + 1", calls[1][1]["prompt"])
        self.assertTrue(calls[2][0].endswith("/aistudio-web/close"))

    def test_lost_session_replays_findings_in_a_new_chat(self):
        calls = []
        replies = [
            (200, {"ok": True, "session_id": "s-1", "text": json.dumps({"requests": [{"tool": "read", "path": "app.py"}]})}),
            (502, {"ok": False, "reason": "session_gone", "error": "gone"}),
            (200, {"ok": True, "text": json.dumps({"status": "failed", "summary": "off by one", "mediums": ["app.py:2 x"]}),
                   "attempts": [{"account_id": "acct-2", "status": "failed", "reason": "timeout"}, {"account_id": "acct-1", "status": "ok"}]}),
        ]

        def fake_http(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            calls.append((url, payload))
            return replies.pop(0)

        with mock.patch.object(self.cli, "_http_json", side_effect=fake_http):
            code, out = self.cli._run_aistudio_web(
                args=self._args(3), prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(out["status"], "failed")
        self.assertEqual(len(calls), 3, "会话丢了以后不再去关它")
        self.assertFalse(calls[2][1]["keep_session"])
        self.assertEqual(out["rotations"], [{"account_id": "acct-2", "status": "failed", "reason": "timeout"}])
        self.assertIn("return 41 + 1", calls[2][1]["prompt"])

    def test_no_verdict_after_last_round_forces_one_more_turn_then_reports_incomplete(self):
        req = json.dumps({"requests": [{"tool": "read", "path": "app.py"}]})
        replies = [
            (200, {"ok": True, "session_id": "s-3", "text": req}),
            (200, {"ok": True, "text": req}),
            (200, {"ok": True, "text": "thinking {\"a\": 1} still not done"}),
            (200, {"ok": True, "closed": True}),
        ]
        calls = []

        def fake_http(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            calls.append((url, payload))
            return replies.pop(0)

        with mock.patch.object(self.cli, "_read_manual_round_limit", return_value=1), \
             mock.patch.object(self.cli, "_http_json", side_effect=fake_http):
            code, out = self.cli._run_aistudio_web(
                args=self._args(None), prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertEqual(out["explore_limit_hit"], "rounds")
        self.assertFalse(out["review_complete"])
        self.assertIn('"unchecked"', calls[2][1]["prompt"])
        self.assertTrue(calls[3][0].endswith("/close"))

    def test_timeout_during_exploration_stops_without_replay(self):
        calls = []
        replies = [
            (200, {"ok": True, "session_id": "s-4", "text": json.dumps({"requests": [{"tool": "read", "path": "app.py"}]}),
                   "attempts": [{"account_id": "acct-3", "status": "failed", "reason": "ui_not_ready"},
                                {"account_id": "acct-1", "status": "ok"}]}),
            (502, {"ok": False, "reason": "timeout", "error": "slow"}),
            (200, {"ok": True, "closed": True}),
        ]

        def fake_http(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            calls.append((url, payload))
            return replies.pop(0)

        with mock.patch.object(self.cli, "_http_json", side_effect=fake_http):
            rc, out = self.cli._run_aistudio_web(
                args=self._args(3), prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertEqual(rc, self.cli.EXIT_FAILED)
        self.assertEqual(out["explore_limit_hit"], "time")
        self.assertFalse(out["review_complete"])
        self.assertTrue(any("app.py" in item and "unconfirmed" in item for item in out["unchecked"]))
        self.assertEqual([c[0].rsplit("/", 1)[-1] for c in calls], ["aistudio-web", "followup", "close"])
        self.assertLessEqual(calls[1][1]["timeout_seconds"], 60.0, "追问只能用剩下的时间")

    def test_rotations_reported_and_retry_reuses_test_result(self):
        reply = {"ok": True, "text": json.dumps({"status": "passed", "summary": "ok"}),
                 "attempts": [{"account_id": "acct-3", "status": "failed", "reason": "ui_not_ready"},
                              {"account_id": "acct-1", "status": "ok"}]}
        args = self._args(0)
        args.test_cmd = "true"
        with mock.patch.object(self.cli, "_http_json", return_value=(200, reply)), mock.patch.object(
            self.cli, "_run_local_test_cmd", return_value=(True, 0, "ok")
        ) as tests:
            for _ in range(2):
                code, out = self.cli._run_aistudio_web(
                    args=args, prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                    model="Pro", http_opener=None, secret="", extra_secrets=[],
                )
        self.assertEqual(tests.call_count, 1)
        self.assertEqual(out["rotations"], [{"account_id": "acct-3", "status": "failed", "reason": "ui_not_ready"}])
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            self.cli._emit_output(out, "text")
        self.assertIn("rotation=acct-3:failed:ui_not_ready", buf.getvalue())

    def test_requests_block_after_prose_with_braces_is_recognised(self):
        text = 'I will check {"x": 1} first.\n{"requests": [{"tool": "ls", "path": "."}]}'
        self.assertIn("requests", self.cli._extract_json_object_from_text(text))

    def test_manual_zero_rounds_keeps_the_old_single_shot_path(self):
        with mock.patch.object(self.cli, "_read_manual_round_limit", return_value=0), mock.patch.object(
            self.cli, "_http_json",
            return_value=(200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "ok"})}),
        ) as http:
            self.cli._run_aistudio_web(
                args=self._args(0), prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        payload = http.call_args.kwargs["payload"]
        self.assertFalse(payload["keep_session"])
        self.assertNotIn("read-only repo tools", payload["prompt"])


class TestRuleFiles(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli(real_rules=True)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        (self.root / "AGENTS.md").write_text("# Project rules\n- 颜色只取设计令牌\n", encoding="utf-8")
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.global_rule = Path(self.tmp.name) / "team-rules.md"
        self.global_rule.write_text("# Team rules\n- 中文界面禁中英混排\n", encoding="utf-8")
        (Path(self.tmp.name) / ".env").write_text("SECRET=1\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_project_then_global_rules_and_sensitive_refused(self):
        env_file = str(Path(self.tmp.name) / ".env")
        with mock.patch.object(self.cli, "_configured_rule_files", return_value=[str(self.global_rule), env_file]):
            text, labels = self.cli._rules_section(self.root, [])
        self.assertEqual(labels[0], "project: AGENTS.md")
        self.assertTrue(labels[1].startswith("global: "))
        self.assertEqual(len(labels), 2, "敏感文件不能当规则发出去")
        self.assertLess(text.index("颜色只取设计令牌"), text.index("中文界面禁中英混排"))
        self.assertNotIn("SECRET=1", text)
        off, none = self.cli._rules_section(self.root, [], enabled=False)
        self.assertEqual((off, none), ("", []))

    def test_env_var_wins_and_big_file_is_capped(self):
        big = Path(self.tmp.name) / "big.md"
        big.write_text("r" * (self.cli.MAX_RULE_FILE_BYTES + 5000), encoding="utf-8")
        with mock.patch.dict(os.environ, {"DELEGATE_RULE_FILES": os.pathsep.join([str(big), str(self.global_rule)])}):
            self.assertEqual(self.cli._configured_rule_files(), [str(big), str(self.global_rule)])
            text, labels = self.cli._rules_section(self.root, [])
        self.assertEqual(len(labels), 3)
        self.assertLess(len(text.encode("utf-8")), self.cli.MAX_RULES_TOTAL_BYTES + 4096)

    def test_env_file_fallback_is_read_from_repo_then_home(self):
        repo = Path(self.tmp.name) / "repo"
        home = Path(self.tmp.name) / "home"
        (home / ".web-ai-local-mcp").mkdir(parents=True)
        repo.mkdir()
        (home / ".web-ai-local-mcp" / ".env").write_text(f"DELEGATE_RULE_FILES={self.global_rule}\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "DELEGATE_RULE_FILES"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(self.cli, "_REPO_ROOT", repo), mock.patch.object(
            self.cli.Path, "home", return_value=home
        ):
            self.assertEqual(self.cli._configured_rule_files(), [str(self.global_rule)])
            (repo / ".env").write_text("DELEGATE_RULE_FILES=/repo-first.md\n", encoding="utf-8")
            self.assertEqual(self.cli._configured_rule_files(), ["/repo-first.md"])

    def test_git_root_rules_from_a_subdirectory_use_relative_labels(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        sub = self.root / "pkg"
        sub.mkdir()
        with mock.patch.object(self.cli, "_configured_rule_files", return_value=[]):
            _text, labels = self.cli._rules_section(sub, [])
        self.assertEqual(labels, [f"project: {os.path.join('..', 'AGENTS.md')}"])

    def test_web_path_and_text_output_report_rules(self):
        args = argparse.Namespace(
            host="127.0.0.1", port=8765, test_cmd="", auto_context=False, max_auto_context=0, mode="review",
            account="", thinking="high", timeout=60.0, base="", path=[], no_rules=False, explore_rounds=None,
            test_output_file="", test_exit_code=None,
        )
        web_reply = {"ok": True, "model": "Pro", "text": json.dumps({"status": "passed", "summary": "ok"})}
        with mock.patch.object(self.cli, "_configured_rule_files", return_value=[]), mock.patch.object(
            self.cli, "_http_json", return_value=(200, web_reply)
        ) as http:
            _code, out = self.cli._run_aistudio_attempt(
                args=args, prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[], run_id="test-rules-1",
            )
        self.assertIn("颜色只取设计令牌", json.dumps(http.call_args.kwargs.get("payload") or http.call_args.args, ensure_ascii=False))
        self.assertEqual(out["rules"], ["project: AGENTS.md"])
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            self.cli._emit_output(out, "text")
        self.assertIn("rules=project: AGENTS.md", buf.getvalue())

    def test_project_rule_symlink_outside_is_refused_and_fences_hold(self):
        outside = Path(self.tmp.name) / "outside.md"
        outside.write_text("leak\n", encoding="utf-8")
        (self.root / "AGENTS.md").unlink()
        (self.root / "AGENTS.md").symlink_to(outside)
        (self.root / "CLAUDE.md").write_text("````\ninner ``` fence\n````\n", encoding="utf-8")
        with mock.patch.object(self.cli, "_configured_rule_files", return_value=[]):
            text, labels = self.cli._rules_section(self.root, [])
        self.assertEqual(labels, ["project: CLAUDE.md"])
        self.assertNotIn("leak", text)
        fence = re.search(r"(`{3,})markdown", text).group(1)
        self.assertGreater(len(fence), 4, "外层围栏要比文件里最长的反引号串还长")

    def test_budget_overflow_is_reported(self):
        big = Path(self.tmp.name) / "big2.md"
        big.write_text("r" * (self.cli.MAX_RULE_FILE_BYTES - 100), encoding="utf-8")
        files = [str(big)] * 1
        extra = []
        for i in range(3):
            p = Path(self.tmp.name) / f"b{i}.md"
            p.write_text("s" * (self.cli.MAX_RULE_FILE_BYTES - 100), encoding="utf-8")
            extra.append(str(p))
        with mock.patch.object(self.cli, "_configured_rule_files", return_value=files + extra):
            text, labels = self.cli._rules_section(self.root, [])
        self.assertIn("omitted", text)
        self.assertTrue(any("omitted" in lab for lab in labels))

    def test_reviewer_prompt_carries_rules_and_report_lists_them(self):
        args = argparse.Namespace(
            host="127.0.0.1", port=8765, test_cmd="", auto_context=False, max_auto_context=0, mode="review",
            account="", thinking="high", timeout=60.0, base="", path=[], explore_rounds=0, no_rules=False,
        )
        with mock.patch.object(self.cli, "_configured_rule_files", return_value=[str(self.global_rule)]), mock.patch.object(
            self.cli, "_http_json",
            return_value=(200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "ok"})}),
        ) as http:
            code, out = self.cli._run_aistudio_web(
                args=args, prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        prompt = http.call_args.kwargs["payload"]["prompt"]
        self.assertIn("Project and team rules", prompt)
        self.assertIn("中文界面禁中英混排", prompt)
        self.assertLess(prompt.index("Project and team rules"), prompt.index("## Repository Context"))
        self.assertEqual(out["rules"][0], "project: AGENTS.md")
        args.no_rules = True
        with mock.patch.object(self.cli, "_configured_rule_files", return_value=[str(self.global_rule)]), mock.patch.object(
            self.cli, "_http_json",
            return_value=(200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "ok"})}),
        ) as http2:
            _code, out2 = self.cli._run_aistudio_web(
                args=args, prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        self.assertNotIn("Project and team rules", http2.call_args.kwargs["payload"]["prompt"])
        self.assertNotIn("rules", out2)


class TestExploreUpgrades(unittest.TestCase):
    """v2.4.2: adaptive rounds, limit flags, image/diff/test-log tools, untracked files, pre-run test logs."""

    def setUp(self):
        self.cli = _load_cli()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "app.py").write_text("def total():\n    return 41 + 1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "app.py"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=self.root, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _args(self, **kw):
        base = dict(host="127.0.0.1", port=8765, test_cmd="", auto_context=False, max_auto_context=0, mode="review",
                    account="", thinking="high", timeout=600.0, base="", path=[], explore_rounds=None, no_rules=True)
        base.update(kw)
        return argparse.Namespace(**base)

    def _tools(self, **kw):
        return self.cli.delegate_explore.RepoTools(
            self.root, is_sensitive=self.cli._is_sensitive_path_local, redact=lambda t: t, **kw
        )

    def test_default_uses_evidence_while_manual_limit_is_preserved(self):
        for mode in ("review", "verify-and-review", "visual-acceptance", "verify", "custom"):
            self.assertIsNone(self.cli._explore_round_limit(self._args(mode=mode)))
        unknown_policy = self.cli._resolve_explore_policy(self._args(mode="unknown"))
        self.assertEqual(unknown_policy["effective"], 0)
        self.assertEqual(unknown_policy["source"], "mode_default")
        for flag in (0, 3, 99):
            self.assertIsNone(self.cli._explore_round_limit(self._args(explore_rounds=flag)))
        for limit in (0, 3, 8):
            with mock.patch.object(self.cli, "_read_manual_round_limit", return_value=limit):
                self.assertEqual(self.cli._explore_round_limit(self._args(explore_rounds=6)), limit)
                self.assertEqual(self.cli._explore_round_limit(self._args(mode="custom")), limit)

    def _run_loop(self, replies, **kw):
        calls = []

        def fake_http(opener, method, url, origin, payload=None, timeout=30.0, secret="", extra_headers=None):
            calls.append((url, payload))
            return replies.pop(0)

        with mock.patch.object(self.cli, "_http_json", side_effect=fake_http):
            code, out = self.cli._run_aistudio_web(
                args=self._args(**kw), prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                model="Pro", http_opener=None, secret="", extra_secrets=[],
            )
        return code, out, calls

    @staticmethod
    def _ask(requests, *, session_id="", why=""):
        return (200, {"ok": True, "session_id": session_id,
                      "text": json.dumps({"requests": requests, "why": why})})

    @staticmethod
    def _done(status="passed", **other):
        return (200, {"ok": True, "text": json.dumps({"status": status, "summary": "test verdict", **other})})

    _CLOSED = (200, {"ok": True, "closed": True})

    def test_new_evidence_continues_past_eight_rounds(self):
        (self.root / "app.py").write_text(
            "\n".join(f"source_{i} = {i}" for i in range(12)), encoding="utf-8",
        )
        replies = [self._ask([{"tool": "read", "path": "./app.py", "start": n, "end": n}],
                             session_id="s-new" if n == 1 else "") for n in range(1, 12)]
        code, out, calls = self._run_loop(replies + [self._done(), self._CLOSED])
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertEqual(out["explore_rounds"], {"used": 11, "planned": None, "max": None})
        self.assertNotIn("explore_limit_hit", out)
        self.assertIn("no fixed total number of lookup rounds", calls[0][1]["prompt"])
        self.assertIn("per-round tool count is not a total round limit", calls[0][1]["prompt"])
        self.assertIn("no fixed number of lookup rounds", calls[1][1]["prompt"])

    def test_cross_tool_repeat_and_empty_stops_with_unchecked_not_passed(self):
        replies = [
            self._ask([{"tool": "read", "path": "app.py", "start": 1, "end": 2}], session_id="s-repeat"),
            self._ask([{"tool": "grep", "path": ".", "pattern": "total|return"}]),
            self._ask([{"tool": "grep", "pattern": "not-present"}], why="Find behavior absent from the evidence"),
            self._done(unchecked=["Runtime behavior outside the test"]),
            self._CLOSED,
        ]
        code, out, calls = self._run_loop(replies)
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertFalse(out["review_complete"])
        self.assertEqual(out["explore_limit_hit"], "no_progress")
        self.assertEqual(out["explore_rounds"]["used"], 3)
        self.assertIn("one targeted request", calls[2][1]["prompt"])
        self.assertIn('"unchecked"', calls[3][1]["prompt"])
        self.assertIn("Runtime behavior outside the test", out["unchecked"])
        self.assertIn("Find behavior absent from the evidence", out["unchecked"])
        self.assertTrue(any("not-present" in item for item in out["unchecked"]))
        self.assertTrue(calls[-1][0].endswith("/close"))

    def test_fresh_evidence_resets_no_progress_and_same_image_bytes_repeat(self):
        good = b"\x89PNG\r\n\x1a\n" + b"0" * 8
        for name, content in [("same.png", good), ("alias.png", good), ("new.png", good + b"1")]:
            (self.root / name).write_bytes(content)
        def view(name, **kw):
            return self._ask([{"tool": "view", "path": name}], **kw)
        replies = [
            view("same.png", session_id="s-images"), view("alias.png"), view("new.png"),
            view("new.png"), view("same.png"), self._done("failed"), self._CLOSED,
        ]
        _code, out, calls = self._run_loop(replies)
        self.assertEqual(out["explore_rounds"]["used"], 5)
        self.assertEqual(out["explore_limit_hit"], "no_progress")
        self.assertIn("genuinely new evidence", calls[3][1]["prompt"])

    def test_errors_are_not_progress_and_no_final_reply_does_not_restart_the_loop(self):
        reply = self._ask([{"tool": "read", "path": "no-file.py"}], session_id="s-errors")
        missing = self._ask([{"tool": "unknown"}])
        code, out, calls = self._run_loop([reply, missing, missing, self._CLOSED])
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertEqual(out["explore_rounds"]["used"], 2)
        self.assertEqual(out["explore_limit_hit"], "no_progress")
        self.assertTrue(any("no-file.py" in item and "lookup failed" in item for item in out["unchecked"]))
        self.assertEqual(sum(url.endswith("/aistudio-web") for url, _ in calls), 1)
        self.assertIn("before a final verdict", out["summary"])

    def test_deadline_stops_before_running_pending_lookups(self):
        pending = self._ask([{"tool": "read", "path": "app.py"}], session_id="s-time")
        ticks = iter([0.0, 0.0, 592.0])
        with mock.patch.object(self.cli.time, "monotonic", side_effect=lambda: next(ticks, 592.0)):
            code, out, calls = self._run_loop([pending, self._CLOSED])
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertEqual(out["explore_rounds"]["used"], 0)
        self.assertEqual(out["explore_limit_hit"], "time")
        self.assertIn("read path=app.py (not run)", out["unchecked"])
        self.assertEqual(len(calls), 2)

    def test_manual_zero_rounds_keeps_single_round_without_local_lookups(self):
        with mock.patch.object(self.cli, "_read_manual_round_limit", return_value=0):
            code, out, calls = self._run_loop([self._done()])
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertNotIn("explore_rounds", out)
        self.assertFalse(calls[0][1]["keep_session"])
        self.assertEqual(len(calls), 1)

    def test_keyboard_interrupt_propagates_after_closing_kept_session(self):
        pending = self._ask([{"tool": "read", "path": "app.py"}], session_id="s-interrupt")
        with mock.patch.object(self.cli, "_http_json", side_effect=[pending, KeyboardInterrupt, self._CLOSED]) as post:
            with self.assertRaises(KeyboardInterrupt):
                self.cli._run_aistudio_web(
                    args=self._args(), prompt_text="review", cwd=self.root, validated_attachments=[], context_files=[],
                    model="Pro", http_opener=None, secret="", extra_secrets=[],
                )
        self.assertTrue(post.call_args.args[2].endswith("/close"))

    def test_hitting_the_hard_cap_is_flagged(self):
        req = {"ok": True, "text": json.dumps({"requests": [{"tool": "read", "path": "app.py"}]})}
        replies = [(200, {**req, "session_id": "s-6"})] + [(200, req)] * 2 + [
            (200, {"ok": True, "text": json.dumps({"status": "failed", "summary": "partial"})}),
            (200, {"ok": True, "closed": True}),
        ]
        with mock.patch.object(self.cli, "_read_manual_round_limit", return_value=2):
            code, out, calls = self._run_loop(replies)
        self.assertEqual(out["explore_limit_hit"], "rounds")
        self.assertEqual(out["explore_rounds"]["used"], 2)
        self.assertFalse(out["review_complete"])
        self.assertIn("explicit limit of 2", calls[0][1]["prompt"])
        self.assertIn("1 remain", calls[1][1]["prompt"])
        self.assertNotIn("no fixed total number", calls[0][1]["prompt"])
        self.assertTrue(any("--path" in x for x in out["next_actions"]))

    def test_view_attaches_images_to_the_next_turn(self):
        png = self.root / "mock.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        replies = [
            (200, {"ok": True, "session_id": "s-8", "text": json.dumps({"requests": [{"tool": "view", "path": "mock.png"}]})}),
            (200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "looks right"})}),
            (200, {"ok": True, "closed": True}),
        ]
        code, out, calls = self._run_loop(replies)
        self.assertEqual(calls[1][1]["attachments"], [str(png.resolve())])
        self.assertEqual(calls[1][1]["cwd"], str(self.root))
        with self.assertRaises(ValueError):
            self._tools().view({"path": "app.py"})

    def test_unacknowledged_media_terms_retry_followup_without_images(self):
        png = self.root / "mock.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        replies = [
            (200, {"ok": True, "session_id": "s-9", "text": json.dumps({"requests": [{"tool": "view", "path": "mock.png"}]})}),
            (502, {"ok": False, "reason": "media_terms_required", "needs_human": True, "keep_session": True, "submission_state": "not_sent"}),
            (200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "code only"})}),
            (200, {"ok": True, "closed": True}),
        ]
        code, out, calls = self._run_loop(replies)
        self.assertEqual(calls[2][1]["attachments"], [])
        self.assertEqual(calls[2][1]["session_id"], "s-9")
        self.assertIn("images were not delivered", calls[2][1]["prompt"])
        self.assertTrue(out["images_blocked"])
        self.assertEqual(out["status"], "failed")
        self.assertFalse(out["review_complete"])
        self.assertTrue(any("image not delivered" in item for item in out["unchecked"]))

    def test_screenshot_tool_only_with_a_simulator_app(self):
        with self.assertRaises(ValueError):
            self._tools().screenshot({"shot": "a"})
        waits = []
        tools = self._tools(screenshot=lambda spec, wait: waits.append(wait) or f"/tmp/{spec.split(':')[0]}.png")
        tools.run([{"tool": "screenshot", "shot": "list@dark: -page list"},
                   {"tool": "screenshot", "shot": "late: -page late", "wait": 99}])
        self.assertEqual(tools.pending_images, ["/tmp/list@dark.png", "/tmp/late.png"])
        self.assertEqual(waits, [None, 20.0])
        self.assertIn("screenshot {shot, wait?}", self.cli.delegate_explore.protocol_text(2, can_screenshot=True))
        self.assertNotIn("screenshot {shot", self.cli.delegate_explore.protocol_text(2))

    def test_diff_tool_tracked_and_new_files_and_grep_sees_new_files(self):
        (self.root / "app.py").write_text("def total():\n    return 43\n", encoding="utf-8")
        (self.root / "fresh.py").write_text("NEW_SYMBOL = 1\n", encoding="utf-8")
        tools = self._tools()
        self.assertIn("+    return 43", tools.diff({"path": "app.py"}))
        self.assertIn("new untracked file", tools.diff({"path": "fresh.py"}))
        self.assertIn("fresh.py:1:", tools.grep({"pattern": "new_symbol", "ignore_case": True}))

    def test_test_log_searches_the_full_output(self):
        log = "\n".join(f"line {i}" for i in range(5000)) + "\nerror: boom in Foo.swift:12\n" + "\n".join("tail" for _ in range(3000))
        tools = self._tools(test_log=lambda: log)
        self.assertIn("Foo.swift:12", tools.test_log({"pattern": "error:"}))
        self.assertIn("line 10", tools.test_log({"start": 10, "end": 12}))
        with self.assertRaises(ValueError):
            self._tools().test_log({"pattern": "x"})

    def test_new_folder_files_are_packed_and_unshown_files_are_listed(self):
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "inner.py").write_text("INNER = 1\n", encoding="utf-8")
        (self.root / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00binary")
        ctx = self.cli._collect_git_and_file_context(self.root, [], auto_context=False, extra_secrets=[])
        self.assertIn("#### pkg/inner.py", ctx)
        self.assertIn("logo.png (binary; use view", ctx)

    def test_prerun_test_log_is_used_without_running_again(self):
        log = self.root / "test.log"
        log.write_text("Executed 289 tests, with 0 failures\n", encoding="utf-8")
        with mock.patch.object(self.cli, "_run_local_test_cmd") as runner, mock.patch.object(
            self.cli, "_run_aistudio_web", return_value=(0, {"ok": True, "status": "passed", "summary": "prerun ok", "review_complete": True})
        ) as web, mock.patch.object(sys, "stdout", io.StringIO()):
            code = self.cli.main(["--cwd", str(self.root), "--prompt", "p", "--test-output-file", str(log),
                                  "--test-exit-code", "0", "--test-cmd", "xcodebuild test"])
        self.assertEqual(code, 0)
        runner.assert_not_called()
        passed_args = web.call_args.kwargs["args"]
        self.assertEqual(passed_args._test_result[:2], (True, 0))
        self.assertIn("289 tests", self.cli._LAST_TEST_FULL_OUTPUT)

    def test_review_round_fixes(self):
        # grep hits through a symlink pointing outside the repo are dropped
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        Path(outside.name, "leak.py").write_text("NEW_SYMBOL = 2\n", encoding="utf-8")
        os.symlink(Path(outside.name, "leak.py"), self.root / "link.py")
        self.assertFalse(self._tools()._hit_allowed("link.py"))
        os.symlink(self.root / ".git" / "config", self.root / "gitcfg")
        self.assertFalse(self._tools()._hit_allowed("gitcfg"))
        self.assertEqual(self._tools(diff_base="HEAD..main")._diff_base, "")
        self.assertEqual(self._tools(diff_base="nosuchrev")._diff_base, "")
        self.assertEqual(self._tools(diff_base="HEAD")._diff_base, "HEAD")
        # design token tables are readable; real token files stay blocked
        sens = self.cli._is_sensitive_path_local
        self.assertFalse(sens(self.root / "DesignTokens.swift"))
        self.assertFalse(sens(self.root / "design-tokens.json"))
        self.assertTrue(sens(self.root / "AuthToken.swift"))
        self.assertTrue(sens(self.root / "design-tokens-secret.json"))
        self.assertTrue(self._tools()._hit_allowed("app.py"))
        # test_log edge cases
        self.assertEqual(self._tools(test_log=lambda: "").test_log({}), "test output is empty")
        self.assertIn("only 2 lines", self._tools(test_log=lambda: "a\nb").test_log({"start": 9}))
        with self.assertRaises(ValueError):
            self._tools(test_log=lambda: "a").test_log({"pattern": "x" * 201})
        # a base that looks like a git option is still refused by the live diff tool
        self.assertEqual(self._tools(diff_base="--output=/tmp/x")._diff_base, "")

    def test_prerun_log_keeps_the_tail_of_huge_logs(self):
        log = self.root / "big.log"
        with log.open("w", encoding="utf-8") as fh:
            fh.write("HEAD_MARKER\n")
            fh.write("x" * (self.cli.MAX_TEST_FULL_OUTPUT_CHARS + 100))
            fh.write("\nTAIL_MARKER Executed 9 tests\n")
        with mock.patch.object(self.cli, "_run_aistudio_web", return_value=(0, {"ok": True, "status": "passed"})), \
                mock.patch.object(sys, "stdout", io.StringIO()):
            self.cli.main(["--cwd", str(self.root), "--prompt", "p", "--test-output-file", str(log), "--test-exit-code", "0"])
        self.assertIn("TAIL_MARKER", self.cli._LAST_TEST_FULL_OUTPUT)
        self.assertNotIn("HEAD_MARKER", self.cli._LAST_TEST_FULL_OUTPUT)

    def test_media_terms_on_the_last_free_account_falls_back_to_gemini_web(self):
        def exc(attempts, reason="aistudio_web_media_terms_required"):
            return self.cli.AiStudioFallbackError(reason, "x | attempts=" + json.dumps(attempts))
        mixed = [{"account_id": "acct-3", "status": "skipped", "reason": "quota_exhausted_today"},
                 {"account_id": "acct-1", "status": "failed", "reason": "quota_exceeded"},
                 {"account_id": "acct-2", "status": "failed", "reason": "account_busy"},
                 {"account_id": "acct-2", "status": "failed", "reason": "media_terms_required"}]
        self.assertTrue(self.cli._is_quota_exhausted(exc(mixed)))
        busy = mixed[:3]
        self.assertFalse(self.cli._is_quota_exhausted(exc(busy, "aistudio_web_account_busy")))
        timeout = [{"account_id": "acct-1", "status": "failed", "reason": "quota_exceeded"},
                   {"account_id": "acct-2", "status": "failed", "reason": "timeout"}]
        self.assertFalse(self.cli._is_quota_exhausted(exc(timeout, "aistudio_web_timeout")))
        budget = [{"account_id": "acct-1", "status": "failed", "reason": "media_terms_required"},
                  {"account_id": "acct-2", "status": "skipped", "reason": "budget_exhausted"}]
        self.assertFalse(self.cli._is_quota_exhausted(exc(budget)))
        late_quota = [{"account_id": "acct-1", "status": "failed", "reason": "timeout"},
                      {"account_id": "acct-2", "status": "failed", "reason": "quota_exceeded"}]
        self.assertFalse(self.cli._is_quota_exhausted(exc(late_quota, "aistudio_web_quota_exceeded")))
        all_skipped = [{"account_id": f"acct-{i}", "status": "skipped", "reason": "quota_exhausted_today"} for i in (1, 2, 3)]
        self.assertTrue(self.cli._is_quota_exhausted(exc(all_skipped, "aistudio_web_quota_exceeded")))
        self.assertTrue(self.cli._is_quota_exhausted(self.cli.AiStudioFallbackError("aistudio_web_quota_exceeded", "no attempts")))
        denied = [{"account_id": f"acct-{i}", "status": "failed", "reason": "permission_denied"} for i in (1, 2, 3)]
        self.assertTrue(self.cli._is_quota_exhausted(exc(denied, "aistudio_web_permission_denied")))
        denied_then_timeout = denied[:2] + [{"account_id": "acct-3", "status": "failed", "reason": "timeout"}]
        self.assertFalse(self.cli._is_quota_exhausted(exc(denied_then_timeout, "aistudio_web_timeout")))
        no_model = [{"account_id": f"acct-{i}", "status": "failed", "reason": "model_not_set"} for i in (1, 2, 3)]
        self.assertTrue(self.cli._is_quota_exhausted(exc(no_model, "aistudio_web_model_not_set")))
        no_tools = [{"account_id": f"acct-{i}", "status": "failed", "reason": "tools_not_set"} for i in (1, 2, 3)]
        self.assertTrue(self.cli._is_quota_exhausted(exc(no_tools, "aistudio_web_tools_not_set")))
        gen_failed = [{"account_id": f"acct-{i}", "status": "failed", "reason": "generation_failed"} for i in (1, 2, 3)]
        self.assertTrue(self.cli._is_quota_exhausted(exc(gen_failed, "aistudio_web_generation_failed")))

    def test_test_command_timeout_follows_timeout_flag(self):
        with mock.patch.object(self.cli.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess("x", 0, stdout="ok", stderr="")
            self.cli._run_local_test_cmd("true", self.root, 1500.0)
        self.assertEqual(run.call_args.kwargs["timeout"], 1500.0)


class TestSimShots(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()

    def test_parse(self):
        self.assertEqual(self.cli._parse_sim_shot("map-dark@dark: -a 'b c'"), ("map-dark", "dark", ["-a", "b c"]))
        self.assertEqual(self.cli._parse_sim_shot("list"), ("list", "", []))
        with self.assertRaises(ValueError):
            self.cli._parse_sim_shot("bad name: -x")
        with self.assertRaises(ValueError):
            self.cli._parse_sim_shot("x@sepia: -x")

    def test_partial_failure_removes_temp_pngs(self):
        udid = "00000000-0000-4000-8000-000000000001"
        made = []

        def cap(**kw):
            if made:
                raise RuntimeError("launch failed")
            fd, path = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            made.append(path)
            return path, True

        with mock.patch.object(self.cli, "_capture_ios_simulator", side_effect=cap):
            with self.assertRaises(RuntimeError):
                self.cli._capture_sim_shots(cwd=Path("."), device=udid, bundle_id="a.b", common_args=[],
                                            shots=["one", "two"], wait_seconds=0, save_dir="")
        self.assertFalse(Path(made[0]).exists())
        with self.assertRaises(ValueError):
            self.cli._capture_sim_shots(cwd=Path("."), device=udid, bundle_id="", common_args=[],
                                        shots=["one"], wait_seconds=0, save_dir="")

    def test_shots_need_explicit_device_and_restore_appearance(self):
        with self.assertRaises(ValueError):
            self.cli._capture_sim_shots(cwd=Path("."), device="booted", bundle_id="a.b", common_args=[],
                                        shots=["a"], wait_seconds=0, save_dir="")
        ran = []

        def fake_run(cmd, **kw):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="light\n", stderr="")

        udid = "00000000-0000-4000-8000-000000000001"
        with mock.patch.object(self.cli.subprocess, "run", side_effect=fake_run), mock.patch.object(
            self.cli, "_capture_ios_simulator", side_effect=lambda **kw: (f"/tmp/{len(ran)}.png", True)
        ) as cap:
            paths, temps = self.cli._capture_sim_shots(
                cwd=Path("."), device=udid, bundle_id="a.b", common_args=["-seed"],
                shots=["m@light", "m2@dark: -page list"], wait_seconds=0, save_dir="",
            )
        self.assertEqual(len(paths), 2)
        self.assertEqual(cap.call_args_list[1].kwargs["launch_args"], ["-seed", "-page", "list"])
        self.assertEqual(ran[-1][-1], "light", "截完要把模拟器外观改回原样")


class TestWorkerSource(unittest.TestCase):
    """The node worker needs Chrome to run end to end, so guard its session rules at the source level."""

    @classmethod
    def setUpClass(cls):
        raw = (REPO_ROOT / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        # 先去掉注释再匹配，免得注释里的字样冒充代码
        no_block = re.sub(r"/\*.*?\*/", "", raw, flags=re.DOTALL)
        cls.src = re.sub(r"(?m)^\s*//.*$|(?<=[;{}),])\s*//[^\n]*", "", no_block)

    def _function(self, name):
        start = self.src.index(f"async function {name}(")
        nxt = re.search(r"\n(?:async )?function |\nconst [A-Za-z]+ = ", self.src[start + 10:])
        return self.src[start : start + 10 + (nxt.start() if nxt else len(self.src))]

    def test_kept_session_flag_only_lives_in_aistudio_runner(self):
        self.assertNotIn("keptSession", self._function("dispatchDelegateTaskInHeadless"))
        self.assertIn("keptSession", self._function("runAiStudioWebInHeadless"))

    def test_orphan_chromes_are_cleaned_and_never_left_behind(self):
        ensure = self._function("ensureWatcherBrowser")
        self.assertIn("killOrphanHeadlessOnProfile(watcherDir)", ensure)
        self.assertIn("liveChromes.add(proc)", ensure)
        orphan = self._function("killOrphanHeadlessOnProfile")
        for guard in ("ppid !== 1", "--headless", "ownedByPool"):
            self.assertIn(guard, orphan)
        self.assertIn("killAllChromes()", self._function("gracefulExit"))
        self.assertIn("liveChromes", self._function("killAllChromes"))

    def test_media_terms_are_never_accepted_without_opt_in(self):
        fn = self._function("handleMediaTermsDialog")
        self.assertIn("process.env.MCP_AISTUDIO_ACK_MEDIA_TERMS === '1'", fn)
        self.assertIn("if (allowAck)", fn)
        self.assertIn("handleMediaTermsDialog(cdp)", self._function("attachAistudioFiles"))
        self.assertIn("handleMediaTermsDialog(cdp)", self._function("sendAistudioTurn"))
        self.assertIn("keep_session: true", self._function("followupAistudioSession"))

    def test_late_media_terms_keep_the_followup_session(self):
        fn = self._function("followupAistudioSession")
        self.assertIn("res.reason === 'media_terms_required'", fn)
        attach = self._function("attachAistudioFiles")
        self.assertIn("setInterceptFileChooserDialog', { enabled: true }", attach)
        self.assertIn("setInterceptFileChooserDialog', { enabled: false }", attach)

    def test_followup_can_attach_files(self):
        fn = self._function("followupAistudioSession")
        self.assertIn("attachAistudioFiles(sess.cdp", fn)
        self.assertIn("validateAttachmentList(attachments)", fn)

    def test_resume_and_dispatch_respect_kept_sessions(self):
        for cmd in ("dispatch", "resume"):
            block = self.src[self.src.index(f"if (req.cmd === '{cmd}')") :]
            block = block[: block.index("return;\n      }") + 1]
            self.assertIn("accountHasKeptSession(acctId)", block.split("activeAccounts.add")[0], cmd)
            self.assertNotRegex(block, r"\n\s*activeAccounts\.delete\(acctId\)", cmd)

    def test_zero_output_retryable_permission_denied_is_marked_rejected_but_partial_output_stays_unknown(self):
        import shutil
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        fn = self._function("sendAistudioTurn")
        self.assertIn("let sawModelOutput = false;", fn)
        self.assertIn("if (hasRealModelTurnOutput(cur, preCount)) {", fn)
        self.assertIn("sawModelOutput = true;", fn)
        self.assertIn("const classified = classifyAistudioPermissionFailure({", fn)
        self.assertIn("currentBannerPerm: finalBannerPerm,", fn)
        self.assertIn("submission_state: classified.submission_state,", fn)
        self.assertIn("const classifiedQuota = classifyAistudioQuotaFailure({", fn)
        self.assertIn("submission_state: classifiedQuota.submission_state,", fn)
        self.assertIn("settleGeneratingBeforeErrorReturn", fn)

        worker_path = REPO_ROOT / "scripts" / "headless-resume-worker.mjs"
        harness = r"""
const fs = require('fs');
const assert = require('assert');
const src = fs.readFileSync(process.argv[1], 'utf8');
const extractBlock = (anchor, endAnchor) => {
  const s = src.indexOf(anchor);
  const e = src.indexOf(endAnchor, s);
  if (s < 0 || e < 0) throw new Error('missing block: ' + anchor);
  return src.slice(s, e);
};
const inspectFnBlock = extractBlock('function buildAiStudioInspectExpr()', 'function normalizeUiNoticeText(');
const helpersBlock = extractBlock('function normalizeUiNoticeText(', 'async function runAiStudioWebInHeadless(');
const loaded = new Function('sleep', inspectFnBlock + '\n' + helpersBlock + '\nreturn { buildAiStudioInspectExpr, TURN_META_ONLY_RE, PURE_AISTUDIO_UI_ERROR_NOTICE_RE, stripTrailingTurnUiMeta, hasRealModelTurnOutput, settleAistudioGeneratingBeforeError, classifyAistudioPermissionFailure, classifyAistudioQuotaFailure };')(async () => {});

// 0) Verify buildAiStudioInspectExpr produces syntactically valid JS and exposes new fields
const exprStr = loaded.buildAiStudioInspectExpr();
new Function('return ' + exprStr);
assert(exprStr.includes('latestNonErrorTurnText'), 'missing latestNonErrorTurnText');
assert(exprStr.includes('hasTurnErrorDom'), 'missing hasTurnErrorDom');
assert(exprStr.includes('hasModelThought'), 'missing hasModelThought');

const {
  TURN_META_ONLY_RE,
  PURE_AISTUDIO_UI_ERROR_NOTICE_RE,
  stripTrailingTurnUiMeta,
  hasRealModelTurnOutput,
  settleAistudioGeneratingBeforeError,
  classifyAistudioPermissionFailure,
  classifyAistudioQuotaFailure,
} = loaded;

// 1) Zero-output + retryable "permission denied. Please try again." after sawActivity -> rejected
let r = classifyAistudioPermissionFailure({
  cur: { generating: false, modelTurnCount: 1, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: true, hasModelThought: false, turnPermHit: 'Failed to generate content: permission denied. Please try again.' },
  preCount: 0,
  currentPerm: 'error Failed to generate content: permission denied. Please try again. close',
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'rejected');

// 2) Zero-output + HTTP 401/403 on GenerateAccessToken/GenerateContent -> rejected
r = classifyAistudioPermissionFailure({
  cur: { generating: false, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false },
  preCount: 0,
  currentPerm: 'Failed to generate content',
  netFailuresSlice: [{ status: 401, url: 'https://example.invalid/$rpc/MakerSuiteService/GenerateAccessToken' }],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'rejected');

// 3) sawActivity=true + bare permission denied WITHOUT "Please try again" and WITHOUT 401/403 -> unknown
r = classifyAistudioPermissionFailure({
  cur: { generating: false, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false },
  preCount: 0,
  currentPerm: 'permission denied',
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'unknown');

// 4) Earlier poll already observed model output -> unknown even with retryable error + 401
r = classifyAistudioPermissionFailure({
  cur: { generating: false, modelTurnCount: 1, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: true, hasModelThought: false },
  preCount: 0,
  currentPerm: 'Failed to generate content: permission denied. Please try again.',
  netFailuresSlice: [{ status: 403, url: 'https://example.invalid/GenerateContent' }],
  sawActivity: true,
  sawModelOutput: true,
  submissionUnknown: false,
});
assert.strictEqual(r.submission_state, 'unknown');

// 5) Same-tick partial model text + inline error node (<240 chars total) -> unknown
const mixedCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: 'Sure, here is the fix.\nFailed to generate content: permission denied. Please try again.',
  latestNonErrorTurnText: 'Sure, here is the fix.',
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnPermHit: 'Failed to generate content: permission denied. Please try again.',
};
assert.strictEqual(hasRealModelTurnOutput(mixedCur, 0, mixedCur.turnPermHit), true);
r = classifyAistudioPermissionFailure({
  cur: mixedCur,
  preCount: 0,
  currentPerm: mixedCur.turnPermHit,
  netFailuresSlice: [{ status: 403, url: 'https://example.invalid/GenerateContent' }],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.submission_state, 'unknown');

// 6) Short model prose mentioning "permission denied" with NO error DOM -> real output -> unknown
const proseCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: 'The upstream API returned permission denied.',
  latestNonErrorTurnText: 'The upstream API returned permission denied.',
  hasTurnErrorDom: false,
  hasModelThought: false,
  turnPermHit: '',
};
assert.strictEqual(hasRealModelTurnOutput(proseCur, 0), true);
r = classifyAistudioPermissionFailure({
  cur: proseCur,
  preCount: 0,
  currentPerm: 'Failed to generate content: permission denied. Please try again.',
  netFailuresSlice: [{ status: 401, url: 'https://example.invalid/GenerateAccessToken' }],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.submission_state, 'unknown');

// 7) Model thought stream already started (hasModelThought=true, latestNonErrorTurnText="") -> unknown
const thoughtCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: '',
  latestNonErrorTurnText: '',
  hasTurnErrorDom: false,
  hasModelThought: true,
};
assert.strictEqual(hasRealModelTurnOutput(thoughtCur, 0), true);
r = classifyAistudioPermissionFailure({
  cur: thoughtCur,
  preCount: 0,
  currentPerm: 'Failed to generate content: permission denied. Please try again.',
  netFailuresSlice: [{ status: 401, url: 'https://example.invalid/GenerateAccessToken' }],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.submission_state, 'unknown');

// 8) Still generating -> unknown
r = classifyAistudioPermissionFailure({
  cur: { generating: true, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false },
  preCount: 0,
  currentPerm: 'Failed to generate content: permission denied. Please try again.',
  netFailuresSlice: [{ status: 401, url: 'https://example.invalid/GenerateAccessToken' }],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.submission_state, 'unknown');

// 9) submissionUnknown=true -> unknown
r = classifyAistudioPermissionFailure({
  cur: { generating: false, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false },
  preCount: 0,
  currentPerm: 'Failed to generate content: permission denied. Please try again.',
  netFailuresSlice: [{ status: 401, url: 'https://example.invalid/GenerateAccessToken' }],
  sawActivity: false,
  sawModelOutput: false,
  submissionUnknown: true,
});
assert.strictEqual(r.submission_state, 'unknown');

// 10) Generic "Failed to generate content" without permission denied & without 401/403 -> generation_failed + unknown
r = classifyAistudioPermissionFailure({
  cur: { generating: false, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false },
  preCount: 0,
  currentPerm: 'Failed to generate content. Please try again.',
  netFailuresSlice: [],
  sawActivity: false,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'generation_failed');
assert.strictEqual(r.submission_state, 'unknown');

// 11) Inline error with hasTurnErrorDom=true and multi-line whitespace-normalized exact match -> rejected
const inlineErrCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: 'Failed to generate content:\npermission denied.  Please try again.',
  latestNonErrorTurnText: 'Failed to generate content:\npermission denied.  Please try again.',
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnPermHit: 'Failed to generate content: permission denied. Please try again.',
};
assert.strictEqual(hasRealModelTurnOutput(inlineErrCur, 0, inlineErrCur.turnPermHit), false);
r = classifyAistudioPermissionFailure({
  cur: inlineErrCur,
  preCount: 0,
  currentPerm: inlineErrCur.turnPermHit,
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'rejected');

// 12) mat-icon fallback path: latestNonErrorTurnText === turnPermHit, but contains leading model prose -> MUST stay unknown
const matIconMixedText = 'Sure, here is the fix.\nFailed to generate content: permission denied. Please try again.';
const matIconMixedCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: matIconMixedText,
  latestNonErrorTurnText: matIconMixedText,
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnPermHit: matIconMixedText,
};
assert.strictEqual(hasRealModelTurnOutput(matIconMixedCur, 0, matIconMixedText), true);
r = classifyAistudioPermissionFailure({
  cur: matIconMixedCur,
  preCount: 0,
  currentPerm: matIconMixedText,
  netFailuresSlice: [{ status: 403, url: 'https://example.invalid/GenerateContent' }],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.submission_state, 'unknown');

// 13) First tick (sawActivity=false) with new model turn (modelTurnCount > preCount) + bare permission denied -> MUST stay unknown
r = classifyAistudioPermissionFailure({
  cur: {
    generating: false,
    modelTurnCount: 1,
    latestTurnText: '',
    latestNonErrorTurnText: '',
    hasTurnErrorDom: true,
    hasModelThought: false,
    turnPermHit: 'permission denied',
  },
  preCount: 0,
  currentPerm: 'permission denied',
  netFailuresSlice: [],
  sawActivity: false,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'unknown');

// 14) Unicode ellipsis in static thought headers ('Thinking…' / '正在思考…') is excluded from real thought
const headerReMatch = exprStr.match(/const staticHeaderRe = (\/.*\/i);/);
assert(headerReMatch, 'staticHeaderRe not found in inspect expr');
const staticHeaderRe = eval(headerReMatch[1]);
assert.strictEqual(staticHeaderRe.test('Thinking…'), true);
assert.strictEqual(staticHeaderRe.test('正在思考…'), true);
assert.strictEqual(staticHeaderRe.test('Thinking...'), true);
assert.strictEqual(staticHeaderRe.test('Let me inspect server.py first'), false);

// 15) Zero-output daily quota rejection after spinner/empty turn placeholder -> rejected (allows account rotation & gemini-web fallback)
const liveDailyQuotaMsg = 'error Failed to generate content, Quota exceeded: you have reached the daily limit of requests for this model (resets in 17小时15分钟). Please select a different model, or try again tomorrow. close';
const quotaEmptyTurnCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: liveDailyQuotaMsg,
  latestNonErrorTurnText: liveDailyQuotaMsg,
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnQuotaHit: liveDailyQuotaMsg,
};
assert.strictEqual(hasRealModelTurnOutput(quotaEmptyTurnCur, 0, liveDailyQuotaMsg), false);
let qr = classifyAistudioQuotaFailure({
  cur: quotaEmptyTurnCur,
  preCount: 0,
  currentQuota: liveDailyQuotaMsg,
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(qr.submission_state, 'rejected');

// 16) Quota error AFTER partial model output -> MUST stay unknown (no duplicate submission)
qr = classifyAistudioQuotaFailure({
  cur: {
    generating: false,
    modelTurnCount: 1,
    latestTurnText: 'Partial output before quota limit',
    latestNonErrorTurnText: 'Partial output before quota limit',
    hasTurnErrorDom: false,
    hasModelThought: false,
  },
  preCount: 0,
  currentQuota: liveDailyQuotaMsg,
  netFailuresSlice: [{ status: 429, url: 'https://example.invalid/GenerateContent' }],
  sawActivity: true,
  sawModelOutput: true,
  submissionUnknown: false,
});
assert.strictEqual(qr.submission_state, 'unknown');

// 17) Quota error while still generating or submissionUnknown=true -> MUST stay unknown
qr = classifyAistudioQuotaFailure({
  cur: { generating: true, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false },
  preCount: 0,
  currentQuota: liveDailyQuotaMsg,
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(qr.submission_state, 'unknown');

// 18) Quota error notice followed by arbitrary trailing non-period model prose -> MUST NOT match pure UI error (stays unknown)
const trailingProseQuota = 'Failed to generate content, Quota exceeded: you have reached the daily limit and here is the partial fix: return ok';
const trailingProseCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: trailingProseQuota,
  latestNonErrorTurnText: trailingProseQuota,
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnQuotaHit: trailingProseQuota,
};
assert.strictEqual(hasRealModelTurnOutput(trailingProseCur, 0, trailingProseQuota), true);
qr = classifyAistudioQuotaFailure({
  cur: trailingProseCur,
  preCount: 0,
  currentQuota: trailingProseQuota,
  netFailuresSlice: [{ status: 429, url: 'https://example.invalid/GenerateContent' }],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(qr.submission_state, 'unknown');

// 19) Chinese inline permission card with trailing timestamp (real AI Studio DOM) -> no real output, rejected
const zhPermCard = '权限遭拒。请检查您的账号权限和项目设置。';
const zhPermCardWithMeta = zhPermCard + '\n:\n5:41 PM • 31.2s';
const zhPermCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: zhPermCardWithMeta,
  latestNonErrorTurnText: zhPermCardWithMeta,
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnPermHit: zhPermCard,
};
assert.strictEqual(hasRealModelTurnOutput(zhPermCur, 0, zhPermCard), false);
r = classifyAistudioPermissionFailure({
  cur: zhPermCur,
  preCount: 0,
  currentPerm: zhPermCard,
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'rejected');

// 20) English account-permissions card -> rejected; trailing model prose after Chinese card -> MUST stay unknown
const enPermCard = 'Permission denied. Please check your account permissions and project settings.';
const enPermCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: enPermCard,
  latestNonErrorTurnText: enPermCard,
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnPermHit: enPermCard,
};
assert.strictEqual(hasRealModelTurnOutput(enPermCur, 0, enPermCard), false);
r = classifyAistudioPermissionFailure({
  cur: enPermCur,
  preCount: 0,
  currentPerm: enPermCard,
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'rejected');

const zhPermPlusProse = zhPermCard + ' 这里是模型已经写出的正文结论';
const zhPermProseCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: zhPermPlusProse,
  latestNonErrorTurnText: zhPermPlusProse,
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnPermHit: zhPermPlusProse,
};
assert.strictEqual(hasRealModelTurnOutput(zhPermProseCur, 0, zhPermPlusProse), true);
r = classifyAistudioPermissionFailure({
  cur: zhPermProseCur,
  preCount: 0,
  currentPerm: zhPermPlusProse,
  currentBannerPerm: 'Failed to generate content: permission denied. Please try again.',
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.submission_state, 'unknown');

// 21) Bare inline 权限遭拒 combined with fresh retryable English banner -> rejected
const bareInlineWithBannerCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: '权限遭拒。',
  latestNonErrorTurnText: '',
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnPermHit: '权限遭拒。',
};
r = classifyAistudioPermissionFailure({
  cur: bareInlineWithBannerCur,
  preCount: 0,
  currentPerm: '权限遭拒。',
  currentBannerPerm: 'Failed to generate content: permission denied. Please try again.',
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(r.reason, 'permission_denied');
assert.strictEqual(r.submission_state, 'rejected');

// 22) Timestamp/elapsed-only UI chrome does NOT count as real model output, while prose mentioning duration DOES
assert.strictEqual(hasRealModelTurnOutput({
  modelTurnCount: 1,
  latestNonErrorTurnText: '5:41 PM • 31.2s',
  hasTurnErrorDom: true,
  hasModelThought: false,
}, 0), false);
assert.strictEqual(hasRealModelTurnOutput({
  modelTurnCount: 1,
  latestNonErrorTurnText: '5:41 PM • 1m 12.3s',
  hasTurnErrorDom: true,
  hasModelThought: false,
}, 0), false);
assert.strictEqual(hasRealModelTurnOutput({
  modelTurnCount: 1,
  latestNonErrorTurnText: '31.2s',
  hasTurnErrorDom: false,
  hasModelThought: false,
}, 0), false);
assert.strictEqual(hasRealModelTurnOutput({
  modelTurnCount: 1,
  latestNonErrorTurnText: 'The latency is 31.2s',
  hasTurnErrorDom: false,
  hasModelThought: false,
}, 0), true);

// 23) Chinese quota limit notice -> no real output, rejected
const zhQuotaCard = '已达到此模型的每日请求上限（将在17小时后重置）';
const zhQuotaCur = {
  generating: false,
  modelTurnCount: 1,
  latestTurnText: zhQuotaCard + ' 5:40 PM • 43.6s',
  latestNonErrorTurnText: zhQuotaCard + ' 5:40 PM • 43.6s',
  hasTurnErrorDom: true,
  hasModelThought: false,
  turnQuotaHit: zhQuotaCard,
};
assert.strictEqual(hasRealModelTurnOutput(zhQuotaCur, 0, zhQuotaCard), false);
qr = classifyAistudioQuotaFailure({
  cur: zhQuotaCur,
  preCount: 0,
  currentQuota: zhQuotaCard,
  netFailuresSlice: [],
  sawActivity: true,
  sawModelOutput: false,
  submissionUnknown: false,
});
assert.strictEqual(qr.submission_state, 'rejected');

// 24) classifyGenerationError inside buildAiStudioInspectExpr matches service_unavailable / model_unavailable without hijacking permission denied or positive prose
const genErrMatch = exprStr.match(/const classifyGenerationError = value => \{[\s\S]*?\n    \};/);
assert(genErrMatch, 'classifyGenerationError not found in inspect expr');
const classifyGenerationError = new Function(genErrMatch[0] + '\nreturn classifyGenerationError;')();
assert.strictEqual(classifyGenerationError('Failed to generate content: service is unavailable. Please try again later.'), 'service_unavailable');
assert.strictEqual(classifyGenerationError("Model isn't available right now. Please wait a minute and try again."), 'service_unavailable');
assert.strictEqual(classifyGenerationError('Model is currently unavailable.'), 'service_unavailable');
assert.strictEqual(classifyGenerationError('Model is available right now.'), '');
assert.strictEqual(classifyGenerationError('Backend error handling in Swift'), '');
assert.strictEqual(classifyGenerationError('Failed to generate content: permission denied. Please try again.'), '');
assert.strictEqual(classifyGenerationError('An internal error has occurred.'), 'internal_error');

// 25) ReDoS & unbounded-input resistance on TURN_META_ONLY_RE, stripTrailingTurnUiMeta & hasRealModelTurnOutput
{
  const evilInputs = [
    '5:41 PM • 1s '.repeat(40) + '!',
    '5:41 PM • 1s '.repeat(15) + '!',
    ':'.repeat(2000) + '1s!',
    ':'.repeat(200) + '1s!',
  ];
  const t0 = Date.now();
  for (const s of evilInputs) {
    assert.strictEqual(TURN_META_ONLY_RE.test(s), false);
    assert(stripTrailingTurnUiMeta(s).length > 0);
    assert.strictEqual(hasRealModelTurnOutput({
      modelTurnCount: 1,
      latestNonErrorTurnText: s,
      hasTurnErrorDom: true,
      hasModelThought: false,
    }, 0), true);
  }
  assert(Date.now() - t0 < 200, 'ReDoS guard exceeded 200ms');
}

// 26) Chinese prefix + quota limit alignment on PURE_AISTUDIO_UI_ERROR_NOTICE_RE
assert.strictEqual(PURE_AISTUDIO_UI_ERROR_NOTICE_RE.test('无法生成内容：已达到此模型的每日请求上限（将在17小时后重置）'), true);
assert.strictEqual(PURE_AISTUDIO_UI_ERROR_NOTICE_RE.test('生成内容失败：每日限额。请稍后重试。'), true);

// 27) DOM behavior of buildAiStudioInspectExpr: hasTurnErrorDom ignores action button/footer icons; permHit skips service_unavailable
{
  const vm = require('vm');
  class El {
    constructor(tag, { className = '', attrs = {}, text = '', children = [], rect = { width: 100, height: 24 }, style = {} } = {}) {
      this.tagName = tag.toUpperCase();
      this.className = className;
      this.attrs = { ...attrs };
      this._text = text;
      this.children = [];
      this.parentElement = null;
      this.rect = rect;
      this.style = { display: 'block', visibility: 'visible', opacity: '1', ...style };
      this.hidden = false;
      this.isConnected = true;
      for (const c of children) this.append(c);
    }
    append(c) { c.parentElement = this; this.children.push(c); return c; }
    remove() { if (this.parentElement) this.parentElement.children = this.parentElement.children.filter((x) => x !== this); }
    cloneNode(deep) {
      return new El(this.tagName, {
        className: this.className,
        attrs: this.attrs,
        text: this._text,
        children: deep ? this.children.map((c) => c.cloneNode(true)) : [],
        rect: this.rect,
        style: this.style,
      });
    }
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
    getBoundingClientRect() { return this.rect; }
    get innerText() { return this.children.length ? [this._text, ...this.children.map((c) => c.innerText)].filter(Boolean).join(' ') : this._text; }
    get textContent() { return this.innerText; }
    matches(sel) {
      return sel.split(',').map((s) => s.trim()).filter(Boolean).some((part) => {
        if (part.includes(' ')) {
          const tokens = part.split(/\s+/);
          if (!this.matches(tokens[tokens.length - 1])) return false;
          let p = this.parentElement;
          for (let i = tokens.length - 2; i >= 0; i--) {
            while (p && !p.matches(tokens[i])) p = p.parentElement;
            if (!p) return false;
            p = p.parentElement;
          }
          return true;
        }
        let m = part.match(/^([a-z0-9-]+)?((?:\.[a-z0-9_-]+)*)((?:\[[^\]]+\])*)$/i);
        if (!m) return false;
        const [, tag, clsStr, attrStr] = m;
        if (tag && this.tagName !== tag.toUpperCase()) return false;
        if (clsStr) {
          const classes = this.className.split(/\s+/).filter(Boolean);
          for (const c of clsStr.slice(1).split('.')) {
            if (!classes.includes(c)) return false;
          }
        }
        if (attrStr) {
          const re = /\[([a-z0-9_-]+)(?:(\*?=)"([^"]*)"(?:\s+i)?)?\]/gi;
          let am;
          while ((am = re.exec(attrStr)) !== null) {
            const [, k, op, v] = am;
            const actual = this.getAttribute(k);
            if (actual == null) return false;
            if (op === '=' && actual !== v) return false;
            if (op === '*=' && !actual.toLowerCase().includes(v.toLowerCase())) return false;
          }
        }
        return true;
      });
    }
    closest(sel) { let n = this; while (n) { if (n.matches(sel)) return n; n = n.parentElement; } return null; }
    contains(node) { let n = node; while (n) { if (n === this) return true; n = n.parentElement; } return false; }
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => { for (const c of n.children) { if (c.matches(sel)) out.push(c); walk(c); } };
      walk(this);
      return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  }
  const runInspect = (doc) => vm.runInNewContext(exprStr, {
    document: doc,
    location: { href: 'https://' + 'aistudio.google.com/prompts/new_chat' },
    getComputedStyle: (el) => el.style || {},
    Array, Boolean, String, Number, RegExp,
  });

  // 27a) Normal reply with report/warning icons inside action button & turn footer MUST NOT set hasTurnErrorDom or abort
  {
    const doc = new El('DOCUMENT');
    const turn = new El('MS-CHAT-TURN', {
      attrs: { 'data-turn-role': 'Model' },
      children: [
        new El('DIV', { text: 'Backend error handling in Swift' }),
        new El('DIV', {
          className: 'actions-container',
          children: [new El('BUTTON', { children: [new El('MAT-ICON', { text: 'report' })] })],
        }),
        new El('DIV', {
          className: 'turn-footer',
          children: [new El('SPAN', { className: 'material-symbols-outlined', text: 'warning' })],
        }),
      ],
    });
    doc.append(turn);
    const snap = runInspect(doc);
    assert.strictEqual(snap.hasTurnErrorDom, false);
    assert.strictEqual(snap.generationError, null);
    assert.strictEqual(snap.turnPermHit, '');
    assert.strictEqual(hasRealModelTurnOutput(snap, 0), true);
  }

  // 27b) Banner + inline service_unavailable MUST route to generationError and NOT permHit/turnPermHit
  {
    const doc = new El('DOCUMENT');
    doc.append(new El('DIV', { attrs: { role: 'alert' }, text: 'Failed to generate content: service is unavailable. Please try again later.' }));
    doc.append(new El('MS-CHAT-TURN', {
      attrs: { 'data-turn-role': 'Model' },
      children: [
        new El('SPAN', { className: 'material-symbols-outlined', text: 'error_outline' }),
        new El('DIV', { text: 'Failed to generate content: service is unavailable. Please try again later.' }),
      ],
    }));
    const snap = runInspect(doc);
    assert.strictEqual(snap.hasTurnErrorDom, true);
    assert.strictEqual(snap.generationError?.code, 'service_unavailable');
    assert.strictEqual(snap.generationError?.scope, 'turn');
    assert.strictEqual(snap.bannerPermHit, '');
    assert.strictEqual(snap.turnPermHit, '');
    assert.strictEqual(snap.permHit, '');
  }

  // 27c) Explicit permission denied banner MUST still hit bannerPermHit and NOT generationError
  {
    const doc = new El('DOCUMENT');
    doc.append(new El('DIV', { attrs: { role: 'alert' }, text: 'Failed to generate content: permission denied. Please try again.' }));
    const snap = runInspect(doc);
    assert.strictEqual(snap.generationError, null);
    assert(snap.bannerPermHit.includes('permission denied'));
  }

  // 27d) Real AI Studio DOM: nested <ms-chat-turn><div data-turn-role="Model"> + aria-hidden="true" Material icon + Chinese card + English banner -> rejected
  {
    const doc = new El('DOCUMENT');
    doc.append(new El('DIV', { attrs: { role: 'alert' }, text: 'Failed to generate content: permission denied. Please try again.' }));
    const innerModel = new El('DIV', {
      className: 'chat-turn-container model',
      attrs: { 'data-turn-role': 'Model' },
      children: [
        new El('SPAN', { className: 'material-symbols-outlined', attrs: { 'aria-hidden': 'true' }, text: 'error_outline' }),
        new El('DIV', { text: '权限遭拒。请检查您的账号权限和项目设置。' }),
        new El('SPAN', { text: '7:42 PM • 13.8s' }),
      ],
    });
    doc.append(new El('MS-CHAT-TURN', { children: [innerModel] }));
    const snap = runInspect(doc);
    assert.strictEqual(snap.hasTurnErrorDom, true, 'aria-hidden=true on Material icon itself must still count as visible error DOM');
    assert(snap.turnPermHit.includes('权限遭拒。请检查您的账号权限和项目设置。'), 'nested data-turn-role=Model must populate turnPermHit');
    assert.strictEqual(hasRealModelTurnOutput(snap, 0, snap.turnPermHit), false, 'pure Chinese error card must not count as real model output');
    const cls = classifyAistudioPermissionFailure({
      cur: snap,
      preCount: 0,
      currentPerm: snap.turnPermHit,
      currentBannerPerm: snap.bannerPermHit,
      netFailuresSlice: [{ status: 403, url: 'https://example.invalid/GenerateContent' }],
      sawActivity: true,
      sawModelOutput: false,
      submissionUnknown: false,
    });
    assert.strictEqual(cls.reason, 'permission_denied');
    assert.strictEqual(cls.submission_state, 'rejected');
  }

  // 27e) Hidden aria-hidden="true" ancestor MUST still hide icon, and trailing nested User turn MUST block stale Model turn errors
  {
    const doc = new El('DOCUMENT');
    const hiddenWrap = new El('DIV', {
      attrs: { 'aria-hidden': 'true' },
      children: [new El('SPAN', { className: 'material-symbols-outlined', text: 'error_outline' })],
    });
    doc.append(new El('MS-CHAT-TURN', {
      children: [new El('DIV', { attrs: { 'data-turn-role': 'Model' }, children: [hiddenWrap, new El('DIV', { text: '权限遭拒。请检查您的账号权限和项目设置。' })] })],
    }));
    const snapHiddenAncestor = runInspect(doc);
    assert.strictEqual(snapHiddenAncestor.hasTurnErrorDom, false, 'aria-hidden=true on ancestor must remain hidden');

    const docUserLatest = new El('DOCUMENT');
    docUserLatest.append(new El('MS-CHAT-TURN', {
      children: [new El('DIV', {
        attrs: { 'data-turn-role': 'Model' },
        children: [
          new El('SPAN', { className: 'material-symbols-outlined', attrs: { 'aria-hidden': 'true' }, text: 'error_outline' }),
          new El('DIV', { text: '权限遭拒。请检查您的账号权限和项目设置。' }),
        ],
      })],
    }));
    docUserLatest.append(new El('MS-CHAT-TURN', {
      children: [new El('DIV', { attrs: { 'data-turn-role': 'User' }, text: 'Retry this please' })],
    }));
    const snapUserLatest = runInspect(docUserLatest);
    assert.strictEqual(snapUserLatest.turnPermHit, '', 'nested User turn must block stale prior Model error');
  }
}

// 28) settleAistudioGeneratingBeforeError preserves initialCur sawActivity/sawModelOutput & clamps deadline
(async () => {
  // 28a) initialCur had real model thought while generating=true; next cleared DOM to error card -> MUST stay unknown
  {
    const initialCur = {
      generating: true,
      modelTurnCount: 1,
      latestTurnText: '',
      latestNonErrorTurnText: '',
      hasTurnErrorDom: false,
      hasModelThought: true,
    };
    const nextCur = {
      generating: false,
      modelTurnCount: 1,
      latestTurnText: '权限遭拒。请检查您的账号权限和项目设置。',
      latestNonErrorTurnText: '权限遭拒。请检查您的账号权限和项目设置。',
      hasTurnErrorDom: true,
      hasModelThought: false,
      turnPermHit: '权限遭拒。请检查您的账号权限和项目设置。',
    };
    const settled = await settleAistudioGeneratingBeforeError({
      initialCur,
      initialNotice: 'Failed to generate content: permission denied. Please try again.',
      preCount: 0,
      totalDeadline: Date.now() + 10000,
      inspect: async () => nextCur,
      sleepFn: async () => {},
      sawActivity: false,
      sawModelOutput: false,
    });
    assert.strictEqual(settled.sawActivity, true);
    assert.strictEqual(settled.sawModelOutput, true);
    const cls = classifyAistudioPermissionFailure({
      cur: settled.snap,
      preCount: 0,
      currentPerm: settled.snap.turnPermHit,
      currentBannerPerm: 'Failed to generate content: permission denied. Please try again.',
      netFailuresSlice: [],
      sawActivity: settled.sawActivity,
      sawModelOutput: settled.sawModelOutput,
      submissionUnknown: false,
    });
    assert.strictEqual(cls.submission_state, 'unknown');
  }

  // 28b) Tick 1: initialCur generating=true with bare permission denied; next flips generating=false -> sawActivity=true keeps submission_state=unknown
  {
    const settled = await settleAistudioGeneratingBeforeError({
      initialCur: { generating: true, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false },
      initialNotice: 'permission denied',
      preCount: 0,
      totalDeadline: Date.now() + 10000,
      inspect: async () => ({ generating: false, modelTurnCount: 0, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: false, hasModelThought: false }),
      sleepFn: async () => {},
      sawActivity: false,
      sawModelOutput: false,
    });
    assert.strictEqual(settled.sawActivity, true);
    assert.strictEqual(settled.sawModelOutput, false);
    const cls = classifyAistudioPermissionFailure({
      cur: settled.snap,
      preCount: 0,
      currentPerm: 'permission denied',
      netFailuresSlice: [],
      sawActivity: settled.sawActivity,
      sawModelOutput: settled.sawModelOutput,
      submissionUnknown: false,
    });
    assert.strictEqual(cls.submission_state, 'unknown');
  }

  // 28c) Zero-output pure retryable rejection settles cleanly to rejected, and clamps sleep/inspect timeouts to totalDeadline
  {
    const sleeps = [];
    const inspectTimeouts = [];
    const settled = await settleAistudioGeneratingBeforeError({
      initialCur: { generating: true, modelTurnCount: 1, latestTurnText: '5:41 PM • 1.2s', latestNonErrorTurnText: '5:41 PM • 1.2s', hasTurnErrorDom: true, hasModelThought: false },
      initialNotice: 'Failed to generate content: permission denied. Please try again.',
      preCount: 0,
      totalDeadline: Date.now() + 300,
      inspect: async (t) => {
        inspectTimeouts.push(t);
        return { generating: false, modelTurnCount: 1, latestTurnText: '', latestNonErrorTurnText: '', hasTurnErrorDom: true, hasModelThought: false };
      },
      sleepFn: async (ms) => { sleeps.push(ms); },
      sawActivity: false,
      sawModelOutput: false,
    });
    assert.strictEqual(sleeps.length, 1);
    assert(sleeps[0] > 0 && sleeps[0] <= 300, 'sleep must be clamped to totalDeadline');
    assert.strictEqual(inspectTimeouts.length, 1);
    assert(inspectTimeouts[0] >= 1 && inspectTimeouts[0] <= 300, 'inspect timeout must be clamped to totalDeadline');
    assert.strictEqual(settled.sawModelOutput, false);
    const cls = classifyAistudioPermissionFailure({
      cur: settled.snap,
      preCount: 0,
      currentPerm: 'Failed to generate content: permission denied. Please try again.',
      netFailuresSlice: [],
      sawActivity: settled.sawActivity,
      sawModelOutput: settled.sawModelOutput,
      submissionUnknown: false,
    });
    assert.strictEqual(cls.submission_state, 'rejected');
  }

  console.log('ALL_28_CASES_OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run([node_bin, "-e", harness, str(worker_path)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("ALL_28_CASES_OK", proc.stdout)

    def test_delegate_live_tab_isolation_and_lifecycle_guards(self):
        wait_fn = self._function("waitForTarget")
        self.assertIn("isTargetOwnedByDelegate", wait_fn)

        restart_fn = self._function("restartAccountBrowser")
        self.assertIn("delegateTabs", restart_fn)

        dispatch_fn = self._function("dispatchDelegateTaskInHeadless")
        self.assertIn("createIsolatedPageTarget", dispatch_fn)
        self.assertIn("delegateTabs.set(cleanTaskId", dispatch_fn)
        self.assertIn("cdp.ws.readyState === WebSocket.OPEN", dispatch_fn)
        self.assertIn("if (!keepLiveDelegateTab)", dispatch_fn)
        self.assertIn("closeIsolatedPageTarget", dispatch_fn)
        # cdp.connect() must happen inside try { ... } so isolatedTarget is closed on connect failure
        self.assertLess(dispatch_fn.index("try {"), dispatch_fn.index("await cdp.connect()"))

        resume_fn = self._function("performResumeInHeadless")
        self.assertIn("delegateTabs.get(cleanDelegateId)", resume_fn)
        self.assertIn("!state.composerFound", resume_fn)
        self.assertIn("clearUnsentLiveDraft", resume_fn)
        self.assertIn("wroteLiveDraft = false", resume_fn)
        self.assertIn("if (!useLiveTab)", resume_fn)
        self.assertIn("tryAutoApproveInHeadless(safeLive)", resume_fn)
        self.assertIn("...liveMeta", resume_fn)
        self.assertIn("if (accountHasKeptSession(accountId))", resume_fn)

        close_acct_fn = self._function("closeWatcherAccount")
        self.assertIn("closeDelegateTab", close_acct_fn)

        kill_fn = self._function("killAllChromes")
        self.assertIn("delegateTabs", kill_fn)
        followup_fn = self._function("followupAistudioSession")
        self.assertIn("Emulation.setFocusEmulationEnabled", followup_fn)
        self.assertIn("Page.bringToFront", followup_fn)
        self.assertIn("req.cmd === 'close_delegate_tab'", self.src)
        self.assertIn("resolveDelegateTabAccount(req.task_id, req.url, req.account_id)", self.src)
        self.assertIn("hasLiveDelegateTabForResume(acctId, req.delegate_task_id, req.url)", self.src)

    def test_delegate_live_tab_runtime_lifecycle_and_isolation_behavior(self):
        import shutil
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available")
        worker_path = REPO_ROOT / "scripts" / "headless-resume-worker.mjs"
        harness = r"""
const fs = require('fs');
const assert = require('assert');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');

function slice(startMarker, endMarker) {
  const s = src.indexOf(startMarker);
  assert(s >= 0, 'missing start: ' + startMarker);
  const e = src.indexOf(endMarker, s);
  assert(e > s, 'missing end: ' + endMarker);
  return src.slice(s, e);
}

const partA = slice('function normalizeUiNoticeText(', 'async function runAiStudioWebInHeadless(');
const partB = slice('const activeAccounts = new Set();', 'async function followupAistudioSession(');

const closedTargets = [];
const sandbox = {
  Map, Set, Array, String, Number, Boolean, RegExp, Date, Promise, Object, Error,
  WebSocket: { OPEN: 1, CLOSED: 3 },
  aistudioSessions: new Map(),
  delegateTabs: new Map(),
  browserPool: new Map(),
  closeIsolatedPageTarget: async (port, targetId) => { closedTargets.push({ port, targetId }); },
};
vm.createContext(sandbox);
vm.runInContext(
  partA + '\n' + partB + '\nthis.__exports = { hasRealModelTurnOutput, PURE_AISTUDIO_UI_ERROR_NOTICE_RE, activeAccounts, inFlightAccountCounts, aistudioSessions, delegateTabs, browserPool, beginAccountWork, endAccountWork, syncAccountActiveState, hasLiveDelegateTabForResume, resolveDelegateTabAccount, closeDelegateTab };',
  sandbox
);

(async () => {
  const {
    hasRealModelTurnOutput,
    PURE_AISTUDIO_UI_ERROR_NOTICE_RE,
    activeAccounts,
    inFlightAccountCounts,
    aistudioSessions,
    delegateTabs,
    browserPool,
    beginAccountWork,
    endAccountWork,
    syncAccountActiveState,
    hasLiveDelegateTabForResume,
    resolveDelegateTabAccount,
    closeDelegateTab,
  } = sandbox.__exports;

  // 1) Length guard (>=240) & tightened Chinese suffix whitelist on PURE_AISTUDIO_UI_ERROR_NOTICE_RE
  const zhProse = 'Failed to generate content, 这里是模型已经写出的正文结论';
  assert.strictEqual(PURE_AISTUDIO_UI_ERROR_NOTICE_RE.test(zhProse), false);
  assert.strictEqual(hasRealModelTurnOutput({
    modelTurnCount: 1,
    latestNonErrorTurnText: zhProse,
    hasTurnErrorDom: true,
    hasModelThought: false,
    turnQuotaHit: zhProse,
  }, 0, zhProse), true);

  const zhPure = 'Failed to generate content, 权限遭拒。请重试';
  assert.strictEqual(PURE_AISTUDIO_UI_ERROR_NOTICE_RE.test(zhPure), true);
  assert.strictEqual(hasRealModelTurnOutput({
    modelTurnCount: 1,
    latestNonErrorTurnText: zhPure,
    hasTurnErrorDom: true,
    hasModelThought: false,
    turnPermHit: zhPure,
  }, 0, zhPure), false);

  const longNotice = 'Permission denied. ' + 'Please try again. '.repeat(20);
  assert(longNotice.length >= 240);
  assert.strictEqual(hasRealModelTurnOutput({
    modelTurnCount: 1,
    latestNonErrorTurnText: longNotice,
    hasTurnErrorDom: true,
    hasModelThought: false,
    turnPermHit: longNotice,
  }, 0, longNotice), true);

  // 2) inFlightAccountCounts vs delegateTabs hold: closing tab while RPC is in-flight keeps activeAccounts
  browserPool.set('acct-2', { lastUsedAt: 0 });
  const fakeCdpClosed = [];
  const fakeCdp = { ws: { readyState: 1 }, close: () => fakeCdpClosed.push('closed') };
  const baseUrl = 'https://' + 'gemini.google.com/app/';
  const tabUrl = baseUrl + 'abcdef123456';
  const rawTabUrl = 'https://' + 'gemini.google.com/u/0/app/abcdef123456?pli=1&hl=zh-CN';
  delegateTabs.set('dt-live1', {
    cdp: fakeCdp,
    targetId: 'T-1',
    accountId: 'acct-2',
    chatUrl: rawTabUrl,
    convId: 'abcdef123456',
    port: 55111,
  });

  // 3) resolveDelegateTabAccount resolves by task_id, then by normalized convId or raw URL when task_id/account_id omitted
  assert.strictEqual(resolveDelegateTabAccount('dt-live1', '', ''), 'acct-2');
  assert.strictEqual(resolveDelegateTabAccount('', tabUrl, ''), 'acct-2');
  assert.strictEqual(resolveDelegateTabAccount('', rawTabUrl, ''), 'acct-2');
  assert.strictEqual(resolveDelegateTabAccount('', baseUrl + 'unknown999', 'acct-1'), 'acct-1');

  // 4) hasLiveDelegateTabForResume allows isolated live-tab resume even when AI Studio holds same account
  aistudioSessions.set('s-1', { accountId: 'acct-2', cdp: { send: async () => {}, close: () => {} } });
  assert.strictEqual(hasLiveDelegateTabForResume('acct-2', 'dt-live1', tabUrl), true);
  assert.strictEqual(hasLiveDelegateTabForResume('acct-2', 'dt-live1', rawTabUrl), true);
  assert.strictEqual(hasLiveDelegateTabForResume('acct-2', 'dt-live1', baseUrl + 'other999999'), false);
  fakeCdp.ws.readyState = 3;
  assert.strictEqual(hasLiveDelegateTabForResume('acct-2', 'dt-live1', tabUrl), false);
  fakeCdp.ws.readyState = 1;
  aistudioSessions.delete('s-1');

  // 5) In-flight RPC protection against premature activeAccounts.delete during closeDelegateTab (matched by normalized URL against raw /u/0/ chatUrl)
  beginAccountWork('acct-2');
  assert.strictEqual(activeAccounts.has('acct-2'), true);
  const closeRes = await closeDelegateTab('', tabUrl);
  assert.strictEqual(closeRes.closed, true);
  assert.strictEqual(closeRes.task_id, 'dt-live1');
  assert.strictEqual(fakeCdpClosed.length, 1);
  assert.deepStrictEqual(closedTargets, [{ port: 55111, targetId: 'T-1' }]);
  // Still in-flight, so acct-2 MUST remain active
  assert.strictEqual(activeAccounts.has('acct-2'), true);
  assert.strictEqual(inFlightAccountCounts.get('acct-2'), 1);
  // Once RPC ends and no hold remains, acct-2 is released
  endAccountWork('acct-2');
  assert.strictEqual(activeAccounts.has('acct-2'), false);
  assert.strictEqual(inFlightAccountCounts.has('acct-2'), false);

  // 6) syncAccountActiveState keeps active when hold exists even if inFlight is 0
  delegateTabs.set('dt-live2', { cdp: fakeCdp, targetId: 'T-2', accountId: 'acct-2', chatUrl: tabUrl, convId: 'abcdef123456', port: 55111 });
  syncAccountActiveState('acct-2');
  assert.strictEqual(activeAccounts.has('acct-2'), true);
  delegateTabs.delete('dt-live2');
  syncAccountActiveState('acct-2');
  assert.strictEqual(activeAccounts.has('acct-2'), false);

  console.log('LIVE_TAB_RUNTIME_OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run([node_bin, "-e", harness, str(worker_path)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("LIVE_TAB_RUNTIME_OK", proc.stdout)

    def test_gemini_home_inspect_and_settled_ignore_sidebar_and_hidden_spinners(self):
        import shutil
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available")
        worker_path = REPO_ROOT / "scripts" / "headless-resume-worker.mjs"
        harness = r"""
const fs = require('fs');
const assert = require('assert');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');

function extractTemplate(source, anchor) {
  const idx = source.indexOf(anchor);
  assert(idx >= 0, 'missing anchor: ' + anchor);
  const startTick = source.indexOf('`', idx);
  assert(startTick >= 0, 'missing opening backtick for: ' + anchor);
  let i = startTick + 1;
  while (i < source.length) {
    if (source[i] === '\\') { i += 2; continue; }
    if (source[i] === '`') return source.slice(startTick + 1, i);
    i++;
  }
  throw new Error('unterminated template for: ' + anchor);
}

const composerBlockStart = src.indexOf('const GEMINI_HOME_URL_RE =');
const composerBlockEnd = src.indexOf('const ACCOUNT_ID_RE =', composerBlockStart);
assert(composerBlockStart >= 0 && composerBlockEnd > composerBlockStart, 'missing GEMINI composer shared constants');
const sharedGemini = new Function(src.slice(composerBlockStart, composerBlockEnd) + '\nreturn { GEMINI_HOME_URL_RE, GEMINI_COMPOSER_SELS, FIND_GEMINI_COMPOSER_EXPR };')();
const { GEMINI_HOME_URL_RE, FIND_GEMINI_COMPOSER_EXPR } = sharedGemini;

const inspectHomeCode = vm.runInNewContext('`' + extractTemplate(src, 'const inspectHomeExpr = `') + '`', { FIND_GEMINI_COMPOSER_EXPR });
const settledProbeCode = vm.runInNewContext('`' + extractTemplate(src, 'async function waitForGeminiSettled(') + '`');
const inspectPageFnStart = src.indexOf('function buildInspectPageExpr(');
const inspectPageFnEnd = src.indexOf('async function ensureLockedModelInHeadless(', inspectPageFnStart);
assert(inspectPageFnStart >= 0 && inspectPageFnEnd > inspectPageFnStart, 'missing buildInspectPageExpr');
const buildInspectPageExpr = new Function('SENTINEL', 'APP_MENTION_NAME', 'FIND_GEMINI_COMPOSER_EXPR', src.slice(inspectPageFnStart, inspectPageFnEnd) + '\nreturn buildInspectPageExpr;')('[NEED_MCP_RESUME]', 'Web AI Local MCP', FIND_GEMINI_COMPOSER_EXPR);
const inspectPageCode = buildInspectPageExpr('conv123', '');

function matchSingle(el, sel) {
  const s = sel.trim();
  if (!s) return false;
  const parts = s.match(/(?:\[[^\]]*\]|[^\s])+/g) || [];
  if (parts.length > 1) {
    if (!matchSingle(el, parts[parts.length - 1])) return false;
    let cur = el.parentElement;
    for (let i = parts.length - 2; i >= 0; i--) {
      let ok = false;
      while (cur) {
        if (matchSingle(cur, parts[i])) { ok = true; cur = cur.parentElement; break; }
        cur = cur.parentElement;
      }
      if (!ok) return false;
    }
    return true;
  }
  let rest = s;
  const tagM = rest.match(/^([A-Za-z0-9_-]+)/);
  if (tagM) {
    if (el.tagName !== tagM[1].toUpperCase()) return false;
    rest = rest.slice(tagM[0].length);
  }
  while (rest) {
    if (rest.startsWith('.')) {
      const m = rest.match(/^\.([A-Za-z0-9_-]+)/);
      if (!m || !el.classList.includes(m[1])) return false;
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
  return sel.split(',').some((p) => matchSingle(el, p));
}

class El {
  constructor(tag, opts = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...(opts.attrs || {}) };
    this.classList = String(opts.className || '').split(/\s+/).filter(Boolean);
    this.rect = opts.rect || { width: 100, height: 30 };
    this.style = opts.style || { display: 'block', visibility: 'visible' };
    this.innerText = opts.text || '';
    this.textContent = opts.text || '';
    this.disabled = Boolean(opts.disabled);
    this.children = [];
    this.parentElement = null;
    for (const ch of (opts.children || [])) this.append(ch);
  }
  append(ch) { ch.parentElement = this; this.children.push(ch); return ch; }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? String(this.attrs[k]) : null; }
  getBoundingClientRect() { return this.rect; }
  matches(sel) { return matchesSelector(this, sel); }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (matchesSelector(cur, sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  contains(node) {
    let cur = node;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentElement;
    }
    return false;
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

function evalExpr(code, doc) {
  const sandbox = {
    document: doc,
    location: { href: 'https://' + 'gemini.google.com/app' },
    getComputedStyle: (el) => el.style || {},
    Array,
    Boolean,
    String,
    RegExp,
  };
  return vm.runInNewContext(code, sandbox);
}

// 1) Hidden & visible spinners inside bard-sidenav / side-navigation-v2 / mat-sidenav / model-response / user-query and hidden stop button MUST NOT trigger uploading/generating/loading
{
  const doc = new El('DOCUMENT');
  const sidenav = new El('BARD-SIDENAV', {
    children: [
      new El('MAT-PROGRESS-SPINNER', { rect: { width: 0, height: 0 } }),
      new El('MAT-PROGRESS-SPINNER', { rect: { width: 24, height: 24 } }),
    ],
  });
  const sidenavV2 = new El('SIDE-NAVIGATION-V2', {
    children: [new El('MAT-PROGRESS-SPINNER', { rect: { width: 20, height: 20 } })],
  });
  const matSidenav = new El('MAT-SIDENAV', {
    children: [new El('MAT-PROGRESS-SPINNER', { rect: { width: 20, height: 20 } })],
  });
  const modelResp = new El('MODEL-RESPONSE', {
    children: [new El('MAT-PROGRESS-SPINNER', { rect: { width: 20, height: 20 } })],
  });
  const userQuery = new El('USER-QUERY', {
    children: [new El('MAT-PROGRESS-SPINNER', { rect: { width: 20, height: 20 } })],
  });
  const composer = new El('DIV', { className: 'ql-editor', attrs: { contenteditable: 'true' } });
  const rich = new El('RICH-TEXTAREA', { children: [composer] });
  const picker = new El('BUTTON', { className: 'input-area-switch', text: 'Pro' });
  const hiddenStop = new El('BUTTON', { attrs: { 'aria-label': '停止' }, rect: { width: 0, height: 0 } });
  const displayNoneSpin = new El('MAT-PROGRESS-SPINNER', { rect: { width: 16, height: 16 }, style: { display: 'none', visibility: 'visible' } });
  const visHiddenSpin = new El('MAT-PROGRESS-SPINNER', { rect: { width: 16, height: 16 }, style: { display: 'block', visibility: 'hidden' } });
  const inputContainer = new El('INPUT-CONTAINER', { children: [rich, picker, hiddenStop, displayNoneSpin, visHiddenSpin] });
  // Visible generic spinner in <main> outside uploadScopes MUST NOT trigger uploading when uploadScopes exist
  const unrelatedMainSpin = new El('MAT-PROGRESS-SPINNER', { rect: { width: 18, height: 18 } });
  const mainBanner = new El('MAIN', { children: [unrelatedMainSpin, modelResp, userQuery, inputContainer] });
  doc.append(sidenav);
  doc.append(sidenavV2);
  doc.append(matSidenav);
  doc.append(mainBanner);

  const home = evalExpr(inspectHomeCode, doc);
  assert.strictEqual(home.composerFound, true);
  assert.strictEqual(home.uploading, false, 'sidebar/message/hidden/out-of-scope spinners must not set uploading=true');
  assert.strictEqual(home.generating, false, 'hidden stop button must not set generating=true');

  // Remove unrelatedMainSpin to verify waitForGeminiSettled ignores mat-sidenav/model-response/user-query spinners
  mainBanner.children = mainBanner.children.filter((c) => c !== unrelatedMainSpin);
  const settled = evalExpr(settledProbeCode, doc);
  assert.strictEqual(settled.label, 'Pro', 'button.input-area-switch must be recognized as picker');
  assert.strictEqual(settled.loading, false, 'sidebar & message spinners must not block waitForGeminiSettled');

  // Explicit .uploading fallback outside uploadScopes still sets uploading=true
  mainBanner.append(new El('DIV', { className: 'uploading', rect: { width: 20, height: 20 } }));
  const homeUploadingFallback = evalExpr(inspectHomeCode, doc);
  assert.strictEqual(homeUploadingFallback.uploading, true, '.uploading element must trigger uploading=true');
}

// 2) Visible spinner inside input-container DOES set uploading=true, and visible Stop button DOES set generating=true
{
  const doc = new El('DOCUMENT');
  const composer = new El('DIV', { className: 'ql-editor', attrs: { contenteditable: 'true' } });
  const rich = new El('RICH-TEXTAREA', { children: [composer] });
  const uploadSpin = new El('MAT-PROGRESS-SPINNER', { rect: { width: 18, height: 18 } });
  const stopBtn = new El('BUTTON', { attrs: { 'aria-label': 'Stop' }, rect: { width: 32, height: 32 } });
  const inputContainer = new El('INPUT-CONTAINER', { children: [rich, uploadSpin, stopBtn] });
  doc.append(inputContainer);

  const home = evalExpr(inspectHomeCode, doc);
  assert.strictEqual(home.uploading, true);
  assert.strictEqual(home.generating, true);

  const settled = evalExpr(settledProbeCode, doc);
  assert.strictEqual(settled.loading, true);
}

// 3) Hidden ql-editor MUST NOT count as composerFound in BOTH inspectHomeExpr and buildInspectPageExpr, while visible [role="textbox"][contenteditable="true"] fallback DOES and exposes composerText
{
  const doc = new El('DOCUMENT');
  const hiddenQl = new El('DIV', { className: 'ql-editor', attrs: { contenteditable: 'true' }, style: { display: 'none', visibility: 'visible' }, text: '' });
  const visHiddenQl = new El('DIV', { className: 'ql-editor', attrs: { contenteditable: 'true' }, style: { display: 'block', visibility: 'hidden' }, text: 'hidden-draft' });
  const visibleTb = new El('DIV', { attrs: { role: 'textbox', contenteditable: 'true' }, text: '@Web AI Local MCP 继续' });
  doc.append(new El('RICH-TEXTAREA', { children: [hiddenQl, visHiddenQl] }));
  assert.strictEqual(evalExpr(inspectHomeCode, doc).composerFound, false, 'display:none / visibility:hidden ql-editor must not set composerFound=true');
  const pageSandbox = {
    document: doc,
    location: { href: 'https://' + 'gemini.google.com/app/conv123', pathname: '/app/conv123' },
    getComputedStyle: (el) => el.style || {},
    Array, Boolean, String, RegExp,
  };
  const pageBefore = vm.runInNewContext(inspectPageCode, pageSandbox);
  assert.strictEqual(pageBefore.composerFound, false, 'buildInspectPageExpr must also reject hidden ql-editor');
  doc.children[0].append(visibleTb);
  assert.strictEqual(evalExpr(inspectHomeCode, doc).composerFound, true, 'visible role=textbox fallback must set composerFound=true');
  const pageAfter = vm.runInNewContext(inspectPageCode, pageSandbox);
  assert.strictEqual(pageAfter.composerFound, true, 'buildInspectPageExpr must find visible role=textbox outside <main>');
  assert.strictEqual(pageAfter.composerText, '@Web AI Local MCP 继续', 'buildInspectPageExpr must read text from visible textbox rather than hidden ql-editor');
}

// 3b) GEMINI_HOME_URL_RE matches bare /app home (with optional /u/N, query, hash) and rejects conversation sub-paths
assert.strictEqual(GEMINI_HOME_URL_RE.test('https://gemini.google.com/app'), true);
assert.strictEqual(GEMINI_HOME_URL_RE.test('https://gemini.google.com/u/1/app/?hl=zh-CN#top'), true);
assert.strictEqual(GEMINI_HOME_URL_RE.test('https://gemini.google.com/app/abc123def'), false, 'conversation sub-path must force useNavigate=true');

// 4) reloadGeminiHomeAndWait enforces document epoch strictly: transient eval errors do NOT flip sawNewDoc, requireNewDoc rejects stale DOM, and useNavigate + isLogin work
const reloadStart = src.indexOf('async function reloadGeminiHomeAndWait(');
const reloadEnd = src.indexOf('async function captureAistudioEvidence(', reloadStart);
assert(reloadStart >= 0 && reloadEnd > reloadStart, 'missing reloadGeminiHomeAndWait');
const reloadGeminiHomeAndWait = new Function('sleep', src.slice(reloadStart, reloadEnd) + '\nreturn reloadGeminiHomeAndWait;')(async () => {});

(async () => {
  // 4a) Transient eval error while OLD doc is still alive MUST NOT set sawNewDoc=true; only __reloadCleared=true on fresh doc unlocks return
  {
    const sent = [];
    const pageCtx = { globalThis: {} };
    let tick = 0;
    const fakeCdp = {
      async send(method, params) { sent.push({ method, params }); return {}; },
      async evalJs(expr) {
        if (expr.includes('__mcpGeminiReloadToken =')) {
          return vm.runInNewContext(expr, pageCtx);
        }
        tick += 1;
        if (tick === 1) {
          // Transient eval timeout on old doc (still alive, globalThis NOT cleared)
          throw new Error('CDP eval timeout');
        }
        if (tick === 2) {
          // Still on OLD doc with stale token and composerFound=true -> must NOT return yet!
          return vm.runInNewContext(expr, { ...pageCtx, __mockHome: { href: 'https://gemini.google.com/app', isLogin: false, composerFound: true } });
        }
        if (tick === 3) {
          // Old doc actually unloads now -> new context created
          pageCtx.globalThis = {};
          throw new Error('Execution context was destroyed');
        }
        if (tick === 4) {
          return vm.runInNewContext(expr, { ...pageCtx, __mockHome: { href: 'https://gemini.google.com/app', isLogin: false, composerFound: false } });
        }
        return vm.runInNewContext(expr, { ...pageCtx, __mockHome: { href: 'https://gemini.google.com/app', isLogin: false, composerFound: true } });
      },
    };
    const res = await reloadGeminiHomeAndWait({
      cdp: fakeCdp,
      inspectHomeExpr: '__mockHome',
      totalDeadline: Date.now() + 60000,
      useNavigate: false,
      requireNewDoc: true,
      sleepFn: async () => {},
    });
    assert.strictEqual(res.ok, true);
    assert.strictEqual(res.sawNewDoc, true);
    assert.strictEqual(tick, 5, 'transient eval error at tick 1 must not allow stale tick 2 to pass');
    assert.deepStrictEqual(sent.map((s) => s.method), ['Page.bringToFront', 'Page.reload']);
    assert.strictEqual(sent[1].params.ignoreCache, true);
  }

  // 4b) requireNewDoc=true MUST reject stale old doc even if unloadGraceDeadline expires before waitDeadline
  {
    const pageCtx = { globalThis: {} };
    let ticks = 0;
    const fakeCdp = {
      async send() { return {}; },
      async evalJs(expr) {
        if (expr.includes('__mcpGeminiReloadToken =')) return vm.runInNewContext(expr, pageCtx);
        ticks += 1;
        return vm.runInNewContext(expr, { ...pageCtx, __mockHome: { href: 'https://gemini.google.com/app', isLogin: false, composerFound: true } });
      },
    };
    const origNow = Date.now;
    let fakeNow = 1_700_000_000_000;
    Date.now = () => fakeNow;
    try {
      const res = await reloadGeminiHomeAndWait({
        cdp: fakeCdp,
        inspectHomeExpr: '__mockHome',
        totalDeadline: fakeNow + 60000,
        waitBudgetMs: 12000,
        reserveMs: 1000,
        useNavigate: false,
        requireNewDoc: true,
        sleepFn: async () => { fakeNow += 4500; },
      });
      assert.strictEqual(res.ok, false, 'requireNewDoc=true must never return ok:true on stale pre-reload DOM');
      assert.strictEqual(res.sawNewDoc, false);
      assert(ticks >= 2, 'must have polled past unloadGraceDeadline');
    } finally {
      Date.now = origNow;
    }
  }

  // 4c) useNavigate=true calls Page.navigate and surfaces authRequired immediately when redirected to login
  {
    const sent = [];
    const fakeCdp = {
      async send(method, params) { sent.push({ method, params }); return {}; },
      async evalJs(expr) {
        if (expr.includes('__mcpGeminiReloadToken =')) return true;
        return { href: 'https://accounts.google.com/ServiceLogin', isLogin: true, composerFound: false, __reloadCleared: false };
      },
    };
    const res = await reloadGeminiHomeAndWait({
      cdp: fakeCdp,
      inspectHomeExpr: '({})',
      totalDeadline: Date.now() + 60000,
      useNavigate: true,
      sleepFn: async () => {},
    });
    assert.strictEqual(res.ok, false);
    assert.strictEqual(res.authRequired, true);
    assert.deepStrictEqual(sent.map((s) => s.method), ['Page.bringToFront', 'Page.navigate']);
  }

  assert(src.includes('gemini-no-composer-'), 'missing no_composer diagnostic screenshot prefix');
  assert(!src.includes("needs_human: true, reason: 'no_composer'"), 'no_composer must not force needs_human=true when not on login page');
  console.log('HOME_INSPECT_SETTLED_DOM_OK');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run([node_bin, "-e", harness, str(worker_path)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("HOME_INSPECT_SETTLED_DOM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
