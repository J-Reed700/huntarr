"""Durable SQLite repository for the ``jobs`` table and finalization outbox.

Layer 2 — owns all raw ``jobs`` SQL (queue admission, HoL-free FIFO claiming,
lifecycle state transitions, outbox finalizer bookkeeping, and history pruning).
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from music_scout.infra.db import open_music_scout_db

_STARTING_LEASE_S = 120
_MARK_DONE_SQL = (
    "UPDATE jobs SET finalize_state='done', finalize_error=''"
    " WHERE id=? AND finalize_attempts=? AND finalize_state='pending'"
)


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


class JobsRepo:
    """All ``jobs`` table persistence, atomic queue transitions, and outbox SQL."""

    def __init__(
        self,
        db_path: Path,
        *,
        conn_fn: Callable[[Path], sqlite3.Connection] | None = None,
    ) -> None:
        self._db = db_path
        self._conn_fn = conn_fn

    def conn(self) -> sqlite3.Connection:
        if self._conn_fn is not None:
            return self._conn_fn(self._db)
        return open_music_scout_db(self._db, timeout=15.0)

    # ---- connection-level helpers -------------------------------------------

    @staticmethod
    def _update_if_any(
        c: sqlite3.Connection,
        assign: str,
        assign_args: tuple[Any, ...],
        where: str,
        where_args: tuple[Any, ...],
    ) -> None:
        """UPDATE only when a row matches so idle ticks avoid write locks."""
        if c.execute(f"SELECT EXISTS(SELECT 1 FROM jobs WHERE {where})", where_args).fetchone()[0]:
            c.execute(f"UPDATE jobs SET {assign} WHERE {where}", (*assign_args, *where_args))
            c.commit()

    @staticmethod
    def active_rows(
        c: sqlite3.Connection, now: int, finished: frozenset[str] = frozenset()
    ) -> list[sqlite3.Row]:
        rows = c.execute(
            "SELECT * FROM jobs"
            " WHERE status='running' OR (status='starting' AND started_ts >= ?)",
            (now - _STARTING_LEASE_S,),
        ).fetchall()
        if not finished:
            return list(rows)
        return [r for r in rows if r["id"] not in finished]

    @staticmethod
    def queued_rows(c: sqlite3.Connection) -> list[sqlite3.Row]:
        return list(
            c.execute(
                "SELECT * FROM jobs WHERE status='queued'"
                " ORDER BY queue_seq ASC, rowid ASC"
            ).fetchall()
        )

    @staticmethod
    def queue_positions_on(c: sqlite3.Connection) -> dict[str, int]:
        rows = c.execute(
            "SELECT id FROM jobs WHERE status='queued' ORDER BY queue_seq ASC, rowid ASC"
        ).fetchall()
        return {str(r["id"]): idx for idx, r in enumerate(rows, 1)}

    @staticmethod
    def queue_position_for_on(c: sqlite3.Connection, job_id: str) -> int | None:
        row = c.execute(
            "SELECT status, queue_seq, rowid FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        if row is None or row["status"] != "queued":
            return None
        ahead = c.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='queued'"
            " AND (queue_seq < ? OR (queue_seq = ? AND rowid < ?))",
            (row["queue_seq"], row["queue_seq"], row["rowid"]),
        ).fetchone()[0]
        return int(ahead) + 1

    @staticmethod
    def prune_history_on(c: sqlite3.Connection, keep_rows: int) -> None:
        c.execute(
            "DELETE FROM jobs WHERE id IN (SELECT id FROM jobs"
            " WHERE status NOT IN ('running', 'starting', 'queued')"
            " AND finalize_state!='pending'"
            " ORDER BY COALESCE(NULLIF(started_ts, 0), queued_ts) DESC"
            " LIMIT -1 OFFSET ?)",
            (keep_rows,),
        )

    @staticmethod
    def _insert_row(
        c: sqlite3.Connection,
        rec: Mapping[str, Any],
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

    # ---- read queries -------------------------------------------------------

    def get_row(self, job_id: str) -> tuple[sqlite3.Row, int | None] | None:
        c = self.conn()
        try:
            r = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if r is None:
                return None
            pos = self.queue_position_for_on(c, job_id) if r["status"] == "queued" else None
            return r, pos
        finally:
            c.close()

    def list_rows(
        self,
        *,
        limit: int = 60,
        kind: str = "",
        status: str = "",
        offset: int = 0,
    ) -> tuple[list[sqlite3.Row], dict[str, int]]:
        where: list[str] = []
        args: list[str | int] = []
        if kind:
            where.append("kind=?")
            args.append(kind)
        if status == "running":
            where.append("status='running'")
        elif status == "finished":
            where.append("status NOT IN ('running', 'starting', 'queued')")
        elif status:
            where.append("status=?")
            args.append(status)
        sql = "SELECT * FROM jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        order = (
            "queue_seq ASC, rowid ASC"
            if status == "queued"
            else "COALESCE(NULLIF(started_ts, 0), queued_ts) DESC, rowid DESC"
        )
        sql += f" ORDER BY {order} LIMIT ? OFFSET ?"
        args += [limit, offset]
        c = self.conn()
        try:
            rows = list(c.execute(sql, args).fetchall())
            pos_map = (
                self.queue_positions_on(c)
                if any(r["status"] == "queued" for r in rows)
                else {}
            )
            return rows, pos_map
        finally:
            c.close()

    def running_rows(self) -> list[sqlite3.Row]:
        c = self.conn()
        try:
            return list(c.execute("SELECT * FROM jobs WHERE status='running'").fetchall())
        finally:
            c.close()

    def running_since(self, started_after: int) -> list[sqlite3.Row]:
        c = self.conn()
        try:
            return list(
                c.execute(
                    "SELECT * FROM jobs WHERE status='running' AND started_ts >= ?",
                    (started_after,),
                ).fetchall()
            )
        finally:
            c.close()

    def has_queued(self) -> bool:
        c = self.conn()
        try:
            return bool(c.execute("SELECT EXISTS(SELECT 1 FROM jobs WHERE status='queued')").fetchone()[0])
        finally:
            c.close()

    def count_queued(self) -> int:
        c = self.conn()
        try:
            return int(c.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0])
        finally:
            c.close()

    def list_queued(self) -> list[sqlite3.Row]:
        c = self.conn()
        try:
            return self.queued_rows(c)
        finally:
            c.close()

    def has_queued_exclusive(self, excl_key: str) -> bool:
        return any(exclusive_key(r) == excl_key for r in self.list_queued())

    # ---- lifecycle & queue mutations ---------------------------------------

    def fail_stale_starting(self, now: int, cutoff_ts: int) -> None:
        c = self.conn()
        try:
            self._update_if_any(
                c,
                "status='failed', exit_code=1, finished_ts=?, env='{}'",
                (now,),
                "status='starting' AND started_ts < ?",
                (cutoff_ts,),
            )
        finally:
            c.close()

    def settle_running(
        self, job_id: str, status: str, code: int | None, finished_ts: int
    ) -> None:
        c = self.conn()
        try:
            c.execute(
                "UPDATE jobs SET status=?, exit_code=?, finished_ts=?"
                " WHERE id=? AND status='running'",
                (status, code, finished_ts, job_id),
            )
            c.commit()
        finally:
            c.close()

    def activate_reservation(
        self,
        job_id: str,
        *,
        exec_id: str | None = None,
        pid: int | None = None,
        pid_identity: str | None = None,
        keep_rows: int = 400,
    ) -> sqlite3.Row:
        c = self.conn()
        try:
            c.execute(
                "UPDATE jobs SET status='running', exec_id=COALESCE(?, exec_id),"
                " pid=COALESCE(?, pid), pid_identity=COALESCE(?, pid_identity),"
                " env='{}' WHERE id=?",
                (exec_id, pid, pid_identity, job_id),
            )
            self.prune_history_on(c, keep_rows)
            c.commit()
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        finally:
            c.close()
        if row is None:
            raise RuntimeError(f"job {job_id} lost its row as it started")
        return row

    def release_reservation(self, job_id: str) -> None:
        c = self.conn()
        try:
            c.execute("DELETE FROM jobs WHERE id=? AND status='starting'", (job_id,))
            c.commit()
        finally:
            c.close()

    def try_reserve_or_enqueue(
        self,
        policy: Any,
        rec: Mapping[str, Any],
        runner: str,
        excl_key: str | None,
        env: Mapping[str, str] | None,
        *,
        allow_queue: bool,
        finished: frozenset[str],
        probed: bool,
        now: int,
    ) -> tuple[bool, bool, str | None, list[sqlite3.Row]]:
        c = self.conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            active = self.active_rows(c, now, finished)
            queued = self.queued_rows(c)
            adm = policy.can_admit(runner, excl_key, active)
            waiter = adm.admitted and policy.has_queued_waiter(runner, excl_key, active, queued)
            if adm.admitted and not waiter:
                self._insert_row(
                    c, rec, status="starting", started_ts=rec["started_ts"],
                    queued_ts=0, queue_seq=0, env_json="{}",
                )
                c.commit()
                return True, False, None, []

            if not probed and not waiter and adm.blocker_ids:
                blocker_set = set(adm.blocker_ids)
                blockers = [r for r in active if str(r["id"]) in blocker_set]
                c.rollback()
                return False, False, adm.reason, blockers

            if not allow_queue:
                why = adm.reason or (
                    f"already queued ahead for {excl_key}"
                    if excl_key
                    else f"{runner} queue already waiting"
                )
                c.rollback()
                return False, False, why, []

            if len(queued) >= policy.max_queued:
                c.rollback()
                return (
                    False,
                    False,
                    f"job queue is full ({policy.max_queued} queued) — wait for jobs to finish",
                    [],
                )

            next_seq = int(c.execute("SELECT COALESCE(MAX(queue_seq), 0) FROM jobs").fetchone()[0]) + 1
            q_ts = int(rec.get("queued_ts") or now)
            self._insert_row(
                c, rec, status="queued", started_ts=0, queued_ts=q_ts,
                queue_seq=next_seq, env_json=json.dumps(dict(env) if env else {}),
            )
            c.commit()
            return True, True, None, []
        except Exception:
            with suppress(sqlite3.Error):
                c.rollback()
            raise
        finally:
            c.close()

    def try_claim_next(
        self,
        policy: Any,
        *,
        finished: frozenset[str],
        now: int,
    ) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
        c = self.conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            queued = self.queued_rows(c)
            if not queued:
                c.rollback()
                return None, []
            active = self.active_rows(c, now, finished)
            cand = policy.select_next_eligible(queued, active)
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

    def cancel_queued(self, job_id: str, *, now: int) -> bool:
        c = self.conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute(
                "UPDATE jobs SET status='cancelled', finished_ts=?, env='{}'"
                " WHERE id=? AND status='queued'",
                (now, job_id),
            )
            c.commit()
            return cur.rowcount == 1
        except Exception:
            with suppress(sqlite3.Error):
                c.rollback()
            raise
        finally:
            c.close()

    def fail_starting(self, job_id: str, *, now: int, error: str = "") -> None:
        c = self.conn()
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
                    (now, json.dumps(meta), job_id),
                )
            else:
                c.execute(
                    "UPDATE jobs SET status='failed', exit_code=1, finished_ts=?, env='{}'"
                    " WHERE id=? AND status='starting'",
                    (now, job_id),
                )
            c.commit()
        except Exception:
            with suppress(sqlite3.Error):
                c.rollback()
            raise
        finally:
            c.close()

    # ---- outbox finalizer bookkeeping --------------------------------------

    def mark_non_hook_finalizations_done(self, hook_kinds: Sequence[str]) -> None:
        kinds = sorted(hook_kinds)
        qmarks = ",".join("?" * len(kinds))
        c = self.conn()
        try:
            if kinds:
                self._update_if_any(
                    c,
                    "finalize_state='done'",
                    (),
                    "finalize_state='pending' AND status NOT IN ('starting', 'running', 'queued')"
                    f" AND kind NOT IN ({qmarks})",
                    tuple(kinds),
                )
            else:
                self._update_if_any(
                    c,
                    "finalize_state='done'",
                    (),
                    "finalize_state='pending' AND status NOT IN ('starting', 'running', 'queued')",
                    (),
                )
        finally:
            c.close()

    def due_finalizations(self, hook_kinds: Sequence[str], now: int) -> list[sqlite3.Row]:
        kinds = sorted(hook_kinds)
        if not kinds:
            return []
        qmarks = ",".join("?" * len(kinds))
        c = self.conn()
        try:
            return list(
                c.execute(
                    "SELECT * FROM jobs WHERE finalize_state='pending'"
                    " AND status NOT IN ('starting', 'running', 'queued') AND finalize_next_ts <= ?"
                    f" AND kind IN ({qmarks}) ORDER BY started_ts",
                    (now, *kinds),
                ).fetchall()
            )
        finally:
            c.close()

    def get_finalization_row(self, job_id: str) -> sqlite3.Row | None:
        c = self.conn()
        try:
            return c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        finally:
            c.close()

    def mark_single_non_hook_done(self, job_id: str) -> None:
        c = self.conn()
        try:
            self._update_if_any(
                c,
                "finalize_state='done'",
                (),
                "id=? AND finalize_state='pending'",
                (job_id,),
            )
        finally:
            c.close()

    def give_up_finalization(self, job_id: str, prior_attempt: int, error: str) -> None:
        c = self.conn()
        try:
            c.execute(
                "UPDATE jobs SET finalize_state='failed', finalize_error=?"
                " WHERE id=? AND finalize_state='pending' AND finalize_attempts=?",
                (error, job_id, prior_attempt),
            )
            c.commit()
        finally:
            c.close()

    def claim_finalization(self, job_id: str, attempt: int, next_ts: int) -> bool:
        c = self.conn()
        try:
            cur = c.execute(
                "UPDATE jobs SET finalize_attempts=?, finalize_next_ts=?"
                " WHERE id=? AND finalize_state='pending' AND finalize_attempts=?",
                (attempt, next_ts, job_id, attempt - 1),
            )
            c.commit()
            return cur.rowcount == 1
        finally:
            c.close()

    def finish_finalization(
        self, job_id: str, attempt: int, state: str, error: str = ""
    ) -> None:
        c = self.conn()
        try:
            if state == "done":
                c.execute(_MARK_DONE_SQL, (job_id, attempt))
            else:
                c.execute(
                    "UPDATE jobs SET finalize_state=?, finalize_error=?"
                    " WHERE id=? AND finalize_attempts=? AND finalize_state='pending'",
                    (state, error, job_id, attempt),
                )
            c.commit()
        finally:
            c.close()

    @staticmethod
    def mark_finalization_done_in_tx(db_conn: Any, job_id: str, attempt: int) -> bool:
        """Mark the claimed finalization attempt done within an open transaction."""
        cur = db_conn.execute(_MARK_DONE_SQL, (job_id, attempt))
        return cur.rowcount == 1


__all__ = ["JobsRepo", "exclusive_key", "parse_env"]
