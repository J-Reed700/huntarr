"""Want status transitions outside the grab claim: the compare-and-set every
reconcile outcome goes through, the user's Retry, drops, and parking for a removal.

Layer 2 — operates on ``StateDB``, logs final outcomes via ``EventsRepo`` and makes a
retried want the user's own via ``SourcesRepo``.
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from huntarr import domain
from huntarr.repos.base import StateDB
from huntarr.repos.events import EventsRepo
from huntarr.repos.sources import LINKED_LIKE_SQL, SourcesRepo
from huntarr.repos.want_rows import (
    OPEN_SQL,
    UNCLAIM_SQL,
    check_status,
    hunt_afresh,
    ids_for_keys,
    status_in,
)

_NOT_WANTED = "status<>'wanted'"


class WantStatusRepo:
    """Writes of ``wants.status`` (and its note) other than a grab's claim and release."""

    def __init__(self, db: StateDB, events: EventsRepo, sources: SourcesRepo) -> None:
        self._db = db
        self._events = events
        self._sources = sources

    def set_status(
        self,
        want_id: int,
        status: str,
        note: str = "",
        *,
        from_statuses: Iterable[str],
        grabbed_by: tuple[str | None, str | None] | None = None,
    ) -> bool:
        """Compare-and-set: move the want to ``status`` only while it is still in one of
        ``from_statuses`` (and, with ``grabbed_by``, still claimed by that username/dir).
        False means a concurrent change won and nothing was written."""
        where, expected = status_in(from_statuses)
        if grabbed_by is not None:
            where += " AND grabbed_username IS ? AND grabbed_dir IS ?"
        row = self._db.execute(
            "SELECT artist, album FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        cur = self._db.execute(
            f"UPDATE wants SET status=?, note=?, updated_ts=? WHERE id=? AND {where}",
            (check_status(status), note, int(time.time()), want_id, *expected, *(grabbed_by or ())),
        )
        if cur.rowcount and row and status in ("done", "exhausted", "skipped"):
            self._events.log_event(status, row["artist"], row["album"], note)
        return cur.rowcount > 0

    def drop_want(self, want_id: int, note: str) -> bool:
        """The user's Drop: an open want is skipped, under ``note``. False when the want
        is not open (unknown, finished, or dropped already)."""
        return self.set_status(want_id, "skipped", note, from_statuses=domain.OPEN_STATUSES)

    def retry_now(self, want_id: int) -> bool:
        """Search for the want now. One no source wants any more becomes the user's own
        (a manual link), so it is hunted. A want that isn't ``wanted`` starts its
        hunt afresh: misses it kept from before a grab or a park would otherwise
        exhaust it before it is searched. Retrying an ``exhausted`` want also clears
        its prior ``attempts`` history so previously-quarantined Prowlarr/YTMusic
        candidates are eligible again, while retrying an active ``grabbed`` want
        preserves ``attempts`` so the hunt advances to the next peer."""
        with self._db.transaction():
            prev = self._db.execute(
                "SELECT status FROM wants WHERE id=?", (want_id,)
            ).fetchone()
            cur = self._db.execute(
                "UPDATE wants SET status='wanted', next_attempt_ts=0,"
                f" {hunt_afresh(_NOT_WANTED)},"
                f" {UNCLAIM_SQL}, parked_prev_status='', note='retry forced via ui', updated_ts=?"
                " WHERE id=? AND status IN ('wanted','grabbed','exhausted','skipped')",
                (int(time.time()), want_id),
            )
            if cur.rowcount:
                if prev is not None and prev["status"] == "exhausted":
                    self._db.execute("DELETE FROM attempts WHERE want_id=?", (want_id,))
                self._sources.link_manual_if_idle(want_id)
        return cur.rowcount > 0

    def requeue_exhausted(
        self,
        *,
        note: str = "requeued",
        clear_attempts: bool = True,
        ids: Iterable[int] | None = None,
    ) -> int:
        """Reset ``exhausted`` wants to ``wanted`` with fresh counters while preserving
        their existing ``want_sources`` (does not convert inactive playlists into manual
        requests). When ``clear_attempts`` is true, clears stale ``attempts`` rows in the
        same transaction so Prowlarr and YouTube Music candidates can be retried."""
        now = int(time.time())
        with self._db.transaction():
            if ids is None:
                target_ids = [
                    r["id"]
                    for r in self._db.execute(
                        "SELECT id FROM wants WHERE status='exhausted'"
                    ).fetchall()
                ]
            else:
                want_ids = list(ids)
                if not want_ids:
                    return 0
                target_ids = [
                    r["id"]
                    for r in self._db.chunked_fetchall(
                        "SELECT id FROM wants WHERE status='exhausted' AND id IN ({ph})",
                        (),
                        want_ids,
                    )
                ]
            if not target_ids:
                return 0
            updated = self._db.chunked_exec(
                "UPDATE wants SET status='wanted', next_attempt_ts=0,"
                f" {hunt_afresh('1')},"
                f" {UNCLAIM_SQL}, parked_prev_status='', note=?, updated_ts=?"
                " WHERE status='exhausted' AND id IN ({ph})",
                (note, now),
                target_ids,
            )
            if clear_attempts and updated:
                self._db.chunked_exec(
                    "DELETE FROM attempts WHERE want_id IN ({ph})",
                    (),
                    target_ids,
                )
            return updated

    def drop_wants(
        self,
        artist_like: str,
        album_like: str,
        source_like: str = "%",
        *,
        literal: bool = False,
    ) -> int:
        if literal:
            clauses = [f"status IN ({OPEN_SQL})"]
            args: list[Any] = [int(time.time())]
            if artist_like != "%":
                clauses.append("artist LIKE ? ESCAPE '\\'")
                args.append(domain.escape_like(artist_like))
            if album_like != "%":
                clauses.append("album LIKE ? ESCAPE '\\'")
                args.append(domain.escape_like(album_like))
            if source_like and source_like != "%":
                clauses.append(LINKED_LIKE_SQL)
                args.append(domain.escape_like(source_like))
            where = " AND ".join(clauses)
            cur = self._db.execute(
                f"UPDATE wants SET status='skipped', updated_ts=? WHERE {where}",
                args,
            )
        else:
            cur = self._db.execute(
                "UPDATE wants SET status='skipped', updated_ts=?"
                f" WHERE status IN ({OPEN_SQL})"
                f" AND artist LIKE ? AND album LIKE ? AND {LINKED_LIKE_SQL}",
                (int(time.time()), artist_like, album_like, source_like),
            )
        return cur.rowcount

    def drop_wants_for_blocked(
        self, norm_keys: set[str], note: str = "blocked"
    ) -> int:
        if not norm_keys:
            return 0
        rows = self._db.execute(
            f"SELECT id, artist FROM wants WHERE status IN ({OPEN_SQL})"
        ).fetchall()
        ids = [
            r["id"]
            for r in rows
            if domain.blocklist_norm(r["artist"]) in norm_keys
        ]
        if not ids:
            return 0
        now = int(time.time())
        with self._db.transaction():
            return self._db.chunked_exec(
                "UPDATE wants SET status='skipped', updated_ts=?, note=?"
                " WHERE id IN ({ph})",
                (now, note),
                ids,
            )

    def park_wants(self, artists: list[str], keys: list[str], note: str) -> int:
        """Park (under ``note``) the open wants a removal job takes away, known by artist
        or by any key of theirs."""
        now = int(time.time())
        with self._db.transaction():
            n = 0
            if artists:
                n += self._db.chunked_exec(
                    "UPDATE wants SET parked_prev_status=status, status='skipped',"
                    f" updated_ts=?, note=? WHERE status IN ({OPEN_SQL})"
                    " AND artist IN ({ph})",
                    (now, note),
                    artists,
                )
            if keys:
                n += self._db.chunked_exec(
                    "UPDATE wants SET parked_prev_status=status, status='skipped',"
                    f" updated_ts=?, note=? WHERE status IN ({OPEN_SQL})"
                    " AND id IN ({ph})",
                    (now, note),
                    ids_for_keys(self._db, keys),
                )
            return n

    def restore_parked(self, note: str) -> int:
        """Hand back what a failed removal parked, each want to its earlier status."""
        cur = self._db.execute(
            "UPDATE wants"
            " SET status = CASE WHEN parked_prev_status != '' THEN parked_prev_status"
            "                   ELSE 'wanted' END,"
            "     parked_prev_status = '', note = '', updated_ts = ?"
            " WHERE status = 'skipped' AND note = ?",
            (int(time.time()), note),
        )
        return cur.rowcount


__all__ = ["WantStatusRepo"]
