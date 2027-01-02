"""Real end-to-end Playwright worker tests for v3.0 M2 (`scripts/worker/playwright-worker.mjs`).

Launches the actual NDJSON worker subprocess + real headless Chrome against an
ephemeral localhost mock HTTP server serving Gemini & AI Studio UI pages.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import headless_resume

WORKER_SCRIPT = REPO_ROOT / "scripts" / "worker" / "playwright-worker.mjs"

_GEMINI_APPROVE_HTML = """<!doctype html><html><body>
  <main>
    <div role="dialog" aria-modal="true">
      <p>Allow Web AI Local MCP to run tool?</p>
      <div id="status">waiting</div>
      <button type="button" onclick="document.getElementById('status').textContent='once'">Allow once</button>
      <button type="button" onclick="document.getElementById('status').textContent='always'">Always allow</button>
      <button type="button">Cancel</button>
    </div>
    <div role="textbox" contenteditable="true" id="composer"></div>
  </main>
</body></html>"""

_GEMINI_RESUME_HTML = """<!doctype html><html><body>
  <main>
    <div id="submitted"></div>
    <div role="textbox" contenteditable="true" id="composer"></div>
    <button type="button" aria-label="Send" onclick="
      const c = document.getElementById('composer');
      document.getElementById('submitted').textContent = c.textContent;
      c.textContent = '';
    ">Send</button>
  </main>
</body></html>"""

_GEMINI_SENTINEL_HTML = """<!doctype html><html><body>
  <main>
    <model-response><p>Work paused.</p><p>[NEED_MCP_RESUME]</p></model-response>
    <div id="submitted"></div>
    <div role="textbox" contenteditable="true" id="composer"></div>
    <button type="button" aria-label="Send" onclick="
      const c = document.getElementById('composer');
      document.getElementById('submitted').textContent = c.textContent;
      c.textContent = '';
    ">Send</button>
  </main>
</body></html>"""

_GEMINI_DRAFT_HTML = """<!doctype html><html><body>
  <main>
    <model-response>Work paused.\n[NEED_MCP_RESUME]</model-response>
    <div role="textbox" contenteditable="true" id="composer">unsent user draft</div>
    <button type="button" aria-label="Send">Send</button>
  </main>
</body></html>"""

_GEMINI_STUCK_SUBMIT_HTML = """<!doctype html><html><body>
  <main>
    <user-query>Initial request</user-query>
    <model-response>Work paused.\n[NEED_MCP_RESUME]</model-response>
    <div role="textbox" contenteditable="true" id="composer"></div>
    <button type="button" aria-label="Send">Send</button>
  </main>
</body></html>"""

_GEMINI_OBSERVED_HTML = """<!doctype html><html><body>
  <main>
    <user-query>Initial request</user-query>
    <user-query>Resumed turn</user-query>
    <model-response>New progress observed after pending submit.</model-response>
    <div role="textbox" contenteditable="true" id="composer"></div>
    <button type="button" aria-label="Send">Send</button>
  </main>
</body></html>"""

_GEMINI_DELETE_HTML = """<!doctype html><html><body>
  <nav style="position:fixed;left:0;top:0;width:240px;height:400px;">
    <div id="row" style="display:flex;align-items:center;">
      <a href="/app/delete_case" style="display:inline-block;width:140px;height:24px;">Delete target</a>
      <button type="button" aria-label="More options" onclick="document.getElementById('menu').style.display='block'">...</button>
    </div>
    <div id="menu" role="menu" style="display:none;">
      <button type="button" role="menuitem" onclick="document.getElementById('dlg').style.display='block'">Delete</button>
    </div>
  </nav>
  <div id="dlg" role="dialog" aria-modal="true" style="display:none;position:fixed;left:280px;top:60px;z-index:10;">
    <p>Delete chat?</p>
    <button type="button" onclick="document.getElementById('row').remove(); document.getElementById('dlg').style.display='none';">Delete</button>
    <button type="button">Cancel</button>
  </div>
  <main style="margin-left:420px;">
    <a href="/app/delete_case" style="position:fixed;left:500px;top:20px;width:120px;height:24px;">Decoy main link</a>
  </main>
</body></html>"""

_GEMINI_DISPATCH_HTML = """<!doctype html><html><body>
  <main>
    <input type="file" id="att" multiple />
    <div role="textbox" contenteditable="true" id="composer"></div>
    <button type="button" aria-label="Send" onclick="history.pushState({}, '', '/app/conv_pw_123')">Send</button>
  </main>
</body></html>"""

_AISTUDIO_HTML = """<!doctype html><html><body>
  <aside>
    <button type="button" class="model-selector-card"><div>Gemini Pro</div><div>gemini-2.5-pro</div><div>Frontier intelligence</div></button>
  </aside>
  <main>
    <div id="turns"></div>
    <textarea aria-label="Prompt" id="prompt"></textarea>
    <button type="button" onclick="
      const t = document.createElement('div');
      t.setAttribute('data-turn-role', 'Model');
      const v = document.getElementById('prompt').value;
      t.textContent = 'ECHO:' + v;
      document.getElementById('turns').appendChild(t);
    ">Run</button>
  </main>
</body></html>"""


class _MockHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        routes = {
            "/app/approve_case": _GEMINI_APPROVE_HTML,
            "/app/resume_case": _GEMINI_RESUME_HTML,
            "/app/sentinel_case": _GEMINI_SENTINEL_HTML,
            "/app/draft_case": _GEMINI_DRAFT_HTML,
            "/app/stuck_submit_case": _GEMINI_STUCK_SUBMIT_HTML,
            "/app/observed_case": _GEMINI_OBSERVED_HTML,
            "/app/delete_case": _GEMINI_DELETE_HTML,
            "/app": _GEMINI_DISPATCH_HTML,
            "/prompts/new_chat": _AISTUDIO_HTML,
        }
        body = routes.get(self.path, _GEMINI_RESUME_HTML).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestV3PlaywrightWorker(unittest.TestCase):
    def test_browser_pool_preserves_macos_real_keychain(self) -> None:
        src = (REPO_ROOT / "scripts" / "worker" / "browser-pool.mjs").read_text(encoding="utf-8")
        self.assertIn("ignoreDefaultArgs", src)
        self.assertIn("--use-mock-keychain", src)
        self.assertIn("--password-store=basic", src)
        self.assertIn("--profile-directory=Default", src)

    def test_resolve_worker_script_selects_playwright_by_default(self) -> None:
        old = os.environ.get("MCP_WORKER_ENGINE")
        has_pw = (REPO_ROOT / "node_modules" / "playwright-core").is_dir()
        try:
            os.environ.pop("MCP_WORKER_ENGINE", None)
            expected_default = WORKER_SCRIPT if has_pw else headless_resume._WORKER_SCRIPT
            self.assertEqual(headless_resume._resolve_worker_script(), expected_default)
            os.environ["MCP_WORKER_ENGINE"] = "legacy"
            self.assertEqual(headless_resume._resolve_worker_script(), headless_resume._WORKER_SCRIPT)
            os.environ["MCP_WORKER_ENGINE"] = "playwright"
            if has_pw:
                self.assertEqual(headless_resume._resolve_worker_script(), WORKER_SCRIPT)
            else:
                with self.assertRaises(RuntimeError):
                    headless_resume._resolve_worker_script()
        finally:
            if old is None:
                os.environ.pop("MCP_WORKER_ENGINE", None)
            else:
                os.environ["MCP_WORKER_ENGINE"] = old

    def test_real_playwright_worker_rpc_end_to_end(self) -> None:
        if not (REPO_ROOT / "node_modules" / "playwright-core").is_dir():
            self.skipTest("playwright-core not installed")

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()

        with tempfile.TemporaryDirectory() as td:
            att_file = Path(td) / "note.txt"
            att_file.write_text("hello attachment", encoding="utf-8")

            env = os.environ.copy()
            env["MCP_WATCHER_PROFILES_DIR"] = str(Path(td) / "profiles")
            env["MCP_ALLOW_LOCAL_TEST_URLS"] = "1"
            proc = subprocess.Popen(
                ["node", str(WORKER_SCRIPT)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )

            def rpc(payload: dict) -> dict:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    err = proc.stderr.read() if proc.stderr else ""
                    self.fail(f"worker exited unexpectedly: {err}")
                return json.loads(line)

            try:
                # 1. Auto-approve button click (must return legacy reason + action)
                r1 = rpc({
                    "id": "r1",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/approve_case",
                    "resume_attempt_id": "a1b2c3d4e1",
                })
                self.assertTrue(r1.get("ok"), r1)
                self.assertEqual(r1.get("action"), "approved")
                self.assertEqual(r1.get("reason"), "approved_permission")
                self.assertNotIn("resume_attempt", r1)
                self.assertTrue(headless_resume._safe_resume_ack(r1, {}, {"id": "a1b2c3d4e1", "kind": "sentinel"}, False))

                # 2. Resume composer submission (must echo reason + resume_attempt for _safe_resume_ack)
                r2 = rpc({
                    "id": "r2",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/resume_case",
                    "delegate_prompt": "@Web AI Local MCP 继续",
                    "resume_attempt_id": "a1b2c3d4e2",
                })
                self.assertTrue(r2.get("ok"), r2)
                self.assertEqual(r2.get("action"), "resumed")
                self.assertEqual(r2.get("reason"), "delegate_nudged")
                self.assertEqual(r2.get("resume_attempt", {}).get("id"), "a1b2c3d4e2")
                self.assertEqual(r2.get("resume_attempt", {}).get("kind"), "nudge")
                self.assertTrue(headless_resume._safe_resume_ack(r2, {}, {"id": "a1b2c3d4e2", "kind": "nudge"}, True))

                # 3. Dispatch with real attachment + URL transition + chatUrl/attachedCount contract + close_delegate_tab
                r3 = rpc({
                    "id": "r3",
                    "cmd": "dispatch",
                    "task_id": "task-pw-1",
                    "account_id": "test-acct",
                    "prompt_text": "run audit",
                    "attachments": [str(att_file)],
                    "base_url": f"http://127.0.0.1:{port}/app",
                })
                self.assertTrue(r3.get("ok"), r3)
                self.assertEqual(r3.get("convId"), "conv_pw_123")
                self.assertTrue(str(r3.get("chatUrl") or "").endswith("/app/conv_pw_123"))
                self.assertEqual(r3.get("attachedCount"), 1)
                self.assertEqual(r3.get("attachmentsCount"), 1)
                self.assertTrue(r3.get("liveDelegateTab"))

                r3_close = rpc({"id": "r3c", "cmd": "close_delegate_tab", "task_id": "task-pw-1"})
                self.assertTrue(r3_close.get("ok"))
                self.assertTrue(r3_close.get("closed"))

                # 4. AI Studio web + kept session followup + close (must return both text & reply + submission_state)
                r4 = rpc({
                    "id": "r4",
                    "cmd": "aistudio_web",
                    "account_id": "test-acct",
                    "prompt_text": "turn-1",
                    "keep_session": True,
                    "timeout_ms": 15000,
                    "base_url": f"http://127.0.0.1:{port}/prompts/new_chat",
                })
                self.assertTrue(r4.get("ok"), r4)
                self.assertEqual(r4.get("reply"), "ECHO:turn-1")
                self.assertEqual(r4.get("text"), "ECHO:turn-1")
                self.assertEqual(r4.get("reason"), "completed")
                self.assertEqual(r4.get("submission_state"), "confirmed")
                self.assertTrue(r4.get("keep_session"))
                sid = r4.get("session_id")
                self.assertTrue(sid)

                r5 = rpc({
                    "id": "r5",
                    "cmd": "aistudio_followup",
                    "session_id": sid,
                    "prompt_text": "turn-2",
                    "timeout_ms": 15000,
                })
                self.assertTrue(r5.get("ok"), r5)
                self.assertEqual(r5.get("reply"), "ECHO:turn-2")
                self.assertEqual(r5.get("text"), "ECHO:turn-2")
                self.assertEqual(r5.get("account_id"), "test-acct")

                r5_close = rpc({"id": "r5c", "cmd": "aistudio_close", "session_id": sid})
                self.assertTrue(r5_close.get("ok"))
                self.assertTrue(r5_close.get("closed"))

                r5_gone = rpc({"id": "r5g", "cmd": "aistudio_followup", "session_id": sid, "prompt_text": "after-close"})
                self.assertFalse(r5_gone.get("ok"))
                self.assertEqual(r5_gone.get("reason"), "session_gone")

                # 4b. Batch 2 resume guards: no_sentinel, draft_present, sentinel resume + already_resumed dedup, observe_pending
                r_no_sent = rpc({
                    "id": "r_no_sent",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/resume_case",
                })
                self.assertFalse(r_no_sent.get("ok"))
                self.assertEqual(r_no_sent.get("reason"), "no_sentinel")
                pm = r_no_sent.get("progress_meter")
                self.assertIsInstance(pm, dict)
                self.assertIsInstance(pm.get("user_turns"), int)
                self.assertIsInstance(pm.get("model_turns"), int)
                self.assertIsInstance(pm.get("visible_chars"), int)
                self.assertIsInstance(pm.get("fingerprint_hash"), str)

                r_draft = rpc({
                    "id": "r_draft",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/draft_case",
                })
                self.assertFalse(r_draft.get("ok"))
                self.assertEqual(r_draft.get("reason"), "draft_present")

                r_sent = rpc({
                    "id": "r_sent",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/sentinel_case",
                })
                self.assertTrue(r_sent.get("ok"), r_sent)
                self.assertEqual(r_sent.get("reason"), "resumed")
                fp_hash = r_sent.get("fingerprint_hash")
                self.assertTrue(fp_hash)

                r_dup = rpc({
                    "id": "r_dup",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/sentinel_case",
                    "last_fingerprint_hash": fp_hash,
                })
                self.assertTrue(r_dup.get("ok"), r_dup)
                self.assertEqual(r_dup.get("reason"), "already_resumed")

                r_obs = rpc({
                    "id": "r_obs",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/sentinel_case",
                    "observe_pending": True,
                    "last_fingerprint_hash": fp_hash,
                })
                self.assertFalse(r_obs.get("ok"))
                self.assertEqual(r_obs.get("reason"), "submit_observation_pending")

                # 4b-2. submit_unconfirmed echoes resume_attempt for _safe_resume_ack,
                # and observe_pending dict round-trips into resume_observed + _safe_resume_ack
                r_stuck = rpc({
                    "id": "r_stuck",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/stuck_submit_case",
                    "resume_attempt_id": "a1b2c3d4e3",
                })
                self.assertFalse(r_stuck.get("ok"))
                self.assertEqual(r_stuck.get("reason"), "submit_unconfirmed")
                pending_attempt = r_stuck.get("resume_attempt")
                self.assertIsInstance(pending_attempt, dict)
                self.assertEqual(pending_attempt.get("id"), "a1b2c3d4e3")
                self.assertEqual(pending_attempt.get("kind"), "sentinel")
                self.assertTrue(headless_resume._safe_resume_ack(r_stuck, {}, {"id": "a1b2c3d4e3", "kind": "sentinel"}, False))

                r_obs_ok = rpc({
                    "id": "r_obs_ok",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/observed_case",
                    "observe_pending": pending_attempt,
                    "last_fingerprint_hash": pending_attempt.get("fingerprint_hash"),
                })
                self.assertTrue(r_obs_ok.get("ok"), r_obs_ok)
                self.assertEqual(r_obs_ok.get("reason"), "resume_observed")
                self.assertEqual(r_obs_ok.get("resume_attempt"), pending_attempt)
                self.assertTrue(headless_resume._safe_resume_ack(r_obs_ok, pending_attempt, pending_attempt, False))

                # 4b-3. delete_chat post-delete check ignores decoy link outside sidebar (left >= 360)
                r_del = rpc({
                    "id": "r_del",
                    "cmd": "delete_chat",
                    "account_id": "test-acct",
                    "url": f"http://127.0.0.1:{port}/app/delete_case",
                })
                self.assertTrue(r_del.get("ok"), r_del)
                self.assertTrue(r_del.get("deleted"), r_del)

                # 4c. Batch 2 dispatch fail-closed on missing attachment inside allowed root,
                # while out-of-root missing paths are silently skipped (no existence oracle)
                r_miss = rpc({
                    "id": "r_miss",
                    "cmd": "dispatch",
                    "task_id": "task-miss-1",
                    "account_id": "test-acct",
                    "prompt_text": "missing file check",
                    "attachments": [str(Path(td) / "does_not_exist.txt")],
                    "base_url": f"http://127.0.0.1:{port}/app",
                })
                self.assertFalse(r_miss.get("ok"))
                self.assertEqual(r_miss.get("reason"), "attachment_missing")
                self.assertEqual(r_miss.get("submission_state"), "not_sent")

                r_out_root = rpc({
                    "id": "r_out_root",
                    "cmd": "dispatch",
                    "task_id": "",
                    "account_id": "test-acct",
                    "prompt_text": "out of root check",
                    "attachments": ["/nonexistent_outside_allowed_root_xyz/secret.txt"],
                    "base_url": f"http://127.0.0.1:{port}/app",
                })
                self.assertTrue(r_out_root.get("ok"), r_out_root)
                self.assertEqual(r_out_root.get("attachmentsCount"), 0)

                # 5. Security: disallowed external/file URLs and sensitive/symlink attachments are blocked
                r_ssrf = rpc({
                    "id": "r_ssrf",
                    "cmd": "resume",
                    "account_id": "test-acct",
                    "url": "file:///etc/passwd",
                })
                self.assertFalse(r_ssrf.get("ok"))
                self.assertEqual(r_ssrf.get("reason"), "disallowed_url")

                secret_env = Path(td) / ".env"
                secret_env.write_text("SECRET=123", encoding="utf-8")
                sym_dir = Path(td) / "symdir"
                real_dir = Path(td) / "realdir"
                real_dir.mkdir()
                (real_dir / "ok.txt").write_text("ok", encoding="utf-8")
                sym_dir.symlink_to(real_dir)
                r_sec = rpc({
                    "id": "r_sec",
                    "cmd": "dispatch",
                    "task_id": "",
                    "account_id": "test-acct",
                    "prompt_text": "sec test",
                    "attachments": [str(secret_env), str(sym_dir / "ok.txt")],
                    "base_url": f"http://127.0.0.1:{port}/app",
                })
                self.assertTrue(r_sec.get("ok"), r_sec)
                self.assertEqual(r_sec.get("attachmentsCount"), 0)

                # 6. Clean shutdown
                r6 = rpc({"id": "r6", "cmd": "shutdown"})
                self.assertTrue(r6.get("ok"))
                self.assertEqual(r6.get("engine"), "playwright")
                proc.wait(timeout=10)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        if stream:
                            stream.close()
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
                httpd.shutdown()
                httpd.server_close()

    def test_browser_pool_profile_lock_detection_and_tab_cap(self) -> None:
        if not (REPO_ROOT / "node_modules" / "playwright-core").is_dir():
            self.skipTest("playwright-core not installed")
        pool_uri = (REPO_ROOT / "scripts" / "worker" / "browser-pool.mjs").resolve().as_uri()
        with tempfile.TemporaryDirectory() as td:
            script = f"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {{ checkProfileLockState, MAX_DELEGATE_TABS_PER_ACCOUNT }} from {json.dumps(pool_uri)};

assert.equal(MAX_DELEGATE_TABS_PER_ACCOUNT, 3);

// 1. LOGIN_IN_PROGRESS throws login_in_progress
const d1 = path.join({json.dumps(td)}, 'p1');
fs.mkdirSync(d1, {{ recursive: true }});
fs.writeFileSync(path.join(d1, 'LOGIN_IN_PROGRESS'), '1');
assert.throws(() => checkProfileLockState(d1), (e) => e.code === 'login_in_progress');

// 2. Stale SingletonLock (dead PID) is cleaned automatically
const d2 = path.join({json.dumps(td)}, 'p2');
fs.mkdirSync(d2, {{ recursive: true }});
fs.symlinkSync('host-9999999', path.join(d2, 'SingletonLock'));
checkProfileLockState(d2);
assert.equal(fs.existsSync(path.join(d2, 'SingletonLock')), false);

// 3. Active SingletonLock (current PID) throws profile_locked
const d3 = path.join({json.dumps(td)}, 'p3');
fs.mkdirSync(d3, {{ recursive: true }});
fs.symlinkSync(`host-${{process.pid}}`, path.join(d3, 'SingletonLock'));
assert.throws(() => checkProfileLockState(d3), (e) => e.code === 'profile_locked');

console.log('POOL_LOCKS_OK');
"""
            pool_src = (REPO_ROOT / "scripts" / "worker" / "browser-pool.mjs").read_text(encoding="utf-8")
            self.assertIn(r"(?:/|\\s|$)", pool_src)
            import re
            root_arg_re = re.compile(r"--user-data-dir=" + re.escape("/tmp/mcp-profiles") + r"(?:/|\s|$)")
            self.assertIsNotNone(root_arg_re.search("Chrome --user-data-dir=/tmp/mcp-profiles/acct-1"))
            self.assertIsNotNone(root_arg_re.search("Chrome --user-data-dir=/tmp/mcp-profiles --headless"))
            self.assertIsNone(root_arg_re.search("Chrome --user-data-dir=/tmp/mcp-profiles2/acct-1"))
            res = subprocess.run(
                ["node", "--input-type=module", "-e", script],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("POOL_LOCKS_OK", res.stdout)

    def test_aistudio_pw_auth_redirect_picker_stability_and_invalid_arg(self) -> None:
        if not (REPO_ROOT / "node_modules" / "playwright-core").is_dir():
            self.skipTest("playwright-core not installed")
        aistudio_uri = (REPO_ROOT / "scripts" / "worker" / "aistudio-pw.mjs").resolve().as_uri()
        script = f"""
import assert from 'node:assert/strict';
import {{ AiStudioSessionManager }} from {json.dumps(aistudio_uri)};

const mgr = new AiStudioSessionManager();

// 1. _classifyErrorText classifies 'Request contains an invalid argument.' as generation_failed
const inv = mgr._classifyErrorText('Request contains an invalid argument.', {{ startedAt: Date.now(), turnCount: 1 }});
assert.ok(inv, 'invalid argument should be classified as an error');
assert.equal(inv.ok, false);
assert.equal(inv.reason, 'generation_failed');

// 2. _selectModel returns auth_required when delayed redirect moved page to accounts.google.com
const authPage = {{
  url: () => 'https://accounts.google.com/v3/signin/identifier?continue=https://aistudio.google.com/prompts/new_chat',
}};
const authRes = await mgr._selectModel(authPage, 'Pro', {{ failClosedIfMissing: true }});
assert.equal(authRes.ok, false);
assert.equal(authRes.reason, 'auth_required');

// 3. _waitForTurnReply does NOT truncate on first !stopVisible poll when sawGenerating=true
let poll = 0;
const snaps = [
  {{ count: 1, text: '{{"requests": [' }},
  {{ count: 1, text: '{{"requests": [{{"tool": "read"}}' }},
  {{ count: 1, text: '{{"status": "passed", "summary": "done"}}' }},
  {{ count: 1, text: '{{"status": "passed", "summary": "done"}}' }},
  {{ count: 1, text: '{{"status": "passed", "summary": "done"}}' }},
];
const stopStates = [true, false, false, false, false];
mgr._readLatestModelTurn = async () => snaps[Math.min(poll, snaps.length - 1)];
mgr._isGenerating = async () => {{
  const v = stopStates[Math.min(poll, stopStates.length - 1)];
  poll += 1;
  return v;
}};
const fakePage = {{
  url: () => 'https://aistudio.google.com/prompts/new_chat',
  evaluate: async () => '',
  waitForTimeout: async () => {{}},
}};
const waitRes = await mgr._waitForTurnReply(fakePage, 0, 10000);
assert.equal(waitRes.ok, true);
assert.equal(waitRes.text, '{{"status": "passed", "summary": "done"}}');

// 4. _checkErrorRoute fast-fails AI Studio /520 as generation_service_unavailable and /403 as permission_denied
const err520 = mgr._checkErrorRoute('https://aistudio.google.com/520', 'acct-1');
assert.ok(err520, '/520 should be detected as an error route');
assert.equal(err520.ok, false);
assert.equal(err520.reason, 'generation_service_unavailable');
assert.equal(err520.submission_state, 'not_sent');
assert.equal(err520.failure_stage, 'navigation');
assert.equal(err520.http_status, 520);
assert.equal(err520.account_id, 'acct-1');
const err403 = mgr._checkErrorRoute('https://aistudio.google.com/403', 'acct-1');
assert.equal(err403.reason, 'permission_denied');
assert.equal(err403.failure_stage, 'authentication');
assert.equal(mgr._checkErrorRoute('https://aistudio.google.com/prompts/new_chat', 'acct-1'), null);

// 5. Anchored GEN_FAILED_RE must NOT false-fail a normal reply quoting the error message
assert.equal(mgr._classifyErrorText('That error means the request contains an invalid argument.'), null);

// 6. runWeb catches page.goto network errors as not_sent navigation failure (rotatable)
const fakePool = {{
  openIsolatedPage: async () => ({{
    page: {{
      goto: async () => {{ throw new Error('page.goto: net::ERR_CONNECTION_REFUSED'); }},
      url: () => 'about:blank',
      isClosed: () => false,
      close: async () => {{}},
    }},
    entry: {{}},
  }}),
  releaseWork: () => {{}},
}};
const navFailRes = await mgr.runWeb(fakePool, {{ promptText: 'hi', accountId: 'acct-1' }});
assert.equal(navFailRes.ok, false);
assert.equal(navFailRes.reason, 'navigate_error');
assert.equal(navFailRes.submission_state, 'not_sent');
assert.equal(navFailRes.failure_stage, 'navigation');

// 7. _clickRunButton falls back to native DOM click when a floating banner intercepts pointer events
let domClicked = false;
const interceptedLoc = {{
  first: () => ({{
    isVisible: async () => true,
    isDisabled: async () => false,
    click: async () => {{ throw new Error('locator.click: Timeout 2500ms exceeded. intercepts pointer events'); }},
    evaluate: async (fn) => fn({{ disabled: false, getAttribute: () => 'false', click: () => {{ domClicked = true; }} }}),
  }}),
}};
const clickFallbackOk = await mgr._clickRunButton({{
  locator: () => interceptedLoc,
  getByRole: () => interceptedLoc,
}});
assert.equal(clickFallbackOk, true);
assert.equal(domClicked, true);

// 8. _classifyErrorText catches AI Studio 'Connection interrupted.' as generation_service_unavailable without false-failing normal prose
const connErr = mgr._classifyErrorText('Connection interrupted. Keep this app open while waiting for a response, then try again.');
assert.ok(connErr, 'Connection interrupted should be classified as an error');
assert.equal(connErr.reason, 'generation_service_unavailable');
assert.equal(mgr._classifyErrorText('If your connection interrupted earlier, just retry.'), null);

// 9. _selectModel targets interactive ms-model-carousel-row button.content-button (not bare wrapper) and falls back to DOM click on picker
let pickerDomClicked = false;
let capturedOptSel = '';
const pickerFallbackPage = {{
  url: () => 'https://aistudio.google.com/prompts/new_chat',
  locator: () => ({{
    count: async () => 1,
    nth: () => ({{
      isVisible: async () => true,
      isDisabled: async () => false,
      click: async () => {{ throw new Error('intercepts pointer events'); }},
      evaluate: async (fn) => fn({{ disabled: false, getAttribute: () => 'false', click: () => {{ pickerDomClicked = true; }} }}),
    }}),
  }}),
  evaluate: async (_fn, arg) => {{
    if (arg && typeof arg === 'object' && arg.optSel) {{
      capturedOptSel = arg.optSel;
      return true;
    }}
    return pickerDomClicked ? 'Gemini 2.5 Pro' : 'Gemini 2.5 Flash';
  }},
  waitForTimeout: async () => {{}},
  keyboard: {{ press: async () => {{}} }},
}};
const selRes = await mgr._selectModel(pickerFallbackPage, 'Pro', {{ failClosedIfMissing: true }});
assert.equal(pickerDomClicked, true);
assert.equal(selRes.ok, true);
assert.ok(capturedOptSel.includes('ms-model-carousel-row button.content-button'));
assert.ok(!capturedOptSel.split(',').map((s) => s.trim()).includes('ms-model-carousel-row'));

console.log('AISTUDIO_REGRESSIONS_OK');
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("AISTUDIO_REGRESSIONS_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
