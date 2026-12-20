"""Offline regression probes for AI Studio Web evidence delivery and transport deadlines."""

import argparse
import importlib.util
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent


def _load_cli():
    spec = importlib.util.spec_from_file_location("delegate_progress_delivery", ROOT / "scripts" / "delegate-to-gemini.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module._read_manual_round_limit = lambda: None
    module._append_round_audit = lambda *a, **k: None
    return module


class TestDelegateProgressDelivery(unittest.TestCase):
    def setUp(self):
        self.cli = _load_cli()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.args = argparse.Namespace(host="127.0.0.1", port=8765, test_cmd="", auto_context=False, max_auto_context=0,
                                       mode="review", no_rules=True, account="", thinking="high", timeout=600.0,
                                       base="", path=[], explore_rounds=None)
        (self.root / "source.py").write_text("evidence = 1\n", encoding="utf-8")

    @staticmethod
    def _ask(tool, name, why="Verify offline data"):
        return json.dumps({"requests":[{"tool": tool, "path": name}], "why": why})

    def _run(self, fake):
        with patch.object(self.cli, "_http_json", side_effect=fake):
            return self.cli._run_aistudio_web(
                args=self.args, prompt_text="Offline fixture only", cwd=self.root, validated_attachments=[],
                context_files=[], model="fake", http_opener=None, secret="", extra_secrets=[],
            )

    def test_rejected_new_pictures_are_not_progress(self):
        for i in range(1, 4):
            (self.root / f"{i}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([i]))
        uploaded = []
        retained = []

        def fake(opener, method, url, origin, payload, timeout, secret):
            if url.endswith("/aistudio-web"):
                return 200, {"ok":True, "session_id":"fake", "text":self._ask("view", "1.png")}
            if url.endswith("/close"):
                return 200, {"ok":True}
            if payload["attachments"]:
                uploaded.extend(payload["attachments"])
                return 502, {"ok":False,"reason":"media_terms_required","keep_session":True,"submission_state":"not_sent"}
            retained.append(payload["prompt"])
            if len(retained)==1:
                return 200, {"ok":True,"text":self._ask("view", "2.png")}
            if len(retained)==2:
                return 200, {"ok":True,"text":self._ask("view", "3.png")}
            return 200, {"ok":True,"text":json.dumps({"status":"passed","summary":"not visual proof"})}

        code, report = self._run(fake)
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertEqual(report["explore_limit_hit"], "no_progress")
        self.assertFalse(report["review_complete"])
        self.assertEqual([Path(p).name for p in uploaded], ["1.png", "2.png"])
        self.assertTrue(any("2.png" in s and "not delivered" in s for s in report["unchecked"]))
        self.assertIn("no new evidence", retained[-1].lower())

    def test_timed_out_followup_returns_unchecked_with_no_replay(self):
        sent = []
        def fake(opener, method, url, origin, payload, timeout, secret):
            sent.append(url.rsplit("/",1)[-1])
            if sent[-1] == "aistudio-web":
                return 200, {"ok":True,"session_id":"fake","text":self._ask("read","source.py")}
            if sent[-1] == "followup":
                raise urllib.error.URLError(TimeoutError("local request reached its timeout"))
            return 200, {"ok":True}

        code, report = self._run(fake)
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertEqual(report["explore_limit_hit"], "time")
        self.assertFalse(report["review_complete"])
        self.assertTrue(any("source.py" in item for item in report["unchecked"]))
        self.assertEqual(sent, ["aistudio-web", "followup", "close"])

    def test_transport_and_next_lookup_stop_at_original_deadline(self):
        calls = []
        now = [100.0]
        self.args.timeout = 60.0
        (self.root / "extra.py").write_text("next = 2\n", encoding="utf-8")
        def fake(opener, method, url, origin, payload, timeout, secret):
            route = url.rsplit("/",1)[-1]
            calls.append((route,now[0]+timeout,payload))
            if route == "aistudio-web":
                now[0] = 125.0
                return 200, {"ok":True,"session_id":"fake", "text":json.dumps({
                    "requests":[{"tool":"read","path":"source.py"}, {"tool":"read","path":"extra.py"}]})}
            if route == "followup":
                return 200, {"ok":True, "text":json.dumps({"status":"passed"})}
            return 200, {"ok":True}

        original_read = self.cli.delegate_explore.RepoTools.read
        def read_slow(repo, req):
            now[0] += 10.0
            return original_read(repo, req)
        with patch.object(self.cli.time, "monotonic", side_effect=lambda: now[0]), \
             patch.object(self.cli.delegate_explore.RepoTools, "read", read_slow):
            code, report = self._run(fake)
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertTrue(all(end <= 160.0 for route, end, _ in calls if route != "close"))
        self.assertEqual(report["explore_limit_hit"], "time")
        self.assertTrue(any("extra.py" in item and "time" in item for item in report["unchecked"]))
        closing = next(p for route, _, p in calls if route == "followup")
        self.assertIn("evidence = 1", closing["prompt"])
        self.assertNotIn("next = 2", closing["prompt"])


    def _simulate_long_replay(self, rounds):
        for n in range(rounds):
            sample = f"第{n}轮证据开头\n" + ("A" * 50 + "啦\n") * 370 + f"第{n}轮证据结尾\n"
            (self.root / f"proof-{n}.py").write_text(sample, encoding="utf-8")
        routes, replay = [], []
        followups = 0

        def fake(opener, method, url, origin, payload, timeout, secret):
            nonlocal followups
            route = url.rsplit("/", 1)[-1]
            routes.append(route)
            if len(routes) == 1:
                return 200, {"ok": True, "session_id": "fake", "text": self._ask("read", "proof-0.py")}
            if route == "aistudio-web":
                replay.append(payload["prompt"])
                return 200, {"ok": True, "text": json.dumps({"status": "passed", "summary": "controlled replay"})}
            self.assertEqual(route, "followup")
            followups += 1
            if followups == rounds:
                return 502, {"ok": False, "reason": "session_gone"}
            return 200, {"ok": True, "text": self._ask("read", f"proof-{followups}.py")}

        code, report = self._run(fake)
        return code, report, replay, routes

    def test_lost_session_replays_full_long_utf8_evidence_including_first_result(self):
        code, report, replay, routes = self._simulate_long_replay(12)
        self.assertEqual(code, self.cli.EXIT_PASSED)
        self.assertEqual(report["explore_rounds"]["used"], 12)
        self.assertEqual(routes.count("aistudio-web"), 2)
        self.assertEqual(len(replay), 1)
        self.assertGreater(len(replay[0].encode("utf-8")), 200 * 1024)
        offsets = [replay[0].index(f"第{n}轮证据开头") for n in range(12)]
        self.assertEqual(offsets, sorted(offsets))
        self.assertIn("第0轮证据结尾", replay[0])
        self.assertIn("第11轮证据结尾", replay[0])
        self.assertNotIn("earlier tool results truncated", replay[0])

    def test_above_existing_request_size_reports_incomplete_instead_of_clipping_or_sending(self):
        code, report, replay, routes = self._simulate_long_replay(28)
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertEqual(report["explore_limit_hit"], "replay_too_large")
        self.assertFalse(report["review_complete"])
        self.assertTrue(any("512 KiB" in item for item in report["unchecked"]))
        self.assertEqual(routes.count("aistudio-web"), 1)
        self.assertEqual(replay, [])

    def test_timeout_of_replacement_session_keeps_partial_result(self):
        sent = []
        def fake(opener, method, url, origin, payload, timeout, secret):
            sent.append(url.rsplit("/",1)[-1])
            if len(sent) == 1:
                return 200, {"ok":True,"session_id":"fake","text":self._ask("read","source.py")}
            if len(sent) == 2:
                return 502, {"ok":False,"reason":"session_gone"}
            return 502, {"ok":False,"reason":"timeout"}

        code, report = self._run(fake)
        self.assertEqual(code, self.cli.EXIT_FAILED)
        self.assertEqual(report["explore_limit_hit"], "time")
        self.assertFalse(report["review_complete"])
        self.assertIn("The replacement session timed out before a final verdict.", report["unchecked"])
        self.assertEqual(sent, ["aistudio-web", "followup", "aistudio-web"])
