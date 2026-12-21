"""The hunt queue: which wants a pass hunts and in what order, the backoff after an
empty search, and the drop window that hunts a fresh release every pass.

Layer 2 — operates on ``StateDB``; reads source activity and rank from
``music_scout.repos.sources``.
"""
from __future__ import annotations

import time

from music_scout.core import domain
from music_scout.data.repos.base import StateDB
from music_scout.data.repos.sources import ACTIVE_WANT_SQL, HUNT_RANK_SQL
from music_scout.data.repos.want_rows import (
    WANTS_SQL,
    Want,
    hunt_afresh,
    row_identity,
    row_to_want,
)

_EXHAUSTED = "status='exhausted'"
_NOT_BROWSE = f"substr(spotify_album_id, 1, {len(domain.BROWSE_KEY_PREFIX)}) <> '{domain.BROWSE_KEY_PREFIX}'"


class HuntQueueRepo:
    """When each want is next hunted: ``next_attempt_ts``, its misses, its drop window."""

    def __init__(self, db: StateDB) -> None:
        self._db = db

    def eligible_for_hunt(self, limit: int) -> list[Want]:
        """Due wants that a source hunts, in hunt order (drop window, then the most urgent
        active source, then priority), one per album (ACQ-3): a want for an album already
        grabbed, or due earlier in the order, waits. A Discover download's want is never
        hunted. Read ``limit`` rows a page."""
        now = int(time.time())
        taken = [
            row_identity(r)
            for r in self._db.execute(
                "SELECT ident_rgid, ident_names, year, track_count FROM wants"
                " WHERE status='grabbed'"
            )
        ]
        due: list[Want] = []
        seen: set[int] = set()
        offset = 0
        while len(due) < limit:
            rows = self._db.execute(
                f"{WANTS_SQL} WHERE status='wanted'"
                " AND (next_attempt_ts <= ? OR drop_window_until > ?)"
                f" AND {ACTIVE_WANT_SQL} AND {_NOT_BROWSE}"
                f" ORDER BY CASE WHEN drop_window_until > ? THEN -1 ELSE {HUNT_RANK_SQL} END,"
                " priority, created_ts, id LIMIT ? OFFSET ?",
                (now, now, now, limit, offset),
            ).fetchall()
            for r in rows:
                ident = row_identity(r)
                if r["id"] in seen or any(ident.matches(t) for t in taken):
                    continue
                seen.add(r["id"])
                taken.append(ident)
                due.append(row_to_want(r))
                if len(due) >= limit:
                    break
            if len(rows) < limit:
                break
            offset += limit
        return due

    def bump_backoff(
        self,
        seen: Want,
        backoff_seconds: int,
        count_attempt: bool = True,
    ) -> bool:
        """Back off the want as the hunt read it (*seen*); ``count_attempt`` counts the
        empty search as a miss, and as a drop-window miss while its window is open
        (ACQ-4). Compare-and-set: a Retry, re-request or park made during the search
        wins, and nothing is written. Returns whether the backoff was written."""
        now = int(time.time())
        miss = 1 if count_attempt else 0
        cur = self._db.execute(
            "UPDATE wants SET search_misses=search_misses+?,"
            " window_misses=window_misses+CASE WHEN drop_window_until > ? THEN ? ELSE 0 END,"
            " next_attempt_ts=?, updated_ts=?"
            " WHERE id=? AND status='wanted' AND search_misses=? AND window_misses=?"
            " AND next_attempt_ts=?",
            (
                miss, now, miss, now + backoff_seconds, now,
                seen.id, seen.search_misses, seen.window_misses, seen.next_attempt_ts,
            ),
        )
        return cur.rowcount > 0

    def open_drop_window(self, want_id: int, seconds: int) -> None:
        """Hunt a fresh release every pass for ``seconds``; an exhausted want for the
        album is hunted afresh."""
        self._db.execute(
            "UPDATE wants SET drop_window_until=?, next_attempt_ts=0,"
            f" {hunt_afresh(_EXHAUSTED)},"
            f" note=CASE WHEN {_EXHAUSTED} THEN '' ELSE note END,"
            f" status=CASE WHEN {_EXHAUSTED} THEN 'wanted' ELSE status END"
            " WHERE id=?",
            (int(time.time()) + seconds, want_id),
        )


__all__ = ["HuntQueueRepo"]
