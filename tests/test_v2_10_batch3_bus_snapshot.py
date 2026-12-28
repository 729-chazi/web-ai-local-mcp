"""Unit tests for v2.10 Batch 3: zero-PII lock-free atomic task-bus snapshot & read-only restore."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import delegate_records
import task_bus


class TestTaskBusBatch3Snapshot(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.record_home = Path(self._td.name) / "records"
        self.work_dir = Path(self._td.name) / "workspace"
        self.work_dir.mkdir(parents=True)
        self._orig_home = delegate_records.RECORD_HOME
        delegate_records.RECORD_HOME = self.record_home
        task_bus.clear_all_tasks_for_testing()

    def tearDown(self) -> None:
        task_bus.clear_all_tasks_for_testing()
        delegate_records.RECORD_HOME = self._orig_home
        self._td.cleanup()

    def test_snapshot_is_zero_pii_and_private_permissions(self) -> None:
        attach = self.work_dir / "note.txt"
        attach.write_text("hello", encoding="utf-8")
        token = "a" * 32
        secret_prompt = "SECRET_PROMPT_BODY_991122"
        secret_cmd = "pytest -k SECRET_CMD_334455"
        secret_summary = "SECRET_REPORT_SUMMARY_667788"

        created = task_bus.create_task(
            mode="verify-and-review",
            prompt=secret_prompt,
            cwd=str(self.work_dir),
            test_cmd=secret_cmd,
            attachments=[str(attach)],
            account_id="acct_private_1",
            mention="MyPrivateMention",
            control_request_token=token,
            run_id="run_snap_01",
        )
        tid = created["task_id"]
        task_bus.claim_pending_task(tid)
        task_bus.report_task_done(
            task_id=tid,
            status="passed",
            summary=secret_summary,
            tests_passed=True,
        )

        snap_dir = self.record_home / "task-bus-snapshot"
        snap_file = snap_dir / "snapshot.json"
        self.assertTrue(snap_file.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(snap_dir.stat().st_mode) & 0o077, 0)
            self.assertEqual(stat.S_IMODE(snap_file.stat().st_mode) & 0o077, 0)

        raw_text = snap_file.read_text(encoding="utf-8")
        for forbidden in (
            secret_prompt,
            secret_cmd,
            secret_summary,
            str(self.work_dir),
            str(attach),
            token,
            "acct_private_1",
            "MyPrivateMention",
        ):
            self.assertNotIn(forbidden, raw_text)

        parsed = json.loads(raw_text)
        self.assertEqual(parsed["schema_version"], 1)
        self.assertEqual(len(parsed["tasks"]), 1)
        entry = parsed["tasks"][0]
        self.assertEqual(entry["task_id"], tid)
        self.assertEqual(entry["run_id"], "run_snap_01")
        self.assertEqual(entry["state"], "passed")
        self.assertTrue(entry["is_terminal"])
        self.assertTrue(entry["read_only_snapshot"])
        self.assertGreater(entry["report_bytes"], 0)
        for forbidden_key in ("prompt", "test_cmd", "cwd", "attachments", "report", "control_request_token"):
            self.assertNotIn(forbidden_key, entry)

    def test_restart_restore_is_strictly_read_only_and_never_claimable(self) -> None:
        created = task_bus.create_task(
            mode="review",
            prompt="check diff",
            cwd=str(self.work_dir),
            initial_state="pending",
        )
        tid = created["task_id"]

        # Simulate process restart: wipe in-memory registry
        task_bus.clear_all_tasks_for_testing()
        self.assertEqual(task_bus.list_tasks(), [])
        self.assertIsNone(task_bus.get_task(tid))
        self.assertIsNone(task_bus.claim_pending_task())

        restored = task_bus.load_persisted_task_snapshots()
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["task_id"], tid)
        self.assertTrue(restored[0]["read_only_snapshot"])
        # Confirm reading snapshots did NOT re-enqueue anything into live bus
        self.assertEqual(task_bus.list_tasks(), [])
        self.assertIsNone(task_bus.claim_pending_task())
        self.assertIsNone(task_bus.claim_pending_task(tid))

    def test_polls_never_trigger_snapshot_writes(self) -> None:
        token = "b" * 32
        created = task_bus.create_task(
            mode="verify",
            prompt="run tests",
            cwd=str(self.work_dir),
            control_request_token=token,
        )
        tid = created["task_id"]

        with mock.patch.object(task_bus, "write_json_record") as m_write:
            task_bus.get_task(tid)
            task_bus.list_tasks()
            task_bus.summarize_tasks()
            task_bus.wait_for_task(tid, timeout=0.0)
            task_bus.get_control_task(tid, timeout=0.0, expected_token=token)
            m_write.assert_not_called()

    def test_snapshot_writes_outside_lock_and_monotonic_generation_prevents_clobber(self) -> None:
        lock_states: list[bool] = []
        orig_write = task_bus.write_json_record

        def _spy_write(*args, **kwargs):
            lock_states.append(task_bus._LOCK.locked())
            return orig_write(*args, **kwargs)

        with mock.patch.object(task_bus, "write_json_record", side_effect=_spy_write):
            created = task_bus.create_task(mode="review", prompt="p1", cwd=str(self.work_dir))
            task_bus.cancel_task(created["task_id"], reason="done")

        self.assertGreaterEqual(len(lock_states), 2)
        self.assertTrue(all(locked is False for locked in lock_states))

        # Stale generation must be ignored by _write_snapshot_best_effort
        stale_payload = {
            "schema_version": 1,
            "generation": 1,
            "saved_at": "2020-01-01 00:00:00",
            "tasks": [{"task_id": "dt-stale", "mode": "review", "state": "pending"}],
        }
        self.assertFalse(task_bus._write_snapshot_best_effort((1, stale_payload)))
        restored = task_bus.load_persisted_task_snapshots()
        self.assertEqual(restored[0]["task_id"], created["task_id"])
        self.assertEqual(restored[0]["state"], "cancelled")

    def test_corrupted_or_unavailable_snapshot_fails_safely(self) -> None:
        # Write failure does not break task creation
        with mock.patch.object(task_bus, "write_json_record", side_effect=OSError("disk full")):
            created = task_bus.create_task(mode="review", prompt="still works", cwd=str(self.work_dir))
        self.assertEqual(created["state"], "pending")

        # Corrupted JSON returns []
        self.record_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.record_home, 0o700)
        snap_dir = self.record_home / "task-bus-snapshot"
        snap_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        snap_file = snap_dir / "snapshot.json"
        snap_file.write_text("{not valid json", encoding="utf-8")
        os.chmod(snap_file, 0o600)
        self.assertEqual(task_bus.load_persisted_task_snapshots(), [])

        # Wrong schema version & boolean True==1 bypass rejected
        snap_file.write_text(json.dumps({"schema_version": 99, "tasks": []}), encoding="utf-8")
        self.assertEqual(task_bus.load_persisted_task_snapshots(), [])
        snap_file.write_text(json.dumps({"schema_version": True, "tasks": []}), encoding="utf-8")
        self.assertEqual(task_bus.load_persisted_task_snapshots(), [])

        # Non-str fields and invalid state/mode entries are dropped cleanly
        snap_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "tasks": [
                        {"task_id": {"bad": 1}, "mode": "review", "state": "passed"},
                        {"task_id": "dt-badstate", "mode": "review", "state": "hacked"},
                        {"task_id": "dt-badmode", "mode": "evil", "state": "passed"},
                        {"task_id": "dt-good1234", "mode": "review", "state": "passed"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        loaded = task_bus.load_persisted_task_snapshots()
        self.assertEqual([x["task_id"] for x in loaded], ["dt-good1234"])


if __name__ == "__main__":
    unittest.main()
