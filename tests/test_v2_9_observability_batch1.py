"""Unit tests for Batch 1 observability foundation: correlation IDs, 0o600 append, monotonic timing, active_waiters."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import activity_monitor
import task_bus


class Batch1ObservabilityFoundationTests(unittest.TestCase):
    def setUp(self) -> None:
        task_bus.clear_all_tasks_for_testing()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.addCleanup(task_bus.clear_all_tasks_for_testing)

    def test_record_activity_correlation_fields_omitted_when_empty_and_file_mode_0600(self) -> None:
        jsonl_path = Path(self.tmpdir.name) / "activity.jsonl"
        log_path = Path(self.tmpdir.name) / "activity.log"
        with (
            mock.patch.object(activity_monitor, "ACTIVITY_JSONL_FILE", jsonl_path),
            mock.patch.object(activity_monitor, "ACTIVITY_LOG_FILE", log_path),
        ):
            ev_plain = activity_monitor.record_activity(
                "read_file",
                "foo.py",
                "plain read",
                print_to_terminal=False,
            )
            self.assertNotIn("task_id", ev_plain)
            self.assertNotIn("run_id", ev_plain)

            ev_corr = activity_monitor.record_activity(
                "delegate_task",
                "dt-12345678",
                "dispatched",
                print_to_terminal=False,
                task_id="dt-12345678",
                run_id="abcdef0123456789abcdef0123456789",
            )
            self.assertEqual(ev_corr["task_id"], "dt-12345678")
            self.assertEqual(ev_corr["run_id"], "abcdef0123456789abcdef0123456789")

            # Invalid chars rejected silently
            ev_bad = activity_monitor.record_activity(
                "delegate_task",
                "dt-bad",
                "bad ids",
                print_to_terminal=False,
                task_id="dt-bad;rm -rf /",
                run_id="bad space",
            )
            self.assertNotIn("task_id", ev_bad)
            self.assertNotIn("run_id", ev_bad)

        mode = stat.S_IMODE(os.stat(jsonl_path).st_mode)
        self.assertEqual(mode, 0o600)
        lines = [json.loads(ln) for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[1]["task_id"], "dt-12345678")
        self.assertEqual(lines[1]["run_id"], "abcdef0123456789abcdef0123456789")

    def test_task_bus_monotonic_timestamps_run_id_and_active_waiters_refcount(self) -> None:
        token = "d" * 32
        created = task_bus.create_task(
            mode="review",
            prompt="check",
            cwd=self.tmpdir.name,
            initial_state="dispatching",
            control_request_token=token,
            run_id="run-abc-123",
        )
        tid = created["task_id"]
        self.assertEqual(created["run_id"], "run-abc-123")

        with task_bus._LOCK:
            rec = task_bus._TASKS[tid]
            self.assertGreater(rec.created_mono, 0.0)
            self.assertEqual(rec.dispatched_mono, 0.0)
            self.assertEqual(rec.claimed_mono, 0.0)
            self.assertEqual(rec.active_waiters, 0)

        task_bus.mark_task_dispatched(tid)
        with task_bus._LOCK:
            self.assertGreater(task_bus._TASKS[tid].dispatched_mono, 0.0)

        # Verify active_waiters increments while blocked and always decrements on wakeup/timeout
        observed_while_waiting: list[int] = []
        done_flag = threading.Event()

        def _waiter() -> None:
            task_bus.get_control_task(tid, timeout=0.5, expected_token=token)
            done_flag.set()

        t = threading.Thread(target=_waiter, daemon=True)
        t.start()
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            with task_bus._LOCK:
                w = task_bus._TASKS[tid].active_waiters
            if w > 0:
                observed_while_waiting.append(w)
                break
            time.sleep(0.01)

        task_bus.claim_pending_task(tid)
        with task_bus._LOCK:
            self.assertGreater(task_bus._TASKS[tid].claimed_mono, 0.0)

        task_bus.report_task_done(task_id=tid, status="passed", summary="all good")
        self.assertTrue(done_flag.wait(timeout=1.0))
        t.join(timeout=1.0)

        self.assertEqual(observed_while_waiting, [1])
        with task_bus._LOCK:
            self.assertEqual(task_bus._TASKS[tid].active_waiters, 0)
            self.assertGreater(task_bus._TASKS[tid].last_poll_mono, 0.0)


if __name__ == "__main__":
    unittest.main()
