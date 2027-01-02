"""Soft cooldown store backed by unified SQLite WAL persistence (`mcp_server/state_db.py`)."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time
from typing import Callable, Iterator

from mcp_server.state_db import StateDB

DEFAULT_SOFT_COOLDOWN_TTL_S = 600.0
_MAX_LEGACY_STATE_BYTES = 128 * 1024
_NAMESPACE = "soft_cooldown"


def _read_bytes_nofollow(path: Path, max_bytes: int) -> bytes | None:
    """Safely read up to `max_bytes` from a regular file without following symlinks."""
    parent = path.parent
    if not parent.is_dir() or parent.is_symlink():
        return None
    if os.name == "posix":
        dir_fd = os.open(
            str(parent),
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(path.name, flags, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return None
                with os.fdopen(fd, "rb") as f:
                    fd = -1
                    return f.read(max_bytes)
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(dir_fd)
    if path.is_symlink() or not path.is_file():
        return None
    with open(path, "rb") as f:
        return f.read(max_bytes)


def _read_legacy_json(path: Path) -> list[dict[str, object]]:
    raw = _read_bytes_nofollow(path, _MAX_LEGACY_STATE_BYTES + 1)
    if raw is None or len(raw) > _MAX_LEGACY_STATE_BYTES:
        return []
    payload = json.loads(raw.decode("utf-8"))
    raw_entries = payload.get("entries") if isinstance(payload, dict) else None
    return [item for item in raw_entries if isinstance(item, dict)] if isinstance(raw_entries, list) else []


@contextmanager
def _migration_lock(target: Path) -> Iterator[bool]:
    """Serialize in-place legacy JSON -> SQLite upgrades across processes."""
    lock_path = target.with_name(f".{target.name}.migrate.lock")
    if os.name != "posix":
        yield True
        return
    import fcntl

    if lock_path.is_symlink():
        yield False
        return
    fd = -1
    locked = False
    try:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        locked = True
    except OSError:
        locked = False
    try:
        yield locked
    finally:
        if fd >= 0:
            if locked:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


class SoftCooldownStore:
    """Caller-synchronized soft cooldown tracker keyed by (backend, account_id)."""

    def __init__(
        self,
        *,
        default_ttl_s: float = DEFAULT_SOFT_COOLDOWN_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        state_path: Path | str | None = None,
        db: StateDB | None = None,
    ) -> None:
        self.default_ttl_s = float(default_ttl_s)
        self._clock = clock
        self._wall_clock = wall_clock
        self._state_path: Path | None = Path(state_path) if state_path is not None else None
        self._db: StateDB | None = db
        if self._db is None and self._state_path is not None:
            self._db = StateDB(self._state_path)
        self.entries: dict[tuple[str, str], dict[str, float | int]] = {}
        if self._db is not None:
            self._load_from_disk()

    def _hydrate_record(self, item: dict[str, object], mono_now: float, wall_now: float) -> None:
        backend = str(item.get("backend") or "").strip()
        acct = str(item.get("account") or "").strip()
        if not backend or not acct:
            return
        try:
            import math
            count = int(item.get("count", 0))
            ttl_s = float(item.get("ttl_s", self.default_ttl_s))
            last_at_epoch = float(item.get("last_at_epoch", 0.0))
            until_epoch = float(item.get("until_epoch", 0.0))
            if not (math.isfinite(ttl_s) and math.isfinite(last_at_epoch) and math.isfinite(until_epoch)):
                return
            ttl_s = max(1.0, ttl_s)
        except (TypeError, ValueError):
            return
        age = max(0.0, wall_now - last_at_epoch)
        remaining_until = min(until_epoch - wall_now, ttl_s)
        if remaining_until <= 0.0 and age > ttl_s:
            return
        self.entries[(backend, acct)] = {
            "count": max(1, count),
            "last_at": mono_now - age,
            "until": (mono_now + remaining_until) if remaining_until > 0.0 else 0.0,
            "ttl_s": ttl_s,
        }

    def _serialize_entries(self, mono_now: float, wall_now: float) -> dict[str, tuple[object, float | None]]:
        items: dict[str, tuple[object, float | None]] = {}
        expired_keys: list[tuple[str, str]] = []
        for (backend, acct), rec in list(self.entries.items()):
            rec_ttl = float(rec.get("ttl_s", self.default_ttl_s))
            until_mono = float(rec.get("until", 0.0))
            last_mono = float(rec.get("last_at", 0.0))
            remaining_until = until_mono - mono_now
            age = max(0.0, mono_now - last_mono)
            if remaining_until <= 0.0 and age > rec_ttl:
                expired_keys.append((backend, acct))
                continue
            payload = {
                "backend": backend,
                "account": acct,
                "count": int(rec.get("count", 1)),
                "ttl_s": rec_ttl,
                "last_at_epoch": wall_now - age,
                "until_epoch": (wall_now + remaining_until) if remaining_until > 0.0 else 0.0,
            }
            items[f"{backend}:{acct}"] = (payload, None)
        for k in expired_keys:
            self.entries.pop(k, None)
        return items

    def _migrate_legacy_file_in_place(self, mono_now: float, wall_now: float) -> str:
        """Atomically upgrade a legacy JSON (or corrupt non-SQLite) file at `self._state_path` to SQLite.

        Returns:
          - "migrated": upgrade succeeded and hydrated in-memory entries.
          - "already_sqlite": another process already upgraded the file (caller should read SQLite).
          - "failed": lock/read/replace failed without modifying legacy data (caller should stop).
        """
        assert self._state_path is not None and self._db is not None
        with _migration_lock(self._state_path) as locked:
            if not locked:
                return "failed"
            # Re-check header under lock in case another process already migrated it
            try:
                head = _read_bytes_nofollow(self._state_path, 16)
            except OSError:
                return "failed"
            if head is None or not head or head.startswith(b"SQLite format 3"):
                return "already_sqlite"

            legacy_items: list[dict[str, object]] = []
            try:
                legacy_items = _read_legacy_json(self._state_path)
            except OSError:
                # Transient I/O error: abort without modifying or deleting the legacy file
                return "failed"
            except ValueError:
                # Corrupt non-SQLite JSON debris: replace cleanly with an empty SQLite DB
                legacy_items = []

            for item in legacy_items:
                self._hydrate_record(item, mono_now, wall_now)

            items = self._serialize_entries(mono_now, wall_now)
            # Build a complete temporary SQLite DB first (journal_mode=DELETE for clean single-file replace),
            # then atomically os.replace() over `self._state_path` so write failures never lose legacy data.
            tmp_db = self._state_path.with_name(
                f".{self._state_path.name}.migrate.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            )
            try:
                StateDB(tmp_db, journal_mode="DELETE").replace_namespace(_NAMESPACE, items, now=wall_now)
                os.replace(tmp_db, self._state_path)
            except (OSError, sqlite3.Error):
                try:
                    tmp_db.unlink(missing_ok=True)
                except OSError:
                    pass
                return "failed"
            return "migrated"

    def _load_from_disk(self) -> None:
        if self._db is None:
            return
        if self._state_path is not None and self._state_path.is_symlink():
            return
        wall_now = self._wall_clock()
        mono_now = self._clock()
        if self._state_path is not None and self._state_path.exists():
            try:
                head = _read_bytes_nofollow(self._state_path, 16)
            except OSError:
                return
            if head is not None and head and not head.startswith(b"SQLite format 3"):
                if self._db.db_path == self._state_path:
                    status = self._migrate_legacy_file_in_place(mono_now, wall_now)
                    if status != "already_sqlite":
                        return
                else:
                    # External shared StateDB: non-destructively import legacy JSON without wiping existing DB rows
                    def _loader(p: Path) -> dict[str, tuple[object, float | None]]:
                        out: dict[str, tuple[object, float | None]] = {}
                        for item in _read_legacy_json(p):
                            b = str(item.get("backend") or "").strip()
                            a = str(item.get("account") or "").strip()
                            if b and a:
                                out[f"{b}:{a}"] = (item, None)
                        return out

                    try:
                        self._db.migrate_json_once(_NAMESPACE, self._state_path, _loader, now=wall_now)
                    except (OSError, sqlite3.Error):
                        pass
        try:
            rows = self._db.list_namespace(_NAMESPACE, now=wall_now)
        except (OSError, ValueError, sqlite3.Error):
            return
        for item in rows.values():
            if isinstance(item, dict):
                self._hydrate_record(item, mono_now, wall_now)

    def _persist_to_disk(self) -> None:
        if self._db is None:
            return
        if self._state_path is not None and self._state_path.is_symlink():
            return
        mono_now = self._clock()
        wall_now = self._wall_clock()
        items = self._serialize_entries(mono_now, wall_now)
        try:
            self._db.replace_namespace(_NAMESPACE, items, now=wall_now)
        except (OSError, ValueError, sqlite3.Error):
            pass

    def _persist_single_entry(self, backend: str, acct: str) -> None:
        if self._db is None:
            return
        if self._state_path is not None and self._state_path.is_symlink():
            return
        rec = self.entries.get((backend, acct))
        if not rec:
            self._delete_single_entry(backend, acct)
            return
        mono_now = self._clock()
        wall_now = self._wall_clock()
        rec_ttl = float(rec.get("ttl_s", self.default_ttl_s))
        until_mono = float(rec.get("until", 0.0))
        last_mono = float(rec.get("last_at", 0.0))
        remaining_until = until_mono - mono_now
        age = max(0.0, mono_now - last_mono)
        payload = {
            "backend": backend,
            "account": acct,
            "count": int(rec.get("count", 1)),
            "ttl_s": rec_ttl,
            "last_at_epoch": wall_now - age,
            "until_epoch": (wall_now + remaining_until) if remaining_until > 0.0 else 0.0,
        }
        try:
            self._db.set(_NAMESPACE, f"{backend}:{acct}", payload, now=wall_now)
        except (OSError, ValueError, sqlite3.Error):
            pass

    def _delete_single_entry(self, backend: str, acct: str) -> None:
        if self._db is None:
            return
        if self._state_path is not None and self._state_path.is_symlink():
            return
        try:
            self._db.delete(_NAMESPACE, f"{backend}:{acct}")
        except (OSError, ValueError, sqlite3.Error):
            pass

    def record_failure(
        self,
        backend: str,
        acct: str,
        *,
        threshold: int = 2,
        ttl_s: float | None = None,
    ) -> None:
        if not backend or not acct:
            return
        eff_ttl = float(self.default_ttl_s if ttl_s is None else ttl_s)
        key = (backend, acct)
        now = self._clock()
        rec = self.entries.get(key)
        prev_ttl = float(rec.get("ttl_s", self.default_ttl_s)) if rec else eff_ttl
        count = (
            (int(rec["count"]) + 1)
            if (rec and now - float(rec.get("last_at", 0.0)) <= prev_ttl)
            else 1
        )
        until = (now + eff_ttl) if count >= threshold else float(rec.get("until", 0.0) if rec else 0.0)
        self.entries[key] = {"count": count, "last_at": now, "until": until, "ttl_s": eff_ttl}
        self._persist_single_entry(backend, acct)

    def clear(self, backend: str, acct: str) -> None:
        removed = self.entries.pop((backend, acct), None)
        if removed is not None:
            self._delete_single_entry(backend, acct)

    def is_cooled_down(self, backend: str, acct: str) -> bool:
        rec = self.entries.get((backend, acct))
        if not rec:
            return False
        now = self._clock()
        if float(rec.get("until", 0.0)) > now:
            return True
        rec_ttl = float(rec.get("ttl_s", self.default_ttl_s))
        if now - float(rec.get("last_at", 0.0)) > rec_ttl:
            self.entries.pop((backend, acct), None)
        return False
