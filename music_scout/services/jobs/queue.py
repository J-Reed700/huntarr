"""Durable SQLite FIFO job queue and pure HoL-free concurrency policy.

Layer 4 — delegates all SQLite persistence to ``music_scout.repos.jobs.JobsRepo``
while keeping HoL-free FIFO admission policy and dispatcher wakeup here.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from music_scout.data.repos.jobs import JobsRepo, exclusive_key, parse_env

DEFAULT_MAX_CONCURRENT: Mapping[str, int] = MappingProxyType({"beets": 3, "local": 2})
DEFAULT_MAX_QUEUED = 50

WakeFn = Callable[[], None]
LiveFilterFn = Callable[[Sequence[sqlite3.Row]], frozenset[str]]

_WAKE_LOCK = threading.Lock()
_WAKE_FN: WakeFn | None = None


def register_wake(fn: WakeFn | None) -> None:
    """Register (or clear) the scheduler's in-process housekeeper wake callback."""
    global _WAKE_FN
    with _WAKE_LOCK:
        _WAKE_FN = fn


def wake_dispatcher() -> None:
    """Promptly nudge the housekeeper/dispatcher if registered."""
    with _WAKE_LOCK:
        fn = _WAKE_FN
    if fn is not None:
        with suppress(RuntimeError):
            fn()


@dataclass(frozen=True)
class AdmissionResult:
    """Pure decision from ``ConcurrencyPolicy.can_admit``."""

    admitted: bool
    reason: str = ""
    blocker_ids: tuple[str, ...] = ()
    capacity_blocked: bool = False


@dataclass(frozen=True)
class ReserveResult:
    """Result of ``JobQueue.reserve_or_enqueue``."""

    ok: bool
    queued: bool = False
    error: str | None = None
    row: dict[str, Any] | None = None


@dataclass(frozen=True)
class ConcurrencyPolicy:
    """Pure, stateless concurrency and HoL-free FIFO queue selection policy."""

    max_concurrent: Mapping[str, int] = field(default_factory=lambda: DEFAULT_MAX_CONCURRENT)
    max_queued: int = DEFAULT_MAX_QUEUED

    def can_admit(
        self,
        runner: str,
        excl_key: str | None,
        active_rows: Sequence[Mapping[str, Any] | sqlite3.Row],
    ) -> AdmissionResult:
        limit = self.max_concurrent.get(runner)
        if limit is None:
            return AdmissionResult(False, f"unknown runner {runner!r}")
        same_runner = [r for r in active_rows if r["runner"] == runner]
        rivals = [r for r in active_rows if excl_key and exclusive_key(r) == excl_key]
        if len(same_runner) >= limit:
            blockers = tuple(dict.fromkeys(str(r["id"]) for r in (*same_runner, *rivals)))
            return AdmissionResult(
                False,
                f"{limit} {runner} jobs already running — wait for one to finish",
                blocker_ids=blockers,
                capacity_blocked=True,
            )
        if rivals:
            first = rivals[0]
            blockers = tuple(dict.fromkeys(str(r["id"]) for r in (*same_runner, *rivals)))
            return AdmissionResult(
                False,
                f"already running: {first['title']} ({first['id']})",
                blocker_ids=blockers,
                capacity_blocked=False,
            )
        return AdmissionResult(True)

    def has_queued_waiter(
        self,
        runner: str,
        excl_key: str | None,
        active_rows: Sequence[Mapping[str, Any] | sqlite3.Row],
        queued_rows: Sequence[Mapping[str, Any] | sqlite3.Row],
    ) -> bool:
        """True if an already-queued job owns this lane or freed runner slot."""
        if not queued_rows:
            return False
        if excl_key and any(exclusive_key(q) == excl_key for q in queued_rows):
            return True
        active_keys = {k for r in active_rows if (k := exclusive_key(r)) is not None}
        return any(
            q["runner"] == runner
            and (qk := exclusive_key(q)) not in active_keys
            and not (qk and qk == excl_key)
            for q in queued_rows
        )

    def select_next_eligible(
        self,
        queued_rows: Sequence[Mapping[str, Any] | sqlite3.Row],
        active_rows: Sequence[Mapping[str, Any] | sqlite3.Row],
    ) -> Any | None:
        """Pick the oldest eligible queued row without Head-of-Line blocking."""
        blocked_keys: set[str] = set()
        blocked_runners: set[str] = set()
        for cand in queued_rows:
            runner = str(cand["runner"])
            k = exclusive_key(cand)
            if k and k in blocked_keys:
                continue
            if runner in blocked_runners:
                if k:
                    blocked_keys.add(k)
                continue
            res = self.can_admit(runner, k, active_rows)
            if res.admitted:
                return cand
            if k:
                blocked_keys.add(k)
            if res.capacity_blocked:
                blocked_runners.add(runner)
        return None


def queue_positions(conn: sqlite3.Connection) -> dict[str, int]:
    """Return 1-based FIFO positions for all currently queued jobs."""
    return JobsRepo.queue_positions_on(conn)


def queue_position_for(conn: sqlite3.Connection, job_id: str) -> int | None:
    """Return the 1-based FIFO position of *job_id* if queued, else None."""
    return JobsRepo.queue_position_for_on(conn, job_id)


class JobQueue:
    """Durable SQLite persistence and atomic FIFO reservation for ``jobs``."""

    def __init__(
        self,
        db_path: Path,
        *,
        policy: ConcurrencyPolicy | None = None,
        lock: threading.Lock | None = None,
        conn_fn: Callable[[Path], sqlite3.Connection] | None = None,
        repo: JobsRepo | None = None,
    ) -> None:
        self._db = db_path
        self.policy = policy or ConcurrencyPolicy()
        self._lock = lock or threading.Lock()
        self._repo = repo if repo is not None else JobsRepo(db_path, conn_fn=conn_fn)

    def has_queued(self) -> bool:
        return self._repo.has_queued()

    def count_queued(self) -> int:
        return self._repo.count_queued()

    def list_queued(self) -> list[sqlite3.Row]:
        return self._repo.list_queued()

    def has_queued_exclusive(self, excl_key: str) -> bool:
        return self._repo.has_queued_exclusive(excl_key)

    def reserve_or_enqueue(
        self,
        rec: dict[str, Any],
        runner: str,
        excl_key: str | None,
        *,
        env: Mapping[str, str] | None = None,
        allow_queue: bool = True,
        live_filter: LiveFilterFn | None = None,
        now: int | None = None,
    ) -> ReserveResult:
        """Reserve an immediate ``starting`` slot or atomically enqueue FIFO."""
        ts = int(time.time()) if now is None else now
        with self._lock:
            ok, queued, err, blockers = self._repo.try_reserve_or_enqueue(
                self.policy, rec, runner, excl_key, env,
                allow_queue=allow_queue, finished=frozenset(),
                probed=live_filter is None, now=ts,
            )
        res = ReserveResult(ok=ok, queued=queued, error=err)
        if ok or not blockers or live_filter is None:
            return res
        finished = live_filter(blockers)
        if not finished and not allow_queue:
            return res
        with self._lock:
            ok2, queued2, err2, _ = self._repo.try_reserve_or_enqueue(
                self.policy, rec, runner, excl_key, env,
                allow_queue=allow_queue, finished=finished,
                probed=True, now=ts,
            )
        return ReserveResult(ok=ok2, queued=queued2, error=err2)

    def claim_next_eligible(
        self,
        *,
        live_filter: LiveFilterFn | None = None,
        now: int | None = None,
    ) -> tuple[sqlite3.Row, dict[str, str]] | None:
        """Atomically claim the next HoL-free FIFO queued job into ``starting``."""
        if not self.has_queued():
            return None
        ts = int(time.time()) if now is None else now
        with self._lock:
            row, active = self._repo.try_claim_next(
                self.policy, finished=frozenset(), now=ts
            )
        if row is not None:
            return row, parse_env(row["env"])
        if not active or live_filter is None:
            return None
        finished = live_filter(active)
        if not finished:
            return None
        with self._lock:
            row2, _ = self._repo.try_claim_next(self.policy, finished=finished, now=ts)
        if row2 is None:
            return None
        return row2, parse_env(row2["env"])

    def cancel_queued(self, job_id: str, *, now: int | None = None) -> bool:
        """Atomically transition a ``queued`` job to ``cancelled``."""
        ts = int(time.time()) if now is None else now
        with self._lock:
            return self._repo.cancel_queued(job_id, now=ts)

    def fail_starting(self, job_id: str, *, now: int | None = None, error: str = "") -> None:
        """Mark a claimed ``starting`` job failed when launch fails."""
        ts = int(time.time()) if now is None else now
        self._repo.fail_starting(job_id, now=ts, error=error)


__all__ = [
    "DEFAULT_MAX_CONCURRENT",
    "DEFAULT_MAX_QUEUED",
    "AdmissionResult",
    "ConcurrencyPolicy",
    "JobQueue",
    "ReserveResult",
    "exclusive_key",
    "parse_env",
    "queue_position_for",
    "queue_positions",
    "register_wake",
    "wake_dispatcher",
]
