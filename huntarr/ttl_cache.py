"""Bounded, thread-safe single-flight TTL cache.

Layer 1 — stdlib only. Prevents thundering herds on slow storage/Docker queries,
never caches failed or untrusted payloads, supports stale-while-revalidate and
non-blocking/timed async waits, and bounds cached entries and per-key locks to
``max_keys`` so memory stays strictly O(max_keys).
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any


class _InFlight:
    """Coordination handle shared by all threads coalesced onto one producer run."""

    __slots__ = ("error", "event", "value")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class TTLCache:
    """Thread-safe single-flight TTL cache with bounded eviction and SWR."""

    _MAX_KEYS = 200

    def __init__(self, max_keys: int | None = None) -> None:
        self._max_keys = max(1, int(max_keys if max_keys is not None else self._MAX_KEYS))
        # key -> (stored_monotonic, ttl_seconds, value)
        self._d: dict[Any, tuple[float, float, Any]] = {}
        self._key_locks: dict[Any, threading.Lock] = {}
        self._inflight: dict[Any, _InFlight] = {}
        self._refreshing: set[Any] = set()
        self._epoch: int = 0
        self._key_epoch: dict[Any, int] = {}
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
                if k not in self._d and k not in self._inflight and not self._key_locks[k].locked():
                    self._key_locks.pop(k, None)
        if len(self._key_epoch) > limit * 2:
            for k in list(self._key_epoch):
                if k not in self._d and k not in self._inflight:
                    self._key_epoch.pop(k, None)

    def _lock_for(self, key: Any) -> threading.Lock:
        with self._lock:
            lk = self._key_locks.get(key)
            if lk is None:
                if len(self._key_locks) >= self._max_keys:
                    for k in list(self._key_locks):
                        if k not in self._d and k not in self._inflight and not self._key_locks[k].locked():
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
        if value.get("trusted") is False:
            return True
        sources = value.get("sources")
        return isinstance(sources, list) and any(
            isinstance(s, dict) and s.get("ok") is False for s in sources
        )

    def _lookup_locked(
        self,
        key: Any,
        ttl_f: float,
        stale_f: float,
        now: float,
    ) -> tuple[str, Any]:
        """Return ``('fresh'|'stale'|'miss', value)`` under ``self._lock``."""
        hit = self._d.get(key)
        if hit is None:
            return "miss", None
        age = now - hit[0]
        if age < min(ttl_f, float(hit[1])):
            return "fresh", hit[2]
        if stale_f > 0.0 and age < stale_f:
            return "stale", hit[2]
        return "miss", None

    def _run_flight(
        self,
        key: Any,
        ttl_f: float,
        producer: Callable[[], Any],
        flight: _InFlight,
        *,
        ttl_for_value: Callable[[Any], float] | None = None,
        mark_refreshing: bool = False,
        start_epoch: int = 0,
        start_key_epoch: int = 0,
    ) -> None:
        try:
            with self._lock_for(key):
                value = producer()
            flight.value = value
            if not self._is_failed(value):
                eff_ttl = ttl_f
                if ttl_for_value is not None:
                    eff_ttl = max(0.0, float(ttl_for_value(value)))
                done_at = time.monotonic()
                with self._lock:
                    if self._epoch == start_epoch and self._key_epoch.get(key, 0) == start_key_epoch:
                        self._d[key] = (done_at, eff_ttl, value)
                        self._evict_locked(done_at)
        except BaseException as exc:  # noqa: BLE001
            flight.error = exc
        finally:
            with self._lock:
                if self._inflight.get(key) is flight:
                    self._inflight.pop(key, None)
                if mark_refreshing:
                    self._refreshing.discard(key)
            flight.event.set()

    def _spawn_flight_locked(
        self,
        key: Any,
        ttl_f: float,
        producer: Callable[[], Any],
        *,
        ttl_for_value: Callable[[Any], float] | None = None,
        refresh_name: str | None = None,
        mark_refreshing: bool = False,
    ) -> _InFlight:
        flight = _InFlight()
        self._inflight[key] = flight
        if mark_refreshing:
            self._refreshing.add(key)
        start_epoch = self._epoch
        start_key_epoch = self._key_epoch.get(key, 0)
        t = threading.Thread(
            target=self._run_flight,
            args=(key, ttl_f, producer, flight),
            kwargs={
                "ttl_for_value": ttl_for_value,
                "mark_refreshing": mark_refreshing,
                "start_epoch": start_epoch,
                "start_key_epoch": start_key_epoch,
            },
            daemon=True,
            name=refresh_name or f"ttlcache-refresh:{key}",
        )
        t.start()
        return flight

    def _try_cached_locked(
        self,
        key: Any,
        ttl_f: float,
        stale_f: float,
        producer: Callable[[], Any],
        *,
        refresh_producer: Callable[[], Any] | None,
        ttl_for_value: Callable[[Any], float] | None,
        refresh_name: str | None,
        now: float,
    ) -> tuple[bool, Any]:
        """Return ``(hit, value)`` under ``self._lock``; spawns SWR on stale hits."""
        state, cached = self._lookup_locked(key, ttl_f, stale_f, now)
        if state == "fresh":
            return True, cached
        if state == "stale":
            if key not in self._refreshing and key not in self._inflight:
                self._spawn_flight_locked(
                    key,
                    ttl_f,
                    refresh_producer or producer,
                    ttl_for_value=ttl_for_value,
                    refresh_name=refresh_name,
                    mark_refreshing=True,
                )
            return True, cached
        return False, None

    def get(
        self,
        key: Any,
        ttl: float,
        producer: Callable[[], Any],
        *,
        stale_ttl: float = 0.0,
        force: bool = False,
        refresh_producer: Callable[[], Any] | None = None,
        ttl_for_value: Callable[[Any], float] | None = None,
        refresh_name: str | None = None,
    ) -> Any:
        ttl_f = max(0.0, float(ttl))
        stale_f = max(0.0, float(stale_ttl))
        flight: _InFlight | None = None
        is_leader = False
        start_epoch = 0
        start_key_epoch = 0
        with self._lock:
            now = time.monotonic()
            if force:
                self._d.pop(key, None)
            else:
                hit, cached = self._try_cached_locked(
                    key,
                    ttl_f,
                    stale_f,
                    producer,
                    refresh_producer=refresh_producer,
                    ttl_for_value=ttl_for_value,
                    refresh_name=refresh_name,
                    now=now,
                )
                if hit:
                    return cached
                flight = self._inflight.get(key)
            if flight is None:
                flight = _InFlight()
                self._inflight[key] = flight
                is_leader = True
                start_epoch = self._epoch
                start_key_epoch = self._key_epoch.get(key, 0)

        if is_leader:
            self._run_flight(
                key,
                ttl_f,
                producer,
                flight,
                ttl_for_value=ttl_for_value,
                mark_refreshing=False,
                start_epoch=start_epoch,
                start_key_epoch=start_key_epoch,
            )
        else:
            flight.event.wait()

        if flight.error is not None:
            raise flight.error
        return flight.value

    def get_or_start_async(
        self,
        key: Any,
        ttl: float,
        producer: Callable[[], Any],
        *,
        wait_s: float = 0.0,
        stale_ttl: float = 0.0,
        force: bool = False,
        refresh_producer: Callable[[], Any] | None = None,
        ttl_for_value: Callable[[Any], float] | None = None,
        refresh_name: str | None = None,
    ) -> tuple[bool, Any]:
        """Return ``(True, value)`` if ready within ``wait_s`` else ``(False, None)``.

        When a cache miss starts or joins a producer, the producer executes in a
        daemon thread so callers with a short ``wait_s`` do not block indefinitely
        while still coalescing concurrent callers onto one flight.
        """
        ttl_f = max(0.0, float(ttl))
        stale_f = max(0.0, float(stale_ttl))
        with self._lock:
            now = time.monotonic()
            if force:
                self._d.pop(key, None)
                flight = None
            else:
                hit, cached = self._try_cached_locked(
                    key,
                    ttl_f,
                    stale_f,
                    producer,
                    refresh_producer=refresh_producer,
                    ttl_for_value=ttl_for_value,
                    refresh_name=refresh_name,
                    now=now,
                )
                if hit:
                    return True, cached
                flight = self._inflight.get(key)

            if flight is None:
                flight = self._spawn_flight_locked(
                    key,
                    ttl_f,
                    producer,
                    ttl_for_value=ttl_for_value,
                    refresh_name=refresh_name,
                    mark_refreshing=False,
                )

        if wait_s > 0.0:
            finished = flight.event.wait(timeout=wait_s)
        else:
            finished = flight.event.is_set()
        if not finished:
            return False, None
        if flight.error is not None:
            raise flight.error
        return True, flight.value

    def start_refresh(
        self,
        key: Any,
        ttl: float,
        producer: Callable[[], Any],
        *,
        ttl_for_value: Callable[[Any], float] | None = None,
        refresh_name: str | None = None,
    ) -> bool:
        """Start one deduplicated background refresh for ``key`` if idle."""
        ttl_f = max(0.0, float(ttl))
        with self._lock:
            if key in self._refreshing or key in self._inflight:
                return False
            self._spawn_flight_locked(
                key,
                ttl_f,
                producer,
                ttl_for_value=ttl_for_value,
                refresh_name=refresh_name,
                mark_refreshing=True,
            )
            return True

    def set(self, key: Any, value: Any, ttl: float) -> None:
        if self._is_failed(value):
            return
        ttl_f = max(0.0, float(ttl))
        now = time.monotonic()
        with self._lock:
            self._d[key] = (now, ttl_f, value)
            self._evict_locked(now)

    def drop(self, key: Any) -> None:
        with self._lock:
            self._d.pop(key, None)
            self._key_epoch[key] = self._key_epoch.get(key, 0) + 1
            prefix = f"{key}:"
            for k in [k for k in self._d if isinstance(k, str) and k.startswith(prefix)]:
                self._d.pop(k, None)
                self._key_epoch[k] = self._key_epoch.get(k, 0) + 1
            self._evict_locked(time.monotonic())

    def invalidate(self, key: Any) -> None:
        self.drop(key)

    def clear(self) -> None:
        with self._lock:
            self._epoch += 1
            self._d.clear()
            self._key_epoch.clear()
            for k in list(self._key_locks):
                if k not in self._inflight and not self._key_locks[k].locked():
                    self._key_locks.pop(k, None)


__all__ = ["TTLCache"]
