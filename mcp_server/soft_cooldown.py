"""Soft cooldown store with optional lightweight TTL atomic JSON persistence."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import stat
import time
from typing import Callable

DEFAULT_SOFT_COOLDOWN_TTL_S = 600.0
_MAX_STATE_BYTES = 128 * 1024


class SoftCooldownStore:
    """Caller-synchronized soft cooldown tracker keyed by (backend, account_id)."""

    def __init__(
        self,
        *,
        default_ttl_s: float = DEFAULT_SOFT_COOLDOWN_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        state_path: Path | str | None = None,
    ) -> None:
        self.default_ttl_s = float(default_ttl_s)
        self._clock = clock
        self._wall_clock = wall_clock
        self._state_path: Path | None = Path(state_path) if state_path is not None else None
        self.entries: dict[tuple[str, str], dict[str, float | int]] = {}
        if self._state_path is not None:
            self._load_from_disk()

    def _load_from_disk(self) -> None:
        path = self._state_path
        if path is None:
            return
        try:
            parent = path.parent
            if not parent.is_dir():
                return
            dir_fd = os.open(str(parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                fd = os.open(path.name, flags, dir_fd=dir_fd)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_STATE_BYTES:
                        return
                    f = os.fdopen(fd, "rb")
                    fd = -1
                    with f:
                        raw = f.read(_MAX_STATE_BYTES + 1)
                    if len(raw) > _MAX_STATE_BYTES:
                        return
                finally:
                    if fd >= 0:
                        os.close(fd)
            finally:
                os.close(dir_fd)
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return

        if not isinstance(payload, dict):
            return
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list):
            return

        mono_now = self._clock()
        wall_now = self._wall_clock()
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            backend = str(item.get("backend") or "").strip()
            acct = str(item.get("account") or "").strip()
            if not backend or not acct:
                continue
            try:
                count = int(item.get("count", 0))
                ttl_s = max(1.0, float(item.get("ttl_s", self.default_ttl_s)))
                last_at_epoch = float(item.get("last_at_epoch", 0.0))
                until_epoch = float(item.get("until_epoch", 0.0))
            except (TypeError, ValueError):
                continue
            age = max(0.0, wall_now - last_at_epoch)
            remaining_until = min(until_epoch - wall_now, ttl_s)
            # Drop expired records on load
            if remaining_until <= 0.0 and age > ttl_s:
                continue
            self.entries[(backend, acct)] = {
                "count": max(1, count),
                "last_at": mono_now - age,
                "until": (mono_now + remaining_until) if remaining_until > 0.0 else 0.0,
                "ttl_s": ttl_s,
            }

    def _persist_to_disk(self) -> None:
        path = self._state_path
        if path is None:
            return
        mono_now = self._clock()
        wall_now = self._wall_clock()
        serialized: list[dict[str, object]] = []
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
            serialized.append(
                {
                    "backend": backend,
                    "account": acct,
                    "count": int(rec.get("count", 1)),
                    "ttl_s": rec_ttl,
                    "last_at_epoch": wall_now - age,
                    "until_epoch": (wall_now + remaining_until) if remaining_until > 0.0 else 0.0,
                }
            )
        for k in expired_keys:
            self.entries.pop(k, None)

        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = path.parent / f".{path.name}.tmp.{secrets.token_hex(4)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                f = os.fdopen(fd, "w", encoding="utf-8")
                fd = -1
                with f:
                    json.dump({"version": 1, "entries": serialized}, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except Exception:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        except OSError:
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
        self._persist_to_disk()

    def clear(self, backend: str, acct: str) -> None:
        removed = self.entries.pop((backend, acct), None)
        if removed is not None:
            self._persist_to_disk()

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
