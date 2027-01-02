"""Unified SQLite (WAL) local state store for web-ai-local-mcp v3.0.

Replaces duplicated hand-rolled JSON file locks, temp-file fsync/replace loops,
and ad-hoc TTL ledgers with a single stdlib sqlite3 WAL database (`0o700` private
dir, `0o600` file, symlink-safe, atomic transactions, automatic legacy JSON import).
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULT_STATE_DIR = Path.home() / ".gemini-local-mcp"
DEFAULT_STATE_DB_PATH = DEFAULT_STATE_DIR / "state.db"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kv_store (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL,
    PRIMARY KEY (namespace, key)
);
CREATE INDEX IF NOT EXISTS idx_kv_expires
    ON kv_store (expires_at)
    WHERE expires_at IS NOT NULL;
"""


def _ensure_safe_db_path(db_path: Path) -> tuple[int, int] | None:
    """Ensure parent dir is safe, reject symlinks, and atomically pre-create DB file with 0o600."""
    parent = db_path.parent
    if parent.is_symlink():
        raise OSError("refusing symlink state directory")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        st = parent.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise OSError("state directory is not a safe directory")
        # Only tighten permissions on non-sticky directories owned by the current user
        if (
            hasattr(os, "getuid")
            and st.st_uid == os.getuid()
            and not (st.st_mode & stat.S_ISVTX)
            and (st.st_mode & 0o077)
        ):
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if candidate.is_symlink():
            raise OSError(f"refusing symlink state file: {candidate.name}")
    if os.name == "posix":
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(db_path), flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("state database path is not a regular file")
            if st.st_mode & 0o077:
                os.fchmod(fd, 0o600)
            return (st.st_dev, st.st_ino)
        finally:
            os.close(fd)
    return None


def _harden_db_permissions(db_path: Path) -> None:
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        fd = -1
        try:
            fd = os.open(str(candidate), flags)
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and (st.st_mode & 0o077):
                os.fchmod(fd, 0o600)
        except OSError:
            pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


class StateDB:
    """Thread-safe, multi-process-safe SQLite WAL key-value store with namespaces & TTL."""

    def __init__(self, db_path: Path | str | None = None, *, journal_mode: str = "WAL") -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_STATE_DB_PATH
        self._journal_mode = "DELETE" if str(journal_mode).upper() == "DELETE" else "WAL"
        self._lock = threading.RLock()
        self._initialized_ino: tuple[int, int] | None = None
        self._initialized_nonposix: bool = False

    def current_inode(self) -> tuple[int, int] | None:
        if os.name != "posix":
            return None
        try:
            st = self.db_path.lstat()
            if stat.S_ISREG(st.st_mode):
                return (st.st_dev, st.st_ino)
        except OSError:
            pass
        return None

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            ino = _ensure_safe_db_path(self.db_path)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=5.0,
                isolation_level=None,
            )
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA synchronous=NORMAL")
                try:
                    db_size = self.db_path.stat().st_size
                except OSError:
                    db_size = 0
                if os.name == "posix":
                    needs_init = (ino is None) or (self._initialized_ino != ino) or (db_size == 0)
                else:
                    needs_init = (not self._initialized_nonposix) or (db_size == 0)
                if needs_init:
                    conn.execute(f"PRAGMA journal_mode={self._journal_mode}")
                    conn.executescript(_SCHEMA_SQL)
                    if os.name == "posix":
                        self._initialized_ino = self.current_inode()
                    else:
                        self._initialized_nonposix = True
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.execute("COMMIT")
            except Exception:
                if write:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                conn.close()
                _harden_db_permissions(self.db_path)

    def get(self, namespace: str, key: str, *, now: float | None = None) -> Any | None:
        ts = time.time() if now is None else float(now)
        with self._connect(write=False) as conn:
            row = conn.execute(
                "SELECT value_json, expires_at FROM kv_store WHERE namespace = ? AND key = ?",
                (namespace, key),
            ).fetchone()
        if row is None:
            return None
        val_json, expires_at = row
        if expires_at is not None and float(expires_at) <= ts:
            return None
        try:
            return json.loads(val_json)
        except ValueError:
            return None

    def set(
        self,
        namespace: str,
        key: str,
        value: Any,
        *,
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        expires_at = (ts + float(ttl_s)) if ttl_s is not None else None
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self._connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO kv_store (namespace, key, value_json, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(namespace, key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at,
                    expires_at = excluded.expires_at
                """,
                (namespace, key, payload, ts, expires_at),
            )

    def update(
        self,
        namespace: str,
        key: str,
        updater: Callable[[Any], Any],
        *,
        default: Any = None,
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> Any:
        """Cross-process atomic read-modify-write inside a single BEGIN IMMEDIATE transaction."""
        ts = time.time() if now is None else float(now)
        expires_at = (ts + float(ttl_s)) if ttl_s is not None else None
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT value_json, expires_at FROM kv_store WHERE namespace = ? AND key = ?",
                (namespace, key),
            ).fetchone()
            current = default
            if row is not None:
                val_json, cur_exp = row
                if cur_exp is None or float(cur_exp) > ts:
                    try:
                        current = json.loads(val_json)
                    except ValueError:
                        current = default
            updated = updater(current)
            payload = json.dumps(updated, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            conn.execute(
                """
                INSERT INTO kv_store (namespace, key, value_json, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(namespace, key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at,
                    expires_at = excluded.expires_at
                """,
                (namespace, key, payload, ts, expires_at),
            )
            return updated

    def delete(self, namespace: str, key: str) -> bool:
        with self._connect(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM kv_store WHERE namespace = ? AND key = ?",
                (namespace, key),
            )
            return cur.rowcount > 0

    def list_namespace(self, namespace: str, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._connect(write=False) as conn:
            rows = conn.execute(
                "SELECT key, value_json, expires_at FROM kv_store WHERE namespace = ?",
                (namespace,),
            ).fetchall()
        out: dict[str, Any] = {}
        for key, val_json, expires_at in rows:
            if expires_at is not None and float(expires_at) <= ts:
                continue
            try:
                out[str(key)] = json.loads(val_json)
            except ValueError:
                continue
        return out

    def replace_namespace(
        self,
        namespace: str,
        items: dict[str, tuple[Any, float | None]],
        *,
        now: float | None = None,
    ) -> None:
        """Atomically replace all entries in a namespace inside a single SQLite transaction."""
        ts = time.time() if now is None else float(now)
        rows = [
            (
                namespace,
                str(key),
                json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                ts,
                (ts + float(ttl_s)) if ttl_s is not None else None,
            )
            for key, (val, ttl_s) in items.items()
        ]
        with self._connect(write=True) as conn:
            conn.execute("DELETE FROM kv_store WHERE namespace = ?", (namespace,))
            if rows:
                conn.executemany(
                    "INSERT INTO kv_store (namespace, key, value_json, updated_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )

    def prune_expired(self, namespace: str | None = None, *, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._connect(write=True) as conn:
            if namespace is None:
                cur = conn.execute(
                    "DELETE FROM kv_store WHERE expires_at IS NOT NULL AND expires_at <= ?",
                    (ts,),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM kv_store WHERE namespace = ? AND expires_at IS NOT NULL AND expires_at <= ?",
                    (namespace, ts),
                )
            return int(cur.rowcount)

    def migrate_json_once(
        self,
        namespace: str,
        legacy_path: Path,
        loader: Callable[[Path], dict[str, tuple[Any, float | None]]],
        *,
        now: float | None = None,
    ) -> bool:
        """Atomically and idempotently import a legacy JSON file into `namespace` once.

        Reads/parses `legacy_path` outside the SQLite write lock and double-checks the
        `_meta` marker inside `BEGIN IMMEDIATE`. Never writes an "absent" marker so
        future files are not poisoned.
        """
        marker_key = f"migrated:{namespace}"
        if self.get("_meta", marker_key) is not None:
            return False
        if legacy_path.is_symlink() or not legacy_path.is_file():
            return False
        try:
            items = loader(legacy_path)
        except Exception:
            return False
        ts = time.time() if now is None else float(now)
        try:
            rows = [
                (
                    namespace,
                    str(key),
                    json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                    ts,
                    (ts + float(ttl_s)) if ttl_s is not None else None,
                )
                for key, (val, ttl_s) in items.items()
            ]
        except (TypeError, ValueError):
            return False
        with self._connect(write=True) as conn:
            existing = conn.execute(
                "SELECT 1 FROM kv_store WHERE namespace = '_meta' AND key = ?",
                (marker_key,),
            ).fetchone()
            if existing is not None:
                return False
            if rows:
                conn.executemany(
                    "INSERT OR IGNORE INTO kv_store (namespace, key, value_json, updated_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
            meta_json = json.dumps(
                {"source": legacy_path.name, "status": "imported", "count": len(rows)},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO kv_store (namespace, key, value_json, updated_at, expires_at) VALUES ('_meta', ?, ?, ?, NULL)",
                (marker_key, meta_json, ts),
            )
            return True


_DEFAULT_DB_LOCK = threading.Lock()
_DEFAULT_DB: StateDB | None = None


def get_default_state_db() -> StateDB:
    global _DEFAULT_DB
    with _DEFAULT_DB_LOCK:
        if _DEFAULT_DB is None:
            _DEFAULT_DB = StateDB(DEFAULT_STATE_DB_PATH)
        return _DEFAULT_DB


def reset_default_state_db() -> None:
    global _DEFAULT_DB
    with _DEFAULT_DB_LOCK:
        _DEFAULT_DB = None
