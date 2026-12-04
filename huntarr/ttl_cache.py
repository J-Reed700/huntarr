"""Bounded, thread-safe single-flight TTL cache.

Layer 1 — stdlib only. Prevents thundering herds on slow storage/Docker queries,
never caches failed payloads, and bounds both cached values and per-key locks
to ``max_keys`` so memory stays strictly O(max_keys).
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any


class TTLCache:
    """Thread-safe single-flight TTL cache with bounded eviction."""

    _MAX_KEYS = 200

    def __init__(self, max_keys: int | None = None) -> None:
        self._max_keys = max(1, int(max_keys if max_keys is not None else self._MAX_KEYS))
        # key -> (stored_monotonic, ttl_seconds, value)
        self._d: dict[Any, tuple[float, float, Any]] = {}
        self._key_locks: dict[Any, threading.Lock] = {}
        self._lock = threading.Lock()

    def _evict_locked(self, now: float) -> None:
        """Evict expired entries first, then oldest entries until within ``_max_keys``."""
        limit = self._max_keys
        if len(self._d) > limit:
            expired = [
                k for k, entry in self._d.items()
                if (now - entry[0]) >= entry[1]
            ]
            for k in expired:
                self._d.pop(k, None)
        if len(self._d) > limit:
            overflow = len(self._d) - limit
            oldest = sorted(self._d.items(), key=lambda kv: kv[1][0])[:overflow]
            for k, _ in oldest:
                self._d.pop(k, None)
        if len(self._key_locks) > limit:
            for k in list(self._key_locks):
                if k not in self._d and not self._key_locks[k].locked():
                    self._key_locks.pop(k, None)

    def _lock_for(self, key: Any) -> threading.Lock:
        with self._lock:
            lk = self._key_locks.get(key)
            if lk is None:
                if len(self._key_locks) >= self._max_keys:
                    for k in list(self._key_locks):
                        if k not in self._d and not self._key_locks[k].locked():
                            self._key_locks.pop(k, None)
                lk = threading.Lock()
                self._key_locks[key] = lk
            return lk

    @staticmethod
    def _is_failed(value: Any) -> bool:
        if not isinstance(value, dict):
            return False
        if value.get("ok") is False or value.get("exec_ok") is False:
            return True
        sources = value.get("sources")
        if isinstance(sources, list) and any(
            isinstance(s, dict) and s.get("ok") is False for s in sources
        ):
            return True
        return False

    def get(self, key: Any, ttl: float, producer: Callable[[], Any]) -> Any:
        ttl_f = max(0.0, float(ttl))
        now = time.monotonic()
        with self._lock:
            hit = self._d.get(key)
            if hit is not None and (now - hit[0]) < ttl_f:
                return hit[2]
        with self._lock_for(key):
            now = time.monotonic()
            with self._lock:
                hit = self._d.get(key)
                if hit is not None and (now - hit[0]) < ttl_f:
                    return hit[2]
            value = producer()
            if self._is_failed(value):
                return value
            done_at = time.monotonic()
            with self._lock:
                self._d[key] = (done_at, ttl_f, value)
                self._evict_locked(done_at)
            return value

    def drop(self, key: Any) -> None:
        with self._lock:
            self._d.pop(key, None)
            prefix = f"{key}:"
            for k in [k for k in self._d if isinstance(k, str) and k.startswith(prefix)]:
                self._d.pop(k, None)
            self._evict_locked(time.monotonic())

    def clear(self) -> None:
        with self._lock:
            self._d.clear()
            for k in list(self._key_locks):
                if not self._key_locks[k].locked():
                    self._key_locks.pop(k, None)


__all__ = ["TTLCache"]
