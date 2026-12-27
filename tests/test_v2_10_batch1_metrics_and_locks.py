"""Batch 1 tests: auth_utils, lock-free persist_report in task_bus, and zero-PII tool_metrics."""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from unittest import mock

import server
import task_bus
from mcp_server import auth_utils, tool_metrics


class _FakeRequest:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.query_params: dict[str, str] = {}


class AuthUtilsTests(unittest.TestCase):
    def test_constant_time_equal_handles_non_str_and_empty(self) -> None:
        self.assertTrue(auth_utils.constant_time_equal("abc123", "abc123"))
        self.assertFalse(auth_utils.constant_time_equal("abc123", "abc124"))
        self.assertFalse(auth_utils.constant_time_equal("", ""))
        self.assertFalse(auth_utils.constant_time_equal(None, "abc"))
        self.assertFalse(auth_utils.constant_time_equal("abc", 123))
        self.assertTrue(auth_utils.constant_time_equal("令牌-αβ", "令牌-αβ"))
        self.assertFalse(auth_utils.constant_time_equal("abc", "令牌-αβ"))

    def test_sanitize_log_line_strips_ansi_newlines_and_bounds_length(self) -> None:
        raw = "\x1b[31merror\x1b[0m\r\nFAKE=1\u2028\u2029\t\x00tail"
        cleaned = auth_utils.sanitize_log_line(raw, max_len=32, default="fallback")
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertNotIn("\r", cleaned)
        self.assertNotIn("\u2028", cleaned)
        self.assertNotIn("\u2029", cleaned)
        self.assertNotIn("\x00", cleaned)
        self.assertEqual(cleaned, "error FAKE=1 tail")
        self.assertEqual(auth_utils.sanitize_log_line("", default="timeout"), "timeout")


class LockFreePersistReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        with task_bus._LOCK:
            task_bus._TASKS.clear()
            task_bus._TASK_ORDER.clear()

    def tearDown(self) -> None:
        with task_bus._LOCK:
            task_bus._TASKS.clear()
            task_bus._TASK_ORDER.clear()
        self.tmpdir.cleanup()

    def test_persist_report_runs_outside_global_lock(self) -> None:
        task = task_bus.create_task(mode="review", prompt="lock test", cwd=self.tmpdir.name)
        tid = task["task_id"]
        task_bus.mark_task_dispatched(tid)

        lock_acquired_in_callback = {"ok": False}

        def _fake_persist(report_obj: dict) -> dict:
            # If task_bus._LOCK were held, non-blocking acquire would return False!
            acquired = task_bus._LOCK.acquire(blocking=False)
            if acquired:
                lock_acquired_in_callback["ok"] = True
                task_bus._LOCK.release()
            return report_obj

        with mock.patch.object(task_bus, "persist_report", side_effect=_fake_persist):
            res = task_bus.report_task_done(task_id=tid, status="passed", summary="all good")

        self.assertTrue(lock_acquired_in_callback["ok"])
        self.assertEqual(res["state"], "passed")

    def test_concurrent_cancel_during_persist_report_is_preserved(self) -> None:
        task = task_bus.create_task(mode="review", prompt="cancel race", cwd=self.tmpdir.name)
        tid = task["task_id"]
        task_bus.mark_task_dispatched(tid)

        entered = threading.Event()
        proceed = threading.Event()

        def _slow_persist(report_obj: dict) -> dict:
            entered.set()
            proceed.wait(timeout=2.0)
            return report_obj

        out: dict = {}

        def _reporter() -> None:
            with mock.patch.object(task_bus, "persist_report", side_effect=_slow_persist):
                out["res"] = task_bus.report_task_done(task_id=tid, status="passed", summary="late report")

        th = threading.Thread(target=_reporter)
        th.start()
        self.assertTrue(entered.wait(timeout=2.0))

        # Second concurrent report_task_done while finalizing must fail cleanly
        with self.assertRaises(ValueError):
            task_bus.report_task_done(task_id=tid, status="passed", summary="duplicate")

        # Cancel while persist_report is in flight
        task_bus.cancel_task(tid, reason="caller cancelled")
        proceed.set()
        th.join(timeout=2.0)

        self.assertEqual(out["res"]["state"], "cancelled")
        self.assertEqual(task_bus.get_task(tid)["state"], "cancelled")

    def test_persist_report_exception_clears_finalizing_and_sweeps_skip_finalizing(self) -> None:
        task = task_bus.create_task(
            mode="review",
            prompt="io fail",
            cwd=self.tmpdir.name,
            control_request_token="a" * 32,
        )
        tid = task["task_id"]
        task_bus.mark_task_dispatched(tid)

        # Sweeps and pruning must skip tasks that are actively finalizing
        with task_bus._LOCK:
            rec = task_bus._TASKS[tid]
            rec.finalizing = True
            rec.created_mono = 0.0
            rec.dispatched_mono = 0.0
            rec.last_poll_mono = 0.0
        self.assertEqual(task_bus.sweep_timed_out_tasks(schedule_to_start_s=10.0, start_to_close_s=60.0), [])
        self.assertEqual(task_bus.reconcile_orphaned_tasks(lease_grace_s=30.0), [])
        with task_bus._LOCK:
            orig_state = task_bus._TASKS[tid].state
            task_bus._TASKS[tid].state = "cancelled"
            # Even if terminal, finalizing=True must block eviction in _prune_terminal_locked
            for i in range(task_bus.MAX_TASKS - 1):
                fake_id = f"dt-pad{i:04d}"
                task_bus._TASKS[fake_id] = task_bus._TaskRecord(
                    task_id=fake_id, mode="review", cwd=self.tmpdir.name, prompt="p",
                    test_cmd="", attachments=[], account_id="", mention="", state="running",
                )
                task_bus._TASK_ORDER.append(fake_id)
            self.assertFalse(task_bus._prune_terminal_locked())
            self.assertIn(tid, task_bus._TASKS)
            for i in range(task_bus.MAX_TASKS - 1):
                fake_id = f"dt-pad{i:04d}"
                task_bus._TASKS.pop(fake_id, None)
                task_bus._TASK_ORDER.remove(fake_id)
            task_bus._TASKS[tid].state = orig_state
            task_bus._TASKS[tid].finalizing = False

        # Exception during persist_report must clear finalizing so retry works
        with mock.patch.object(task_bus, "persist_report", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                task_bus.report_task_done(task_id=tid, status="passed", summary="attempt 1")
        with task_bus._LOCK:
            self.assertFalse(task_bus._TASKS[tid].finalizing)
        with mock.patch.object(task_bus, "persist_report", side_effect=lambda obj: obj):
            res = task_bus.report_task_done(task_id=tid, status="passed", summary="attempt 2")
        self.assertEqual(res["state"], "passed")


class ToolMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        tool_metrics.reset_metrics()

    def tearDown(self) -> None:
        tool_metrics.reset_metrics()

    def test_percentiles_error_rate_and_endpoints(self) -> None:
        for ms in (10.0, 20.0, 30.0, 40.0, 100.0):
            tool_metrics.record_tool_call("read_file", duration_ms=ms, is_error=False)
        tool_metrics.record_tool_call("run_command", duration_ms=250.0, is_error=True)

        summary = tool_metrics.get_health_summary()
        self.assertEqual(summary["total_calls"], 6)
        self.assertEqual(summary["error_count"], 1)
        self.assertAlmostEqual(summary["error_rate"], round(1 / 6, 4))
        self.assertEqual(summary["p95_ms"], 250.0)
        # Zero-PII: no tool names in health summary
        self.assertNotIn("read_file", json.dumps(summary))

        # /health includes coarse tools summary only
        health_resp = asyncio.run(server.health_check(_FakeRequest()))
        self.assertEqual(health_resp.status_code, 200)
        health_body = json.loads(health_resp.body.decode("utf-8"))
        self.assertIn("tools", health_body)
        self.assertEqual(health_body["tools"]["total_calls"], 6)
        self.assertNotIn("read_file", health_resp.body.decode("utf-8"))

        # /activity/metrics rejects unauthorized callers (403)
        with mock.patch.object(server, "_is_activity_admin_request", return_value=False):
            denied = asyncio.run(server.activity_metrics(_FakeRequest()))
            self.assertEqual(denied.status_code, 403)

        # /activity/metrics returns per-tool breakdown for loopback admin
        with mock.patch.object(server, "_is_activity_admin_request", return_value=True):
            allowed = asyncio.run(server.activity_metrics(_FakeRequest()))
            self.assertEqual(allowed.status_code, 200)
            body = json.loads(allowed.body.decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertIn("read_file", body["tools"]["by_tool"])
            self.assertEqual(body["tools"]["by_tool"]["read_file"]["p50_ms"], 30.0)
            self.assertEqual(body["tools"]["by_tool"]["run_command"]["errors"], 1)

    def test_tool_metrics_ignores_non_finite_durations_and_caps_distinct_tools(self) -> None:
        tool_metrics.record_tool_call("read_file", duration_ms=float("nan"), is_error=False)
        tool_metrics.record_tool_call("read_file", duration_ms=float("inf"), is_error=False)
        tool_metrics.record_tool_call("read_file", duration_ms=-5.0, is_error=False)
        for i in range(tool_metrics._MAX_DISTINCT_TOOLS + 25):
            tool_metrics.record_tool_call(f"tool_{i}", duration_ms=10.0, is_error=False)

        detailed = tool_metrics.get_detailed_metrics()
        self.assertLessEqual(len(detailed["by_tool"]), tool_metrics._MAX_DISTINCT_TOOLS + 1)
        self.assertEqual(detailed["by_tool"]["read_file"]["timed_count"], 0)
        self.assertIsNone(detailed["by_tool"]["read_file"]["p95_ms"])


if __name__ == "__main__":
    unittest.main()
