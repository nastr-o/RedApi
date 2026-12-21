"""Minimal in-memory TTL cache.

Used for bursts of identical reads (fresh) and as the last fallback tier: if every live request path fails, we'd
rather serve a slightly-stale cached response than a 502. Single process only.

Bounded (2026-12-21): entries older than `max_age` are dropped, and past `max_entries` the oldest go first, so a long
busy run can't grow the process's memory without end (it never evicted anything before).
"""

import time
from typing import Any, Optional, Tuple


class TTLCache:
    def __init__(self, max_age: float = 3600.0, max_entries: int = 1500) -> None:
        self._store: dict[str, Tuple[float, Any]] = {}
        self.max_age = max_age
        self.max_entries = max_entries
        self._sets = 0

    def get_fresh(self, key: str, ttl: float) -> Optional[Any]:
        entry = self._store.get(key)
        if not entry:
            return None
        ts, value = entry
        return value if (time.monotonic() - ts) <= ttl else None

    def get_stale(self, key: str, max_age: float) -> Optional[Any]:
        entry = self._store.get(key)
        if not entry:
            return None
        ts, value = entry
        return value if (time.monotonic() - ts) <= max_age else None

    def set(self, key: str, value: Any) -> None:
        self._store.pop(key, None)  # re-insert so the dict's order stays oldest-first
        self._store[key] = (time.monotonic(), value)
        self._sets += 1
        if self._sets % 50 == 0 or len(self._store) > self.max_entries:
            self.prune()

    def prune(self) -> None:
        cutoff = time.monotonic() - self.max_age
        for key in [k for k, (ts, _) in self._store.items() if ts < cutoff]:
            del self._store[key]
        while len(self._store) > self.max_entries:
            del self._store[next(iter(self._store))]

    def __len__(self) -> int:
        return len(self._store)
