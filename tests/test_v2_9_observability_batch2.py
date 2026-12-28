"""Unit tests for Batch 2 layered Temporal timeouts (Schedule-To-Start / Start-To-Close) & monotonic clock guard."""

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


class Batch2LayeredTimeoutsTests(unittest.TestCase):
    def setUp(self) -> None:
        task_bus.clear_all_tasks_for_testing()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.addCleanup(task_bus.clear_all_tasks_for_testing)

    def test_schedule_to_start_is_one_shot_and_never_touches_dispatching(self) -> None:
        now_m = 10_000.0
        with mock.patch.object(task_bus.time, "monotonic", return_value=now_m):
            t_disp = task_bus.create_task(mode="review", prompt="p0", cwd=self.tmpdir.name, initial_state="dispatching")
            t_pend = task_bus.create_task(mode="review", prompt="p1", cwd=self.tmpdir.name, initial_state="pending", run_id="r-pend")
            t_run = task_bus.create_task(mode="review", prompt="p2", cwd=self.tmpdir.name, initial_state="pending", run_id="r-run")
            task_bus.claim_pending_task(t_run["task_id"])

            with task_bus._LOCK:
                task_bus._TASKS[t_disp["task_id"]].created_mono = now_m - 5000.0
                task_bus._TASKS[t_pend["task_id"]].dispatched_mono = now_m - 300.0
                task_bus._TASKS[t_run["task_id"]].claimed_mono = now_m - 300.0

            evs1 = task_bus.sweep_timed_out_tasks(schedule_to_start_s=240.0, start_to_close_s=2700.0)
            self.assertEqual(len(evs1), 1)
            self.assertEqual(evs1[0]["kind"], "schedule_to_start_stalled")
            self.assertEqual(evs1[0]["task"]["task_id"], t_pend["task_id"])
            # Non-destructive: pending stays pending so late claim still works
            self.assertEqual(task_bus.get_task(t_pend["task_id"])["state"], "pending")
            self.assertEqual(task_bus.get_task(t_disp["task_id"])["state"], "dispatching")

            # Second sweep does not duplicate the warning
            evs2 = task_bus.sweep_timed_out_tasks(schedule_to_start_s=240.0, start_to_close_s=2700.0)
            self.assertEqual(evs2, [])

            # Exceeding Start-To-Close retires both pending & running cleanly
            with task_bus._LOCK:
                task_bus._TASKS[t_pend["task_id"]].dispatched_mono = now_m - 3000.0
                task_bus._TASKS[t_run["task_id"]].claimed_mono = now_m - 3000.0
            evs3 = task_bus.sweep_timed_out_tasks(schedule_to_start_s=240.0, start_to_close_s=2700.0)
            kinds = {e["task"]["task_id"]: e["kind"] for e in evs3}
            self.assertEqual(kinds, {
                t_pend["task_id"]: "start_to_close_timeout",
                t_run["task_id"]: "start_to_close_timeout",
            })
            self.assertEqual(task_bus.get_task(t_pend["task_id"])["cancel_reason"], "start_to_close_timeout")
            self.assertEqual(task_bus.get_task(t_run["task_id"])["cancel_reason"], "start_to_close_timeout")
            self.assertEqual(task_bus.get_task(t_disp["task_id"])["state"], "dispatching")

    def test_headless_sweep_emits_activity_and_monotonic_guard_resists_wall_clock_jump(self) -> None:
        base_mono = 10_000.0
        with (
            mock.patch.object(task_bus.time, "monotonic", return_value=base_mono),
            mock.patch.object(headless_resume.time, "monotonic", return_value=base_mono),
        ):
            t_pend = task_bus.create_task(mode="review", prompt="p1", cwd=self.tmpdir.name, initial_state="pending", run_id="r-s2s")
            with task_bus._LOCK:
                task_bus._TASKS[t_pend["task_id"]].dispatched_mono = base_mono - 400.0

            emitted: list[tuple] = []
            with mock.patch.object(headless_resume, "_emit_activity", side_effect=lambda *a, **kw: emitted.append((a, kw))):
                headless_resume._sweep_delegate_bus_timeouts()
            self.assertEqual(len(emitted), 1)
            self.assertEqual(emitted[0][1]["activity_phase"], "stalled")
            self.assertEqual(emitted[0][1]["task_id"], t_pend["task_id"])
            self.assertEqual(emitted[0][1]["run_id"], "r-s2s")

            # Wall-clock jumps +2 hours while monotonic clock only advanced 10s -> must NOT retire watched delegate
            url = "https://gemini.google.com/app/abcdef123456"
            base_wall = time.time()
            with headless_resume._LOCK:
                headless_resume._WATCHED_SESSIONS[url] = {
                    "url": url,
                    "delegate_task_id": t_pend["task_id"],
                    "delegate_dispatched_at": base_wall,
                    "delegate_dispatched_mono": base_mono - 10.0,
                    "last_seen": int(base_wall),
                    "next_poll_at": base_wall,
                    "last_checked_at": 0,
                }
                try:
                    headless_resume._next_watcher_candidate_locked(base_wall + 7200.0, set(), 1, False)
                    self.assertIn(url, headless_resume._WATCHED_SESSIONS)
                finally:
                    headless_resume._WATCHED_SESSIONS.pop(url, None)


if __name__ == "__main__":
    unittest.main()
