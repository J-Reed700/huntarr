"""Durable SQLite FIFO job queue and pure HoL-free concurrency policy.

Layer 4 — separates queue admission, FIFO lane ordering, and atomic state
transitions from process/Docker spawning in ``huntarr.jobs``.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from huntarr import db as huntarr_db

DEFAULT_MAX_CONCURRENT: Mapping[str, int] = MappingProxyType({"beets": 3, "local": 2})
DEFAULT_MAX_QUEUED = 50
_STARTING_LEASE_S = 120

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


def exclusive_key(row_or_meta: Mapping[str, Any] | sqlite3.Row) -> str | None:
    """Extract the optional ``meta.exclusive`` lock key from a job row or dict."""
    try:
        raw = row_or_meta["meta"]
    except (KeyError, IndexError, TypeError):
        return None
    if isinstance(raw, Mapping):
        val = raw.get("exclusive")
        return str(val) if val else None
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    val = parsed.get("exclusive") if isinstance(parsed, dict) else None
    return str(val) if val else None


def parse_env(raw: Any) -> dict[str, str]:
    """Parse a persisted job env JSON string or mapping into ``dict[str, str]``."""
    if not raw:
        return {}
    if isinstance(raw, Mapping):
        return {str(k): str(v) for k, v in raw.items()}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    return {}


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

    max_concurrent: Mapping[str, int] = DEFAULT_MAX_CONCURRENT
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
        rivals = [
            r
            for r in active_rows
            if excl_key and exclusive_key(r) == excl_key
        ]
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
        """True if an already-queued job owns this lane or freed runner slot.

        Preserves strict FIFO order within the same exclusive key or when an
        earlier queued job on the same runner is only waiting on a runner slot
        (no exclusive blocker), while allowing disjoint exclusive keys to run
        immediately without Head-of-Line blocking.
        """
        if not queued_rows:
            return False
        if excl_key and any(exclusive_key(q) == excl_key for q in queued_rows):
            return True
        active_keys = {
            k for r in active_rows if (k := exclusive_key(r)) is not None
        }
        return any(
            q["runner"] == runner and (qk := exclusive_key(q)) not in active_keys
            and not (qk and qk == excl_key)
            for q in queued_rows
        )

    def select_next_eligible(
        self,
        queued_rows: Sequence[Mapping[str, Any] | sqlite3.Row],
        active_rows: Sequence[Mapping[str, Any] | sqlite3.Row],
    ) -> Any | None:
        """Pick the oldest eligible queued row without Head-of-Line blocking.

        Rows sharing an ``exclusive`` key never jump past an earlier blocked
        job with the same key; disjoint keys and runners advance freely.
        """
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


def _active_rows(conn: sqlite3.Connection, now: int, finished: frozenset[str] = frozenset()) -> list[sqlite3.Row]:
    rows = conn.execute(
        "SELECT * FROM jobs"
        " WHERE status='running' OR (status='starting' AND started_ts >= ?)",
        (now - _STARTING_LEASE_S,),
    ).fetchall()
    if not finished:
        return list(rows)
    return [r for r in rows if r["id"] not in finished]


def _queued_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM jobs WHERE status='queued'"
            " ORDER BY queue_seq ASC, rowid ASC"
        ).fetchall()
    )


def queue_positions(conn: sqlite3.Connection) -> dict[str, int]:
    """Return 1-based FIFO positions for all currently queued jobs."""
    rows = conn.execute(
        "SELECT id FROM jobs WHERE status='queued' ORDER BY queue_seq ASC, rowid ASC"
    ).fetchall()
    return {str(r["id"]): idx for idx, r in enumerate(rows, 1)}


def queue_position_for(conn: sqlite3.Connection, job_id: str) -> int | None:
    """Return the 1-based FIFO position of *job_id* if queued, else None."""
    row = conn.execute(
        "SELECT status, queue_seq, rowid FROM jobs WHERE id=?",
        (job_id,),
    ).fetchone()
    if row is None or row["status"] != "queued":
        return None
    ahead = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status='queued'"
        " AND (queue_seq < ? OR (queue_seq = ? AND rowid < ?))",
        (row["queue_seq"], row["queue_seq"], row["rowid"]),
    ).fetchone()[0]
    return int(ahead) + 1


class JobQueue:
    """Durable SQLite persistence and atomic FIFO reservation for ``jobs``."""

    def __init__(
        self,
        db_path: Path,
        *,
        policy: ConcurrencyPolicy | None = None,
        lock: threading.Lock | None = None,
        conn_fn: Callable[[Path], sqlite3.Connection] | None = None,
    ) -> None:
        self._db = db_path
        self.policy = policy or ConcurrencyPolicy()
        self._lock = lock or threading.Lock()
        self._conn_fn = conn_fn

    def _conn(self) -> sqlite3.Connection:
        if self._conn_fn is not None:
            return self._conn_fn(self._db)
        return huntarr_db.open_huntarr_db(self._db, timeout=15.0)

    def has_queued(self) -> bool:
        """Read-only lock-free check whether any ``queued`` row exists."""
        c = self._conn()
        try:
            return bool(c.execute("SELECT EXISTS(SELECT 1 FROM jobs WHERE status='queued')").fetchone()[0])
        finally:
            c.close()

    def count_queued(self) -> int:
        c = self._conn()
        try:
            return int(c.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0])
        finally:
            c.close()

    def list_queued(self) -> list[sqlite3.Row]:
        c = self._conn()
        try:
            return _queued_rows(c)
        finally:
            c.close()

    def has_queued_exclusive(self, excl_key: str) -> bool:
        c = self._conn()
        try:
            return any(exclusive_key(r) == excl_key for r in _queued_rows(c))
        finally:
            c.close()

    def _try_reserve_or_enqueue(
        self,
        rec: dict[str, Any],
        runner: str,
        excl_key: str | None,
        env: Mapping[str, str] | None,
        *,
        allow_queue: bool,
        finished: frozenset[str],
        probed: bool = False,
    ) -> tuple[ReserveResult, list[sqlite3.Row]]:
        now = int(time.time())
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            active = _active_rows(c, now, finished)
            queued = _queued_rows(c)
            adm = self.policy.can_admit(runner, excl_key, active)
            waiter = adm.admitted and self.policy.has_queued_waiter(
                runner, excl_key, active, queued
            )
            if adm.admitted and not waiter:
                self._insert_row(c, rec, status="starting", started_ts=rec["started_ts"],
                                 queued_ts=0, queue_seq=0, env_json="{}")
                c.commit()
                return ReserveResult(ok=True, queued=False), []

            # Probe unfinished vs exited active rows before failing or enqueueing
            if not probed and not waiter and adm.blocker_ids:
                blocker_set = set(adm.blocker_ids)
                blockers = [r for r in active if str(r["id"]) in blocker_set]
                c.rollback()
                return ReserveResult(ok=False, error=adm.reason), blockers

            if not allow_queue:
                why = adm.reason or (
                    f"already queued ahead for {excl_key}"
                    if excl_key
                    else f"{runner} queue already waiting"
                )
                c.rollback()
                return ReserveResult(ok=False, error=why), []

            if len(queued) >= self.policy.max_queued:
                c.rollback()
                return (
                    ReserveResult(
                        ok=False,
                        error=f"job queue is full ({self.policy.max_queued} queued) — wait for jobs to finish",
                    ),
                    [],
                )

            next_seq = int(c.execute("SELECT COALESCE(MAX(queue_seq), 0) FROM jobs").fetchone()[0]) + 1
            q_ts = int(rec.get("queued_ts") or now)
            self._insert_row(
                c, rec, status="queued", started_ts=0, queued_ts=q_ts,
                queue_seq=next_seq, env_json=json.dumps(dict(env) if env else {}),
            )
            c.commit()
            return ReserveResult(ok=True, queued=True), []
        except Exception:
            with suppress(sqlite3.Error):
                c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def _insert_row(
        c: sqlite3.Connection,
        rec: dict[str, Any],
        *,
        status: str,
        started_ts: int,
        queued_ts: int,
        queue_seq: int,
        env_json: str,
    ) -> None:
        c.execute(
            "INSERT INTO jobs (id, kind, title, argv, mode, runner, exec_id,"
            " pid, log, status, exit_code, started_ts, finished_ts, meta,"
            " origin, queued_ts, queue_seq, env)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rec["id"], rec["kind"], rec["title"], json.dumps(rec["argv"]),
                rec["mode"], rec["runner"], rec.get("exec_id"), rec.get("pid"),
                rec["log"], status, None, started_ts, None,
                json.dumps(rec.get("meta") or {}), rec.get("origin", "ui"),
                queued_ts, queue_seq, env_json,
            ),
        )

    def reserve_or_enqueue(
        self,
        rec: dict[str, Any],
        runner: str,
        excl_key: str | None,
        *,
        env: Mapping[str, str] | None = None,
        allow_queue: bool = True,
        live_filter: LiveFilterFn | None = None,
    ) -> ReserveResult:
        """Reserve an immediate ``starting`` slot or atomically enqueue FIFO."""
        with self._lock:
            res, blockers = self._try_reserve_or_enqueue(
                rec, runner, excl_key, env, allow_queue=allow_queue,
                finished=frozenset(), probed=live_filter is None,
            )
        if res.ok or not blockers or live_filter is None:
            return res
        finished = live_filter(blockers)
        if not finished and not allow_queue:
            return res
        with self._lock:
            res2, _ = self._try_reserve_or_enqueue(
                rec, runner, excl_key, env, allow_queue=allow_queue,
                finished=finished, probed=True,
            )
        return res2

    def _try_claim(self, finished: frozenset[str]) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
        now = int(time.time())
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            queued = _queued_rows(c)
            if not queued:
                c.rollback()
                return None, []
            active = _active_rows(c, now, finished)
            cand = self.policy.select_next_eligible(queued, active)
            if cand is None:
                c.rollback()
                return None, [] if finished else list(active)
            cur = c.execute(
                "UPDATE jobs SET status='starting', started_ts=?"
                " WHERE id=? AND status='queued'",
                (now, cand["id"]),
            )
            if cur.rowcount != 1:
                c.rollback()
                return None, []
            row = c.execute("SELECT * FROM jobs WHERE id=?", (cand["id"],)).fetchone()
            c.commit()
            return row, []
        except Exception:
            with suppress(sqlite3.Error):
                c.rollback()
            raise
        finally:
            c.close()

    def claim_next_eligible(
        self, *, live_filter: LiveFilterFn | None = None
    ) -> tuple[sqlite3.Row, dict[str, str]] | None:
        """Atomically claim the next HoL-free FIFO queued job into ``starting``."""
        if not self.has_queued():
            return None
        with self._lock:
            row, active = self._try_claim(frozenset())
        if row is not None:
            return row, parse_env(row["env"])
        if not active or live_filter is None:
            return None
        finished = live_filter(active)
        if not finished:
            return None
        with self._lock:
            row2, _ = self._try_claim(finished)
        if row2 is None:
            return None
        return row2, parse_env(row2["env"])

    def cancel_queued(self, job_id: str, *, now: int | None = None) -> bool:
        """Atomically transition a ``queued`` job to ``cancelled``."""
        ts = int(time.time()) if now is None else now
        with self._lock:
            c = self._conn()
            try:
                c.execute("BEGIN IMMEDIATE")
                cur = c.execute(
                    "UPDATE jobs SET status='cancelled', finished_ts=?, env='{}'"
                    " WHERE id=? AND status='queued'",
                    (ts, job_id),
                )
                c.commit()
                return cur.rowcount == 1
            except Exception:
                with suppress(sqlite3.Error):
                    c.rollback()
                raise
            finally:
                c.close()

    def fail_starting(self, job_id: str, *, now: int | None = None, error: str = "") -> None:
        """Mark a claimed ``starting`` job failed when launch fails."""
        ts = int(time.time()) if now is None else now
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            if error:
                row = c.execute("SELECT meta FROM jobs WHERE id=?", (job_id,)).fetchone()
                try:
                    meta = json.loads((row["meta"] if row else None) or "{}")
                except ValueError:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta["dispatch_error"] = error[:500]
                c.execute(
                    "UPDATE jobs SET status='failed', exit_code=1, finished_ts=?, env='{}', meta=?"
                    " WHERE id=? AND status='starting'",
                    (ts, json.dumps(meta), job_id),
                )
            else:
                c.execute(
                    "UPDATE jobs SET status='failed', exit_code=1, finished_ts=?, env='{}'"
                    " WHERE id=? AND status='starting'",
                    (ts, job_id),
                )
            c.commit()
        except Exception:
            with suppress(sqlite3.Error):
                c.rollback()
            raise
        finally:
            c.close()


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
