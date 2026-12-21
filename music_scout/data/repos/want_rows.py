"""The ``Want`` record and the SQL vocabulary every wants repository shares: how a
``wants`` row reads, how a key finds its want, and the status and hunt terms
transitions are written in.

Layer 2 — over ``StateDB``; used by ``music_scout.repos.wants``, ``grabs``, ``hunt_queue``,
``want_status`` and ``want_queries``.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from music_scout.core import domain
from music_scout.data.repos.base import StateDB
from music_scout.data.repos.sources import ACTIVE_WANT_SQL, ORIGIN_LABEL_SQL

OPEN_SQL = ", ".join(f"'{s}'" for s in domain.OPEN_STATUSES)
WANTS_SQL = "SELECT * FROM wants"
# Wants as the API lists them: with their origin label and whether a source hunts them.
API_COLUMNS_SQL = f"{ORIGIN_LABEL_SQL} AS source, {ACTIVE_WANT_SQL} AS active"
# The fields that end a claim.
UNCLAIM_SQL = "grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL"
# The want for a key (bind key, key): the key it was created under, or an alias.
ID_BY_KEY_SQL = (
    "SELECT id FROM wants WHERE spotify_album_id = ?"
    " UNION ALL SELECT want_id FROM want_aliases WHERE key = ? LIMIT 1"
)
# What a hunt spends on a want; forgetting it hunts the want afresh.
_HUNT_COUNTERS = ("attempts", "search_misses", "window_misses")


def hunt_afresh(when: str = "") -> str:
    """SET terms forgetting a want's spent hunt (``_HUNT_COUNTERS``), only where ``when``
    holds if given: the one reset for a re-request (by name or by an on-demand grab), a
    Retry and a reopened drop window."""
    if not when:
        return ", ".join(f"{col}=0" for col in _HUNT_COUNTERS)
    return ", ".join(f"{col}=CASE WHEN {when} THEN 0 ELSE {col} END" for col in _HUNT_COUNTERS)


def check_status(status: str) -> str:
    if status not in domain.WANT_STATUSES:
        raise ValueError(f"unknown want status {status!r}")
    return status


def status_in(statuses: Iterable[str]) -> tuple[str, list[str]]:
    """``status IN (?, …)`` and its args for a compare-and-set transition."""
    allowed = [check_status(s) for s in statuses]
    if not allowed:
        raise ValueError("a transition needs at least one expected status")
    return f"status IN ({','.join('?' * len(allowed))})", allowed


def ids_for_keys(db: StateDB, keys: list[str]) -> list[int]:
    """The wants known by any of ``keys``, as the key they were created under or an alias."""
    ids: set[int] = set()
    for sql in (
        "SELECT id FROM wants WHERE spotify_album_id IN ({ph})",
        "SELECT want_id FROM want_aliases WHERE key IN ({ph})",
    ):
        ids.update(r[0] for r in db.chunked_rows(sql, keys))
    return sorted(ids)


@dataclass(frozen=True)
class Want:
    id: int
    spotify_album_id: str
    artist: str
    album: str
    year: int
    track_count: int | None
    status: str
    attempts: int               # real grabs sent
    search_misses: int          # passes that found no viable candidate
    window_misses: int          # of those, the ones inside a drop window
    next_attempt_ts: int
    grabbed_ts: int | None
    grabbed_username: str | None
    grabbed_dir: str | None
    note: str
    priority: int
    drop_window_until: int
    created_ts: int
    updated_ts: int
    rgid: str                   # the album's MusicBrainz release group, from any of its keys

    def in_drop_window(self, now: float) -> bool:
        """A new release is hunted every pass until its drop window closes; empty
        searches inside the window reach the fallbacks but never exhaust it."""
        return self.drop_window_until > now

    @property
    def bound_kind(self) -> str:
        """What a bound want is for (``'upgrade'`` …), or ``''``: see ``domain.bound_kind``."""
        return domain.bound_kind(self.spotify_album_id)

    @property
    def lossless_only(self) -> bool:
        """Only a lossless copy satisfies the want: see ``domain.lossless_only``."""
        return domain.lossless_only(self.spotify_album_id)


def row_to_want(row: sqlite3.Row) -> Want:
    return Want(
        id=row["id"],
        spotify_album_id=row["spotify_album_id"],
        artist=row["artist"],
        album=row["album"],
        year=row["year"],
        track_count=row["track_count"],
        status=row["status"],
        attempts=row["attempts"],
        search_misses=row["search_misses"],
        window_misses=row["window_misses"],
        next_attempt_ts=row["next_attempt_ts"],
        grabbed_ts=row["grabbed_ts"],
        grabbed_username=row["grabbed_username"],
        grabbed_dir=row["grabbed_dir"],
        note=row["note"],
        priority=row["priority"],
        drop_window_until=row["drop_window_until"],
        created_ts=row["created_ts"],
        updated_ts=row["updated_ts"],
        rgid=row["ident_rgid"],
    )


def row_identity(row: sqlite3.Row) -> domain.AlbumIdentity:
    return domain.AlbumIdentity(
        row["ident_rgid"], row["ident_names"], row["year"], row["track_count"] or 0
    )


def api_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **dict(row),
        "active": bool(row["active"]),
        "lossless_only": domain.lossless_only(row["spotify_album_id"]),
    }


__all__ = [
    "API_COLUMNS_SQL",
    "ID_BY_KEY_SQL",
    "OPEN_SQL",
    "UNCLAIM_SQL",
    "WANTS_SQL",
    "Want",
    "api_row",
    "check_status",
    "hunt_afresh",
    "ids_for_keys",
    "row_identity",
    "row_to_want",
    "status_in",
]
