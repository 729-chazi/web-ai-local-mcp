"""Unit tests for Batch 3 Kubernetes-style lease & orphan task reconciliation."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import headless_resume
import task_bus


class Batch3LeaseReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        task_bus.clear_all_tasks_for_testing()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.addCleanup(task_bus.clear_all_tasks_for_testing)

    def test_active_waiters_veto_legacy_exempt_and_orphan_reconciled_without_duplicate_wait_ended(self) -> None:
        now_m = 10_000.0
        with mock.patch.object(task_bus.time, "monotonic", return_value=now_m):
            tok_live = "1" * 32
            tok_orphan = "2" * 32
            tok_we = "3" * 32

            t_live = task_bus.create_task(mode="review", prompt="live", cwd=self.tmpdir.name, control_request_token=tok_live, run_id="r-live")
            t_legacy = task_bus.create_task(mode="review", prompt="legacy", cwd=self.tmpdir.name)
            t_orphan = task_bus.create_task(mode="review", prompt="orphan", cwd=self.tmpdir.name, control_request_token=tok_orphan, run_id="r-orphan")
            t_we = task_bus.create_task(mode="review", prompt="we", cwd=self.tmpdir.name, control_request_token=tok_we, run_id="r-we")

            task_bus.claim_pending_task(t_live["task_id"])
            task_bus.claim_pending_task(t_orphan["task_id"])
            task_bus.claim_pending_task(t_we["task_id"])
            task_bus.record_wait_ended(t_we["task_id"], expected_token=tok_we, reason="timeout")

            old_m = now_m - 400.0
            with task_bus._LOCK:
                task_bus._TASKS[t_live["task_id"]].last_poll_mono = old_m
                task_bus._TASKS[t_live["task_id"]].active_waiters = 1  # absolute veto
                task_bus._TASKS[t_legacy["task_id"]].last_poll_mono = old_m
                task_bus._TASKS[t_orphan["task_id"]].last_poll_mono = old_m
                task_bus._TASKS[t_we["task_id"]].last_poll_mono = old_m

            emitted: list[tuple] = []
            retired: list[str] = []
            with (
                mock.patch.object(headless_resume, "_emit_activity", side_effect=lambda *a, **kw: emitted.append((a, kw))),
                mock.patch.object(headless_resume, "retire_delegate_task", side_effect=lambda tid: retired.append(tid)),
                mock.patch.object(headless_resume, "_DELEGATE_LEASE_GRACE_SECONDS", 240.0),
            ):
                headless_resume._sweep_delegate_bus_timeouts()

            # Live waiter and legacy task untouched
            self.assertEqual(task_bus.get_task(t_live["task_id"])["state"], "running")
            self.assertEqual(task_bus.get_task(t_legacy["task_id"])["state"], "pending")

            # Orphan and wait-ended tasks both cancelled and retired
            self.assertEqual(task_bus.get_task(t_orphan["task_id"])["state"], "cancelled")
            self.assertEqual(task_bus.get_task(t_orphan["task_id"])["cancel_reason"], "caller_lease_expired")
            self.assertEqual(task_bus.get_task(t_we["task_id"])["state"], "cancelled")
            self.assertEqual(task_bus.get_task(t_we["task_id"])["cancel_reason"], "wait_ended_reconciled")
            self.assertIn(t_orphan["task_id"], retired)
            self.assertIn(t_we["task_id"], retired)

            # Only t_orphan emitted a lease-expired activity event; t_we was NOT duplicated
            lease_emits = [kw for _, kw in emitted if kw.get("activity_phase") == "failed"]
            self.assertEqual(len(lease_emits), 1)
            self.assertEqual(lease_emits[0]["task_id"], t_orphan["task_id"])
            self.assertEqual(lease_emits[0]["run_id"], "r-orphan")

    def test_reconcile_unblocks_full_max_tasks_queue(self) -> None:
        now_m = 10_000.0
        with mock.patch.object(task_bus.time, "monotonic", return_value=now_m):
            old_m = now_m - 500.0
            for i in range(task_bus.MAX_TASKS):
                tok = f"{i:032x}"
                t = task_bus.create_task(mode="review", prompt=f"p{i}", cwd=self.tmpdir.name, control_request_token=tok)
                with task_bus._LOCK:
                    task_bus._TASKS[t["task_id"]].last_poll_mono = old_m

            with self.assertRaises(ValueError):
                task_bus.create_task(mode="review", prompt="overflow", cwd=self.tmpdir.name)

            reconciled = task_bus.reconcile_orphaned_tasks(lease_grace_s=240.0)
            self.assertEqual(len(reconciled), task_bus.MAX_TASKS)

            # Queue is now unblocked
            fresh = task_bus.create_task(mode="review", prompt="after_reconcile", cwd=self.tmpdir.name)
            self.assertTrue(fresh["task_id"].startswith("dt-"))


if __name__ == "__main__":
    unittest.main()
