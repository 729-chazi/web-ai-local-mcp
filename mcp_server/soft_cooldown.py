"""In-memory soft cooldown store for deprioritizing flaky accounts without emptying pools."""

from __future__ import annotations

import time
from typing import Callable

DEFAULT_SOFT_COOLDOWN_TTL_S = 600.0


class SoftCooldownStore:
    """Caller-synchronized soft cooldown tracker keyed by (backend, account_id)."""

    def __init__(
        self,
        *,
        default_ttl_s: float = DEFAULT_SOFT_COOLDOWN_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.default_ttl_s = float(default_ttl_s)
        self._clock = clock
        self.entries: dict[tuple[str, str], dict[str, float | int]] = {}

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

    def clear(self, backend: str, acct: str) -> None:
        self.entries.pop((backend, acct), None)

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
