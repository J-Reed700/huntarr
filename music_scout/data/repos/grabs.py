"""The grab claim lifecycle: reserving a want for a grab, recording the grab sent,
handing a claim back, and the ``attempts`` history of what was tried.

Layer 2 — operates on ``StateDB``, logs each grab via ``EventsRepo`` and makes a
re-requested want the user's own via ``SourcesRepo``.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from music_scout.data.repos.base import StateDB
from music_scout.data.repos.events import EventsRepo
from music_scout.data.repos.sources import ACTIVE_WANT_SQL, SourcesRepo
from music_scout.data.repos.want_rows import (
    UNCLAIM_SQL,
    check_status,
    hunt_afresh,
    status_in,
)

# A claim still held by the bound username/dir.
_CLAIMED_BY = "status='grabbed' AND grabbed_username IS ? AND grabbed_dir IS ?"
# The want, still under one claim (bind id, username, dir, claimed_ts).
_THAT_CLAIM = f"id=? AND {_CLAIMED_BY} AND grabbed_ts=?"
# A grab recorded under the want's claim (``record_grab`` since it was claimed).
_GRAB_RECORDED = (
    "EXISTS (SELECT 1 FROM attempts a WHERE a.want_id = wants.id"
    " AND a.username = wants.grabbed_username AND a.dir = wants.grabbed_dir"
    " AND a.ts >= wants.grabbed_ts)"
)


class GrabsRepo:
    """Persistence for a want's grab claim (``wants.grabbed_*``) and ``attempts``."""

    def __init__(self, db: StateDB, events: EventsRepo, sources: SourcesRepo) -> None:
        self._db = db
        self._events = events
        self._sources = sources

    def claim_grab(
        self,
        want_id: int,
        username: str,
        dir_: str,
        *,
        from_statuses: Iterable[str] = ("wanted",),
    ) -> bool:
        """Reserve the want for a grab from ``username``/``dir_`` before it is sent:
        compare-and-set ``from_statuses`` → grabbed. False means the want changed
        (dropped, retried, grabbed elsewhere) and the grab must not be sent."""
        where, expected = status_in(from_statuses)
        return self._claim(want_id, username, dir_, where, expected)

    def claim_hunted(self, want_id: int, username: str, dir_: str) -> bool:
        """The hunter's ``claim_grab``: wanted → grabbed only while some source still
        wants the album, so a source turned off during the search stops the grab."""
        return self._claim(want_id, username, dir_, f"status='wanted' AND {ACTIVE_WANT_SQL}", [])

    def _claim(
        self, want_id: int, username: str, dir_: str, where: str, expected: list[str]
    ) -> bool:
        now = int(time.time())
        cur = self._db.execute(
            "UPDATE wants SET status='grabbed',"
            " grabbed_ts=?, grabbed_username=?, grabbed_dir=?, updated_ts=?"
            f" WHERE id=? AND {where}",
            (now, username, dir_, now, want_id, *expected),
        )
        return cur.rowcount > 0

    def record_grab(self, want_id: int, username: str, dir_: str) -> None:
        """Count a grab that was sent: one attempt, one history row, one event."""
        now = int(time.time())
        row = self._db.execute(
            "SELECT artist, album FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        with self._db.transaction():
            self._db.execute(
                "UPDATE wants SET attempts=attempts+1, updated_ts=? WHERE id=?",
                (now, want_id),
            )
            self._db.execute(
                "INSERT INTO attempts (want_id, username, dir, ts) VALUES (?,?,?,?)",
                (want_id, username, dir_, now),
            )
        if row:
            self._events.log_event("grab", row["artist"], row["album"], f"peer {username}")

    def release_grab(
        self,
        want_id: int,
        username: str | None,
        dir_: str | None,
        to_status: str = "wanted",
        *,
        retry_in: int | None = None,
    ) -> bool:
        """End a claim (a grab never sent, or one that failed) only while the want is
        still claimed by that same username/dir; a concurrent drop, retry or newer grab is
        left alone. ``retry_in`` seconds delays the next hunt."""
        now = int(time.time())
        cur = self._db.execute(
            "UPDATE wants SET status=?, updated_ts=?,"
            f" next_attempt_ts=COALESCE(?, next_attempt_ts), {UNCLAIM_SQL}"
            f" WHERE id=? AND {_CLAIMED_BY}",
            (
                check_status(to_status),
                now,
                None if retry_in is None else now + retry_in,
                want_id,
                username,
                dir_,
            ),
        )
        return cur.rowcount > 0

    @contextmanager
    def claim_held(
        self, want_id: int, username: str, dir_: str, *, to_status: str = "wanted"
    ) -> Iterator[None]:
        """Send the grab a claim reserves: any failure before the send completes hands
        the claim back (to ``to_status``, the status it was claimed from) and propagates
        (DATA-8). A send that completes a claim from any status but wanted (an on-demand
        grab of a dropped, exhausted or finished want) is a re-request."""
        try:
            yield
        except BaseException:
            self.release_grab(want_id, username, dir_, to_status)
            raise
        if to_status != "wanted":
            self._rerequest_claimed(want_id, username, dir_)

    def _rerequest_claimed(self, want_id: int, username: str, dir_: str) -> None:
        """The user asked for the want again, while still under that claim: it is hunted
        afresh, and is the user's own (a manual link) if no source wants it, as by Retry."""
        with self._db.transaction():
            cur = self._db.execute(
                f"UPDATE wants SET {hunt_afresh()}, note='re-requested', updated_ts=?"
                f" WHERE id=? AND {_CLAIMED_BY}",
                (int(time.time()), want_id, username, dir_),
            )
            if cur.rowcount:
                self._sources.link_manual_if_idle(want_id)

    def release_unsent_claim(
        self, want_id: int, username: str | None, dir_: str | None, claimed_ts: int | None
    ) -> bool:
        """Queue again a want whose claim no process sent: still that same claim, with no
        grab recorded under it. Unlike a failed grab, no peer is charged (DATA-8)."""
        cur = self._db.execute(
            f"UPDATE wants SET status='wanted', updated_ts=?, {UNCLAIM_SQL}"
            f" WHERE {_THAT_CLAIM} AND NOT {_GRAB_RECORDED}",
            (int(time.time()), want_id, username, dir_, claimed_ts),
        )
        return cur.rowcount > 0

    def grab_recorded(
        self, want_id: int, username: str | None, dir_: str | None, claimed_ts: int | None
    ) -> bool:
        """Whether a grab is recorded under the want's claim (``record_grab`` since it)."""
        return (
            self._db.execute(
                f"SELECT 1 FROM wants WHERE {_THAT_CLAIM} AND {_GRAB_RECORDED}",
                (want_id, username, dir_, claimed_ts),
            ).fetchone()
            is not None
        )

    def record_sent_claim(
        self, want_id: int, username: str | None, dir_: str | None, claimed_ts: int | None
    ) -> bool:
        """Record the grab of a claim that was sent with nothing recorded under it (its
        process died between the send and ``record_grab``), as ``record_grab`` would
        have. False when it is recorded already, or the claim is gone."""
        with self._db.transaction():
            claim = self._db.execute(
                "SELECT grabbed_username, grabbed_dir FROM wants"
                f" WHERE {_THAT_CLAIM} AND NOT {_GRAB_RECORDED}",
                (want_id, username, dir_, claimed_ts),
            ).fetchone()
            if claim:
                self.record_grab(want_id, claim["grabbed_username"], claim["grabbed_dir"])
        return claim is not None

    def set_grab_dir(self, want_id: int, username: str, claimed_dir: str, dir_: str) -> bool:
        """Record where a claimed grab landed, only while the want is still claimed by it."""
        cur = self._db.execute(
            "UPDATE wants SET grabbed_dir=?, updated_ts=?"
            " WHERE id=? AND status='grabbed' AND grabbed_username=? AND grabbed_dir=?",
            (dir_, int(time.time()), want_id, username, claimed_dir),
        )
        return cur.rowcount > 0

    def mark_grabbed(
        self,
        want_id: int,
        username: str,
        dir_: str,
        *,
        from_statuses: Iterable[str] = ("wanted",),
    ) -> bool:
        """Claim and record, atomically, a grab that has already been sent."""
        with self._db.transaction():
            if not self.claim_grab(want_id, username, dir_, from_statuses=from_statuses):
                return False
            self.record_grab(want_id, username, dir_)
        return True

    def tried_candidates(self, want_id: int) -> set[tuple[str, str]]:
        rows = self._db.execute(
            "SELECT username, dir FROM attempts WHERE want_id=?", (want_id,)
        ).fetchall()
        return {(r["username"], r["dir"]) for r in rows}

    def note_tried(self, want_id: int, username: str, dir_: str) -> None:
        self._db.execute(
            "INSERT INTO attempts (want_id, username, dir, ts) VALUES (?,?,?,?)",
            (want_id, username, dir_, int(time.time())),
        )

    def attempt_history(self, want_id: int) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT username, dir,"
            " datetime(ts,'unixepoch','localtime') AS at"
            " FROM attempts WHERE want_id=? ORDER BY ts DESC LIMIT 20",
            (want_id,),
        ).fetchall()


__all__ = ["GrabsRepo"]
