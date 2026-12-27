"""Unit tests for v3.0 M1-1 unified SQLite WAL state store (`mcp_server/state_db.py`)
and migrated stores (`soft_cooldown.py`, `interactive_handoff.py`).
"""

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

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import interactive_handoff
from mcp_server.soft_cooldown import SoftCooldownStore
from mcp_server.state_db import StateDB


class TestStateDB(unittest.TestCase):
    def test_crud_ttl_and_replace_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            db = StateDB(db_path)

            now = 1000.0
            db.set("ns1", "k1", {"v": 1}, ttl_s=60.0, now=now)
            db.set("ns1", "k2", {"v": 2}, now=now)
            self.assertEqual(db.get("ns1", "k1", now=now + 30.0), {"v": 1})
            self.assertIsNone(db.get("ns1", "k1", now=now + 61.0))
            self.assertEqual(db.list_namespace("ns1", now=now + 61.0), {"k2": {"v": 2}})
            self.assertEqual(db.prune_expired("ns1", now=now + 61.0), 1)

            db.replace_namespace("ns1", {"k3": ({"v": 3}, None)}, now=now + 70.0)
            self.assertEqual(db.list_namespace("ns1", now=now + 70.0), {"k3": {"v": 3}})
            self.assertTrue(db.delete("ns1", "k3"))
            self.assertFalse(db.delete("ns1", "k3"))

            if os.name == "posix":
                mode = stat.S_IMODE(db_path.lstat().st_mode)
                self.assertEqual(mode & 0o077, 0)

    def test_symlink_db_and_dir_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            real_file = Path(td) / "real.db"
            real_file.write_bytes(b"")
            link_db = Path(td) / "link.db"
            link_db.symlink_to(real_file)
            db = StateDB(link_db)
            with self.assertRaises(OSError):
                db.set("ns", "k", {"a": 1})

    def test_concurrent_writers_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "concurrent.db")
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    for i in range(15):
                        db.set("conc", f"t{idx}_{i}", {"idx": idx, "i": i})
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(db.list_namespace("conc")), 60)

    def test_legacy_json_auto_migration_for_soft_cooldown_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wall_now = 2000.0
            mono_now = 500.0

            # 1. SoftCooldownStore auto-migrates legacy JSON
            legacy_cd = root / "soft_cooldown.json"
            legacy_cd.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": [
                            {
                                "backend": "aistudio-web",
                                "account": "acct-1",
                                "count": 2,
                                "ttl_s": 600.0,
                                "last_at_epoch": wall_now - 10.0,
                                "until_epoch": wall_now + 300.0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            store = SoftCooldownStore(
                clock=lambda: mono_now,
                wall_clock=lambda: wall_now,
                state_path=legacy_cd,
            )
            self.assertTrue(store.is_cooled_down("aistudio-web", "acct-1"))
            self.assertTrue(legacy_cd.read_bytes().startswith(b"SQLite format 3"))

            # 2. interactive_handoff auto-migrates legacy session_handoff.json into state.db
            legacy_ho = root / "session_handoff.json"
            legacy_ho.write_text(
                json.dumps(
                    {
                        "projects": {
                            "demo": {
                                "project": "demo",
                                "goal": "ship v3",
                                "updated_at": wall_now,
                                "updated_at_iso": "2026-12-27 18:00:00",
                            }
                        },
                        "latest_project": "demo",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(interactive_handoff, "STATE_DIR", root), \
                 mock.patch.object(interactive_handoff, "HANDOFF_FILE", legacy_ho), \
                 mock.patch.object(interactive_handoff, "HANDOFF_LOCK_FILE", root / ".lock"):
                entry, md = interactive_handoff.load_session_handoff("demo")
                self.assertIsNotNone(entry)
                self.assertEqual(entry["goal"], "ship v3")
                self.assertIn("ship v3", md)
                self.assertTrue((root / "state.db").is_file())

    def test_db_unlink_recovery_and_atomic_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "recover.db"
            db = StateDB(db_path)
            db.set("ns", "k", {"v": 1})
            # Simulate external deletion of the SQLite file
            for suffix in ("", "-wal", "-shm"):
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
            # Next call must recreate schema cleanly without OperationalError
            db.set("ns", "k2", {"v": 2})
            self.assertEqual(db.get("ns", "k2"), {"v": 2})

            # Atomic read-modify-write under 4 concurrent threads (zero lost updates)
            errors: list[Exception] = []

            def inc_worker() -> None:
                try:
                    for _ in range(15):
                        db.update("ns", "counter", lambda cur: int(cur or 0) + 1, default=0)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=inc_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(db.get("ns", "counter"), 60)

    def test_soft_cooldown_shared_db_migration_preserves_existing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wall_now = 3000.0
            mono_now = 600.0
            shared_db = StateDB(root / "shared.db")
            shared_db.set(
                "soft_cooldown",
                "aistudio-web:existing-acct",
                {
                    "backend": "aistudio-web",
                    "account": "existing-acct",
                    "count": 2,
                    "ttl_s": 600.0,
                    "last_at_epoch": wall_now - 5.0,
                    "until_epoch": wall_now + 300.0,
                },
                now=wall_now,
            )
            legacy_cd = root / "soft_cooldown.json"
            legacy_cd.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": [
                            {
                                "backend": "aistudio-web",
                                "account": "legacy-acct",
                                "count": 2,
                                "ttl_s": 600.0,
                                "last_at_epoch": wall_now - 10.0,
                                "until_epoch": wall_now + 300.0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            store = SoftCooldownStore(
                clock=lambda: mono_now,
                wall_clock=lambda: wall_now,
                state_path=legacy_cd,
                db=shared_db,
            )
            self.assertTrue(store.is_cooled_down("aistudio-web", "existing-acct"))
            self.assertTrue(store.is_cooled_down("aistudio-web", "legacy-acct"))


if __name__ == "__main__":
    unittest.main()
