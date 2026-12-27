"""Regression tests for Gemini chat headless handoff when Chrome is hidden/occluded/unfocused."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import headless_resume

USERSCRIPT_PATH = REPO_ROOT / "scripts" / "gemini-mcp-auto-resume.user.js"


class TestDaemonHiddenHandoff(unittest.TestCase):
    def setUp(self) -> None:
        with headless_resume._LOCK:
            self._orig_enabled = headless_resume._ENABLED
            self._orig_sessions = dict(headless_resume._WATCHED_SESSIONS)
            self._orig_retired = dict(headless_resume._RETIRED_DELEGATE_DIGESTS)
            headless_resume._ENABLED = True
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._RETIRED_DELEGATE_DIGESTS.clear()

    def tearDown(self) -> None:
        with headless_resume._LOCK:
            headless_resume._ENABLED = self._orig_enabled
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._WATCHED_SESSIONS.update(self._orig_sessions)
            headless_resume._RETIRED_DELEGATE_DIGESTS.clear()
            headless_resume._RETIRED_DELEGATE_DIGESTS.update(self._orig_retired)

    def test_foreground_to_background_resets_idle_streak_and_next_poll_at(self) -> None:
        """Transitioning from active foreground to background must reset idle_streak so warm polling applies."""
        url = "https://gemini.google.com/app/hidden_handoff_01"
        with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
            headless_resume.register_watched_session(url, title="Hidden Chat", foreground_visible=True)
            with headless_resume._LOCK:
                sess = headless_resume._WATCHED_SESSIONS[url]
                sess["idle_streak"] = headless_resume._POLL_IDLE_MEDIUM_TICKS + 3
                sess["next_poll_at"] = time.time() + 240.0
                sess["last_status"] = "watching"
            headless_resume.register_watched_session(url, foreground_visible=False)

        with headless_resume._LOCK:
            sess = headless_resume._WATCHED_SESSIONS[url]
            self.assertEqual(sess["foreground_visible_until"], 0.0)
            self.assertEqual(sess["next_poll_at"], 0.0)
            self.assertEqual(sess["idle_streak"], 0)
            cand = headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False)
        self.assertIsNotNone(cand)
        self.assertEqual(cand[0], url)

    def test_already_background_or_error_preserves_idle_streak_and_backoff(self) -> None:
        """Repeated background heartbeats or error/draft states must NOT reset idle_streak or next_poll_at."""
        url = "https://gemini.google.com/app/hidden_handoff_02"
        with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
            headless_resume.register_watched_session(url, title="Backoff Chat", foreground_visible=False)
            backoff_ts = time.time() + 180.0
            with headless_resume._LOCK:
                sess = headless_resume._WATCHED_SESSIONS[url]
                sess["idle_streak"] = 10
                sess["next_poll_at"] = backoff_ts
                sess["last_status"] = "watching"
            headless_resume.register_watched_session(url, foreground_visible=False)
            with headless_resume._LOCK:
                self.assertEqual(sess["idle_streak"], 10)
                self.assertGreaterEqual(sess["next_poll_at"], backoff_ts)

            # Active foreground -> background during draft_present must keep backoff & idle_streak
            with headless_resume._LOCK:
                sess["foreground_visible_until"] = time.time() + 75.0
                sess["last_status"] = "draft_present"
                sess["next_poll_at"] = backoff_ts
                sess["idle_streak"] = 5
            headless_resume.register_watched_session(url, foreground_visible=False)
            with headless_resume._LOCK:
                self.assertEqual(sess["idle_streak"], 5)
                self.assertGreaterEqual(sess["next_poll_at"], backoff_ts)


class TestUserscriptHiddenAndBlurHandoff(unittest.TestCase):
    def test_userscript_syntax_valid(self) -> None:
        res = subprocess.run(
            ["node", "--check", str(USERSCRIPT_PATH)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_is_page_foreground_active_and_draft_hold_behavior(self) -> None:
        src = USERSCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn("function isPageForegroundActive()", src)
        self.assertIn("function hasOrdinaryComposerDraft(", src)
        self.assertIn("document.hasFocus()", src)
        self.assertIn("const hasDraftHold = !(opts && opts.forceRelease) && hasOrdinaryComposerDraft(route);", src)
        self.assertIn("let useHeadless = ownership === 'managed' && (bridgeOwnership.delegateKnown || bgNow);", src)
        self.assertIn("}, 2500);", src)
        self.assertIn("reportCurrentSession({ foregroundVisible: false, forceRelease: true });", src)

        # Execute isPageForegroundActive() & hasOrdinaryComposerDraft() directly in Node
        start = src.index("function isPageForegroundActive()")
        end = src.index("async function reportCurrentSession", start)
        fn_src = src[start:end]
        probe = f"""
let mockRoute = 'https://gemini.google.com/app/test123';
let mockDelegate = false;
let mockDraft = '';
function currentResumeRoute() {{ return mockRoute; }}
function isDelegateOwnedRoute() {{ return mockDelegate; }}
function findComposer() {{ return mockDraft !== null ? {{ text: mockDraft }} : null; }}
function getComposerText(el) {{ return el.text; }}
{fn_src}
const visCases = [
  {{ name: 'visible_focused', hidden: false, hasFocus: () => true, expected: true }},
  {{ name: 'visible_blurred_occluded', hidden: false, hasFocus: () => false, expected: false }},
  {{ name: 'hidden_focused', hidden: true, hasFocus: () => true, expected: false }},
  {{ name: 'hidden_blurred', hidden: true, hasFocus: () => false, expected: false }},
  {{ name: 'visible_no_hasFocus_fn', hidden: false, hasFocus: undefined, expected: true }},
];
const out = [];
for (const c of visCases) {{
  globalThis.document = {{ hidden: c.hidden, hasFocus: c.hasFocus }};
  out.push({{ name: c.name, got: isPageForegroundActive(), expected: c.expected }});
}}
mockDelegate = false; mockDraft = 'unsent draft';
out.push({{ name: 'ordinary_draft_blocks_handoff', got: hasOrdinaryComposerDraft(), expected: true }});
mockDraft = '';
out.push({{ name: 'ordinary_empty_allows_handoff', got: hasOrdinaryComposerDraft(), expected: false }});
mockDelegate = true; mockDraft = 'unsent draft';
out.push({{ name: 'delegate_ignores_draft', got: hasOrdinaryComposerDraft(), expected: false }});
console.log(JSON.stringify(out));
"""
        res = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = json.loads(res.stdout)
        for row in rows:
            self.assertEqual(row["got"], row["expected"], f"Case {row['name']} failed")


if __name__ == "__main__":
    unittest.main()
