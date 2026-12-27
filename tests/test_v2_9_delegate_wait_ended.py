"""Unit tests for token-bound delegate wait-ended terminal logging and zero-PII /health summary."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server
import task_bus


class _FakeRequest:
    def __init__(
        self,
        *,
        path_params: dict | None = None,
        headers: dict | None = None,
        body: dict | None = None,
    ) -> None:
        self.path_params = path_params or {}
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = body if body is not None else {}

    async def json(self):
        return self._body


class DelegateWaitEndedTests(unittest.TestCase):
    def setUp(self) -> None:
        task_bus.clear_all_tasks_for_testing()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.addCleanup(task_bus.clear_all_tasks_for_testing)

    def test_record_wait_ended_token_guard_idempotent_and_non_destructive(self) -> None:
        token = "a" * 32
        other_token = "b" * 32
        task = task_bus.create_task(
            mode="review",
            prompt="check diff",
            cwd=self.tmpdir.name,
            control_request_token=token,
        )
        tid = task["task_id"]

        # Wrong or malformed token rejected
        res, newly = task_bus.record_wait_ended(tid, expected_token=other_token, reason="timeout")
        self.assertIsNone(res)
        self.assertFalse(newly)

        res, newly = task_bus.record_wait_ended(tid, expected_token="not-hex", reason="timeout")
        self.assertIsNone(res)
        self.assertFalse(newly)

        # Valid token records wait_ended while keeping state non-terminal
        res, newly = task_bus.record_wait_ended(tid, expected_token=token, reason="timeout")
        self.assertTrue(newly)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["state"], "pending")
        self.assertTrue(res["wait_ended_at"])
        self.assertEqual(res["wait_ended_reason"], "timeout")

        # Repeated call is idempotent
        res2, newly2 = task_bus.record_wait_ended(tid, expected_token=token, reason="interrupted")
        self.assertFalse(newly2)
        assert res2 is not None
        self.assertEqual(res2["wait_ended_reason"], "timeout")

        # Late report_task_done still succeeds cleanly
        done = task_bus.report_task_done(
            task_id=tid,
            status="passed",
            summary="Late report still accepted.",
        )
        self.assertEqual(done["state"], "passed")
        self.assertTrue(done["is_terminal"])

    def test_summarize_tasks_separates_active_stale_wait_ended_and_terminal(self) -> None:
        t_unclaimed = task_bus.create_task(mode="review", prompt="p1", cwd=self.tmpdir.name, control_request_token="1" * 32)
        t_running = task_bus.create_task(mode="review", prompt="p2", cwd=self.tmpdir.name, control_request_token="2" * 32)
        task_bus.claim_pending_task(t_running["task_id"])

        t_wait_ended = task_bus.create_task(mode="review", prompt="p3", cwd=self.tmpdir.name, control_request_token="3" * 32)
        task_bus.record_wait_ended(t_wait_ended["task_id"], expected_token="3" * 32, reason="timeout")

        t_done = task_bus.create_task(mode="review", prompt="p4", cwd=self.tmpdir.name, control_request_token="4" * 32)
        task_bus.report_task_done(task_id=t_done["task_id"], status="passed", summary="ok")

        # Backdate t_unclaimed to simulate a genuinely stale active task
        with task_bus._LOCK:
            task_bus._TASKS[t_unclaimed["task_id"]].created_ts = time.time() - 3600.0

        summary = task_bus.summarize_tasks(stale_after_sec=1800.0)
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["active"], 2)
        self.assertEqual(summary["unclaimed_active"], 1)
        self.assertEqual(summary["running_active"], 1)
        self.assertEqual(summary["wait_ended"], 1)
        self.assertEqual(summary["stale_active"], 1)
        self.assertEqual(summary["terminal"], 1)

    def test_wait_ended_route_records_activity_once_and_health_is_zero_pii(self) -> None:
        token = "c" * 32
        task = task_bus.create_task(
            mode="review",
            prompt="secret prompt text",
            cwd=self.tmpdir.name,
            control_request_token=token,
        )
        tid = task["task_id"]

        req = _FakeRequest(
            path_params={"task_id": tid},
            headers={
                "content-type": "application/json",
                "x-delegate-control-request": token,
            },
            body={"reason": "timeout", "elapsed_sec": 1560.4, "delegate_followups": 2, "run_id": "run-123"},
        )

        with (
            mock.patch.object(server, "ENABLE_DELEGATE", True),
            mock.patch.object(server, "_is_delegate_authorized", return_value=True),
            mock.patch.object(server, "record_activity") as mock_record,
        ):
            resp1 = asyncio.run(server.activity_delegate_wait_ended(req))
            self.assertEqual(resp1.status_code, 200)
            body1 = json.loads(resp1.body.decode("utf-8"))
            self.assertTrue(body1["ok"])
            self.assertTrue(body1["recorded"])
            self.assertEqual(mock_record.call_count, 1)
            _, kwargs = mock_record.call_args
            self.assertEqual(kwargs["status"], "error")
            self.assertEqual(kwargs["activity_phase"], "failed")
            self.assertEqual(kwargs["task_id"], tid)
            self.assertEqual(kwargs["run_id"], "run-123")
            self.assertIn("reason=timeout", kwargs["detail"])
            self.assertIn("elapsed_sec=1560.4", kwargs["detail"])
            self.assertIn("followups=2", kwargs["detail"])

            # Second call is idempotent and does not duplicate activity.jsonl entry
            resp2 = asyncio.run(server.activity_delegate_wait_ended(req))
            self.assertEqual(resp2.status_code, 200)
            body2 = json.loads(resp2.body.decode("utf-8"))
            self.assertFalse(body2["recorded"])
            self.assertEqual(mock_record.call_count, 1)

            # Health endpoint includes zero-PII delegate counts only
            health_resp = asyncio.run(server.health_check(_FakeRequest()))
            self.assertEqual(health_resp.status_code, 200)
            health_body = json.loads(health_resp.body.decode("utf-8"))
            self.assertIn("delegate", health_body)
            self.assertEqual(health_body["delegate"]["wait_ended"], 1)
            self.assertEqual(health_body["delegate"]["active"], 0)
            self.assertNotIn("secret prompt text", health_resp.body.decode("utf-8"))
            self.assertNotIn(tid, health_resp.body.decode("utf-8"))

    def test_wait_ended_sanitizes_newlines_and_preserves_canonical_run_id(self) -> None:
        token = "b" * 32
        task = task_bus.create_task(
            mode="review",
            prompt="audit test",
            cwd=self.tmpdir.name,
            control_request_token=token,
            run_id="canon-99",
        )
        tid = task["task_id"]
        req = _FakeRequest(
            path_params={"task_id": tid},
            headers={
                "content-type": "application/json",
                "x-delegate-control-request": token,
            },
            body={"reason": "timeout\r\nFAKE_LOG_LINE=injected", "run_id": "spoofed-1"},
        )
        with (
            mock.patch.object(server, "ENABLE_DELEGATE", True),
            mock.patch.object(server, "_is_delegate_authorized", return_value=True),
            mock.patch.object(server, "record_activity") as mock_record,
        ):
            resp = asyncio.run(server.activity_delegate_wait_ended(req))
            self.assertEqual(resp.status_code, 200)
            _, kwargs = mock_record.call_args
            self.assertEqual(kwargs["run_id"], "canon-99")
            self.assertNotIn("\n", kwargs["detail"])
            self.assertNotIn("\r", kwargs["detail"])
            self.assertIn("reason=timeout FAKE_LOG_LINE=injected", kwargs["detail"])


if __name__ == "__main__":
    unittest.main()
