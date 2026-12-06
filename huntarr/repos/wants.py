"""Wants lifecycle & grab attempt repository.

Layer 2 — operates on ``StateDB``, links sources via ``SourcesRepo`` and emits
lifecycle events via ``EventsRepo``.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from huntarr import blocklist as _blocklist, domain
from huntarr.repos.base import StateDB
from huntarr.repos.events import EventsRepo
from huntarr.repos.sources import (
    ACTIVE_WANT_SQL,
    HUNT_RANK_SQL,
    LINKED_LIKE_SQL,
    ORIGIN_LABEL_SQL,
    SourcesRepo,
)

if TYPE_CHECKING:
    from huntarr.config import HuntarrConfig

_UNSET = object()
_OPEN = ", ".join(f"'{s}'" for s in domain.OPEN_STATUSES)
_WANTS = "SELECT * FROM wants"
# Wants as the API lists them: with their origin label and whether a source hunts them.
_API_COLUMNS = f"{ORIGIN_LABEL_SQL} AS source, {ACTIVE_WANT_SQL} AS active"
# A claim still held by the bound username/dir, and the fields that end one.
_CLAIMED_BY = "status='grabbed' AND grabbed_username IS ? AND grabbed_dir IS ?"
_UNCLAIM = "grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL"
# The want, still under one claim (bind id, username, dir, claimed_ts).
_THAT_CLAIM = f"id=? AND {_CLAIMED_BY} AND grabbed_ts=?"
# A grab recorded under the want's claim (``record_grab`` since it was claimed).
_GRAB_RECORDED = (
    "EXISTS (SELECT 1 FROM attempts a WHERE a.want_id = wants.id"
    " AND a.username = wants.grabbed_username AND a.dir = wants.grabbed_dir"
    " AND a.ts >= wants.grabbed_ts)"
)
# What a hunt spends on a want; forgetting it hunts the want afresh.
_HUNT_COUNTERS = ("attempts", "search_misses", "window_misses")
_EXHAUSTED = "status='exhausted'"
_NOT_WANTED = "status<>'wanted'"
_NOT_BROWSE = f"substr(spotify_album_id, 1, {len(domain.BROWSE_KEY_PREFIX)}) <> '{domain.BROWSE_KEY_PREFIX}'"
_ID_BY_KEY = (
    "SELECT id FROM wants WHERE spotify_album_id = ?"
    " UNION ALL SELECT want_id FROM want_aliases WHERE key = ? LIMIT 1"
)


def _hunt_afresh(when: str = "") -> str:
    """SET terms forgetting a want's spent hunt (``_HUNT_COUNTERS``), only where ``when``
    holds if given: the one reset for a re-request (by name or by an on-demand grab), a
    Retry and a reopened drop window."""
    if not when:
        return ", ".join(f"{col}=0" for col in _HUNT_COUNTERS)
    return ", ".join(f"{col}=CASE WHEN {when} THEN 0 ELSE {col} END" for col in _HUNT_COUNTERS)


def _check_status(status: str) -> str:
    if status not in domain.WANT_STATUSES:
        raise ValueError(f"unknown want status {status!r}")
    return status


def _status_in(statuses: Iterable[str]) -> tuple[str, list[str]]:
    """``status IN (?, …)`` and its args for a compare-and-set transition."""
    allowed = [_check_status(s) for s in statuses]
    if not allowed:
        raise ValueError("a transition needs at least one expected status")
    return f"status IN ({','.join('?' * len(allowed))})", allowed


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


def _row_to_want(row: sqlite3.Row) -> Want:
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


def _row_identity(row: sqlite3.Row) -> domain.AlbumIdentity:
    return domain.AlbumIdentity(
        row["ident_rgid"], row["ident_names"], row["year"], row["track_count"] or 0
    )


def _api_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **dict(row),
        "active": bool(row["active"]),
        "lossless_only": domain.lossless_only(row["spotify_album_id"]),
    }


class WantsRepo:
    """Persistence for ``wants`` and ``attempts`` tables."""

    _SORTS = {
        "updated": "updated_ts DESC",
        "created": "created_ts DESC",
        "artist": "artist COLLATE NOCASE, album COLLATE NOCASE",
        "attempts": "attempts DESC, updated_ts DESC",
        "status": "status, updated_ts DESC",
    }

    def __init__(
        self, db: StateDB, events: EventsRepo, sources: SourcesRepo, *, owner: Any = None
    ) -> None:
        self._db = db
        self._events = events
        self._sources = sources
        self._owner = owner

    def upsert_want(
        self,
        spotify_album_id: str,
        artist: str,
        album: str,
        year: int,
        track_count: int | None,
        source: str,
        resurrect: bool = False,
        *,
        source_ref: str = "",
        cfg: HuntarrConfig,
    ) -> bool:
        """Want an album for ``source``, a label ``kind`` or ``kind:name``, linked by
        ``source_ref`` (Spotify playlist id, artist MBID) when the source has a stable id.

        An album already open under another key gains this key as an alias, and each
        source wanting it gains a link, instead of a second want (ACQ-3). Returns True
        when the album enters the queue: a new want, or one this call makes hunted (a
        source wanting it now, or resurrect=True of a done, dropped or exhausted want).
        Only an explicit request resurrects: an automatic source leaves a closed want
        closed."""
        if _blocklist.is_blocked(artist, cfg):
            has_want_fn = getattr(self._owner, "has_want", self.has_want)
            if not has_want_fn(spotify_album_id):
                self._events.log_event(
                    "blocked",
                    artist,
                    album,
                    f"{source}: on the artist blocklist — not wanted",
                )
            return False

        now = int(time.time())
        kind, name = domain.split_source_label(source)
        ident = domain.AlbumIdentity.of(spotify_album_id, artist, album, year, track_count)
        with self._db.transaction():
            want_id = self.want_id_by_key(spotify_album_id)
            if want_id is None:
                want_id = self._open_want_for(ident)
                if want_id is not None:
                    self._add_alias(want_id, spotify_album_id, ident)
            if want_id is None:
                cur = self._db.execute(
                    "INSERT INTO wants (spotify_album_id, artist, album, year,"
                    " track_count, ident_rgid, ident_names, created_ts, updated_ts)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (spotify_album_id, artist, album, year, track_count,
                     ident.rgid, ident.names, now, now),
                )
                self._sources.link_source(cur.lastrowid, kind, source_ref, name)
                return True
            was_hunted = self._sources.hunted(want_id)
            self._sources.link_source(want_id, kind, source_ref, name)
            if track_count:
                self._db.execute(
                    "UPDATE wants SET track_count=? WHERE id=? AND track_count IS NULL",
                    (track_count, want_id),
                )
            if resurrect:
                self._db.execute(
                    f"UPDATE wants SET status='wanted', {_hunt_afresh()}, next_attempt_ts=0,"
                    f" {_UNCLAIM}, drop_window_until=0, note='re-requested', updated_ts=?"
                    " WHERE id=? AND status IN ('done','skipped','exhausted')",
                    (now, want_id),
                )
            return not was_hunted and self._sources.hunted(want_id)

    def _open_want_for(self, ident: domain.AlbumIdentity) -> int | None:
        """The open want for the same album (``AlbumIdentity.matches``), release-group
        matches first."""
        known = {"ident_rgid": ident.rgid, "ident_names": ident.names}
        known = {col: val for col, val in known.items() if val}
        if not known:
            return None
        rows = self._db.execute(
            "SELECT id, ident_rgid, ident_names, year, track_count FROM wants"
            f" WHERE status IN ({_OPEN}) AND ({' OR '.join(f'{col}=?' for col in known)})"
            " ORDER BY ident_rgid=? DESC, id",
            (*known.values(), ident.rgid),
        )
        return next((r["id"] for r in rows if ident.matches(_row_identity(r))), None)

    def _add_alias(self, want_id: int, key: str, ident: domain.AlbumIdentity) -> None:
        self._db.execute(
            "INSERT INTO want_aliases (key, want_id) VALUES (?,?)", (key, want_id)
        )
        if ident.rgid:
            self._db.execute(
                "UPDATE wants SET ident_rgid=? WHERE id=? AND ident_rgid=''",
                (ident.rgid, want_id),
            )

    def update_track_count(
        self, spotify_album_id: str, track_count: int | None
    ) -> None:
        if track_count:
            self._db.execute(
                f"UPDATE wants SET track_count=? WHERE id=({_ID_BY_KEY})"
                " AND track_count IS NULL",
                (track_count, spotify_album_id, spotify_album_id),
            )

    def get_want(self, want_id: int) -> Want | None:
        row = self._db.execute(
            f"{_WANTS} WHERE id=?", (want_id,)
        ).fetchone()
        return _row_to_want(row) if row else None

    def want_by_key(self, spotify_album_id: str) -> Want | None:
        want_id = self.want_id_by_key(spotify_album_id)
        return None if want_id is None else self.get_want(want_id)

    def want_row(self, want_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            f"SELECT *, {_API_COLUMNS} FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        return _api_row(row) if row else None

    def update_want_fields(
        self,
        want_id: int,
        *,
        artist: str | None = None,
        album: str | None = None,
        track_count: Any = _UNSET,
        year: int | None = None,
    ) -> bool:
        sets: list[str] = []
        args: list[Any] = []
        if artist is not None and artist:
            sets.append("artist=?")
            args.append(artist)
        if album is not None and album:
            sets.append("album=?")
            args.append(album)
        if track_count is not _UNSET:
            sets.append("track_count=?")
            args.append(track_count)
        if year is not None:
            sets.append("year=?")
            args.append(year)
        if artist or album:
            row = self._db.execute(
                "SELECT spotify_album_id, artist, album FROM wants WHERE id=?", (want_id,)
            ).fetchone()
            if row:
                _, names = domain.AlbumIdentity.stored(row[0], artist or row[1], album or row[2])
                sets.append("ident_names=?")
                args.append(names)
        if not sets:
            return False
        sets.append("updated_ts=?")
        args.extend([int(time.time()), want_id])
        cur = self._db.execute(
            f"UPDATE wants SET {', '.join(sets)} WHERE id=?", args
        )
        return cur.rowcount > 0

    def all_open(self) -> list[Want]:
        rows = self._db.execute(
            f"{_WANTS} WHERE status IN ({_OPEN})"
        ).fetchall()
        return [_row_to_want(r) for r in rows]

    def eligible_for_hunt(self, limit: int) -> list[Want]:
        """Due wants that a source hunts, in hunt order (drop window, then the most urgent
        active source, then priority), one per album (ACQ-3): a want for an album already
        grabbed, or due earlier in the order, waits. A Discover download's want is never
        hunted. Read ``limit`` rows a page."""
        now = int(time.time())
        taken = [
            _row_identity(r)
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
                f"{_WANTS} WHERE status='wanted'"
                " AND (next_attempt_ts <= ? OR drop_window_until > ?)"
                f" AND {ACTIVE_WANT_SQL} AND {_NOT_BROWSE}"
                f" ORDER BY CASE WHEN drop_window_until > ? THEN -1 ELSE {HUNT_RANK_SQL} END,"
                " priority, created_ts, id LIMIT ? OFFSET ?",
                (now, now, now, limit, offset),
            ).fetchall()
            for r in rows:
                ident = _row_identity(r)
                if r["id"] in seen or any(ident.matches(t) for t in taken):
                    continue
                seen.add(r["id"])
                taken.append(ident)
                due.append(_row_to_want(r))
                if len(due) >= limit:
                    break
            if len(rows) < limit:
                break
            offset += limit
        return due

    def set_priority(self, spotify_album_id: str, priority: int) -> bool:
        cur = self._db.execute(
            f"UPDATE wants SET priority=? WHERE id=({_ID_BY_KEY})",
            (priority, spotify_album_id, spotify_album_id),
        )
        return cur.rowcount > 0

    def set_priority_by_id(self, want_id: int, priority: int) -> bool:
        cur = self._db.execute(
            "UPDATE wants SET priority=? WHERE id=?",
            (priority, want_id),
        )
        return cur.rowcount > 0

    def bulk_set_priority(self, pairs: Iterable[tuple[int, int]]) -> int:
        changed = 0
        with self._db.transaction():
            for want_id, prio in pairs:
                cur = self._db.execute(
                    "UPDATE wants SET priority=? WHERE id=? AND priority != ?",
                    (prio, want_id, prio),
                )
                changed += cur.rowcount
        return changed

    def open_drop_window(self, want_id: int, seconds: int) -> None:
        """Hunt a fresh release every pass for ``seconds``; an exhausted want for the
        album is hunted afresh."""
        self._db.execute(
            "UPDATE wants SET drop_window_until=?, next_attempt_ts=0,"
            f" {_hunt_afresh(_EXHAUSTED)},"
            f" note=CASE WHEN {_EXHAUSTED} THEN '' ELSE note END,"
            f" status=CASE WHEN {_EXHAUSTED} THEN 'wanted' ELSE status END"
            " WHERE id=?",
            (int(time.time()) + seconds, want_id),
        )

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
        where, expected = _status_in(from_statuses)
        if grabbed_by is not None:
            where += " AND grabbed_username IS ? AND grabbed_dir IS ?"
        row = self._db.execute(
            "SELECT artist, album FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        cur = self._db.execute(
            f"UPDATE wants SET status=?, note=?, updated_ts=? WHERE id=? AND {where}",
            (_check_status(status), note, int(time.time()), want_id, *expected, *(grabbed_by or ())),
        )
        if cur.rowcount and row and status in ("done", "exhausted", "skipped"):
            self._events.log_event(status, row["artist"], row["album"], note)
        return cur.rowcount > 0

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
        where, expected = _status_in(from_statuses)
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
            f" next_attempt_ts=COALESCE(?, next_attempt_ts), {_UNCLAIM}"
            f" WHERE id=? AND {_CLAIMED_BY}",
            (
                _check_status(to_status),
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
                f"UPDATE wants SET {_hunt_afresh()}, note='re-requested', updated_ts=?"
                f" WHERE id=? AND {_CLAIMED_BY}",
                (int(time.time()), want_id, username, dir_),
            )
            if cur.rowcount:
                self._sources.link_manual_if_idle(want_id)

    def release_unsent_claim(
        self, want_id: int, username: str | None, dir_: str | None, claimed_ts: int
    ) -> bool:
        """Queue again a want whose claim no process sent: still that same claim, with no
        grab recorded under it. Unlike a failed grab, no peer is charged (DATA-8)."""
        cur = self._db.execute(
            f"UPDATE wants SET status='wanted', updated_ts=?, {_UNCLAIM}"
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
        self, want_id: int, username: str | None, dir_: str | None, claimed_ts: int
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

    def retry_now(self, want_id: int) -> bool:
        """Search for the want now. One no source wants any more becomes the user's own
        (a manual link), so it is hunted. A want that isn't ``wanted`` starts its
        hunt afresh: misses it kept from before a grab or a park would otherwise
        exhaust it before it is searched."""
        with self._db.transaction():
            cur = self._db.execute(
                "UPDATE wants SET status='wanted', next_attempt_ts=0,"
                f" {_hunt_afresh(_NOT_WANTED)},"
                f" {_UNCLAIM}, parked_prev_status='', note='retry forced via ui', updated_ts=?"
                " WHERE id=? AND status IN ('wanted','grabbed','exhausted','skipped')",
                (int(time.time()), want_id),
            )
            if cur.rowcount:
                self._sources.link_manual_if_idle(want_id)
        return cur.rowcount > 0

    def want_id_by_key(self, spotify_album_id: str) -> int | None:
        """The want for a key: the key it was created under, or an alias."""
        row = self._db.execute(
            _ID_BY_KEY, (spotify_album_id, spotify_album_id)
        ).fetchone()
        return row[0] if row else None

    def has_want(self, spotify_album_id: str) -> bool:
        return self.want_id_by_key(spotify_album_id) is not None

    def counts(self) -> dict[str, int]:
        rows = self._db.execute(
            "SELECT status, COUNT(*) FROM wants GROUP BY status"
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def open_wants_by_artist(self) -> dict[str, int]:
        return {
            r[0]: r[1]
            for r in self._db.execute(
                "SELECT artist, COUNT(*) FROM wants"
                f" WHERE status IN ({_OPEN}) GROUP BY artist"
            )
        }

    def open_wants_count_for_artists(self, artists: list[str]) -> int:
        if not artists:
            return 0
        return self._db.chunked_count(
            "SELECT COUNT(*) FROM wants"
            f" WHERE status IN ({_OPEN})"
            " AND artist IN ({ph})",
            artists,
        )

    def _ids_for_keys(self, keys: list[str]) -> list[int]:
        """The wants known by any of ``keys``, as the key they were created under or an alias."""
        ids: set[int] = set()
        for sql in (
            "SELECT id FROM wants WHERE spotify_album_id IN ({ph})",
            "SELECT want_id FROM want_aliases WHERE key IN ({ph})",
        ):
            ids.update(r[0] for r in self._db.chunked_rows(sql, keys))
        return sorted(ids)

    def open_wants_count_for_keys(self, keys: list[str]) -> int:
        if not keys:
            return 0
        return self._db.chunked_count(
            f"SELECT COUNT(*) FROM wants WHERE status IN ({_OPEN}) AND id IN ({{ph}})",
            self._ids_for_keys(keys),
        )

    def open_wants_only_from(self, kinds: tuple[str, ...]) -> list[Want]:
        """Open wants that sources of ``kinds`` alone want."""
        ph = ",".join("?" * len(kinds))
        rows = self._db.execute(
            f"{_WANTS} WHERE status IN ({_OPEN})"
            " AND EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id)"
            " AND NOT EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
            f"  AND s.kind NOT IN ({ph}))",
            kinds,
        ).fetchall()
        return [_row_to_want(r) for r in rows]

    def wants_for_artists_and_keys(
        self, artists: list[str], keys: list[str]
    ) -> list[Want]:
        seen_ids: set[int] = set()
        out: list[Want] = []
        for col, vals in (("artist", artists), ("id", self._ids_for_keys(keys))):
            for r in self._db.chunked_rows(
                f"{_WANTS} WHERE status IN ({_OPEN})"
                f" AND {col} IN ({{ph}})",
                vals,
            ):
                if r["id"] not in seen_ids:
                    seen_ids.add(r["id"])
                    out.append(_row_to_want(r))
        return out

    def wants_status_map(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        clean = [k for k in keys if k]
        cols = f"wants.id, wants.status, wants.attempts, {ACTIVE_WANT_SQL} AS active"
        for sql in (
            f"SELECT spotify_album_id AS key, {cols} FROM wants WHERE spotify_album_id IN ({{ph}})",
            (
                f"SELECT a.key, {cols} FROM want_aliases a"
                " JOIN wants ON wants.id = a.want_id WHERE a.key IN ({ph})"
            ),
        ):
            for r in self._db.chunked_rows(sql, clean):
                out[r["key"]] = {
                    "id": r["id"],
                    "status": r["status"],
                    "attempts": r["attempts"],
                    "active": bool(r["active"]),
                }
        return out

    def drop_wants(
        self,
        artist_like: str,
        album_like: str,
        source_like: str = "%",
        *,
        literal: bool = False,
    ) -> int:
        if literal:
            clauses = [f"status IN ({_OPEN})"]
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
                f" WHERE status IN ({_OPEN})"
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
            f"SELECT id, artist FROM wants WHERE status IN ({_OPEN})"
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
                    f" updated_ts=?, note=? WHERE status IN ({_OPEN})"
                    " AND artist IN ({ph})",
                    (now, note),
                    artists,
                )
            if keys:
                n += self._db.chunked_exec(
                    "UPDATE wants SET parked_prev_status=status, status='skipped',"
                    f" updated_ts=?, note=? WHERE status IN ({_OPEN})"
                    " AND id IN ({ph})",
                    (now, note),
                    self._ids_for_keys(keys),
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

    def recent_open(self, limit: int) -> list[sqlite3.Row]:
        """The open wants (wanted, grabbed, exhausted) changed most recently, for
        ``huntarr status``; dropped and finished ones are not listed."""
        return self._db.execute(
            f"SELECT status, artist, album, {ORIGIN_LABEL_SQL} AS source, attempts,"
            " datetime(updated_ts,'unixepoch','localtime') AS upd"
            f" FROM wants WHERE status IN ({_OPEN})"
            " ORDER BY updated_ts DESC LIMIT ?",
            (limit,),
        ).fetchall()

    @staticmethod
    def _wants_where(
        statuses: list[str] | tuple[str, ...], source: str, text: str
    ) -> tuple[str, list[Any]]:
        where: list[str] = []
        args: list[Any] = []
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args.extend(statuses)
        if source:
            where.append(LINKED_LIKE_SQL)
            args.append(domain.escape_like(source) + "%")
        if text:
            pat = f"%{domain.escape_like(text)}%"
            where.append("(artist LIKE ? ESCAPE '\\' OR album LIKE ? ESCAPE '\\')")
            args.extend([pat, pat])
        return (" WHERE " + " AND ".join(where)) if where else "", args

    def wants_query(
        self,
        *,
        statuses: list[str],
        source: str,
        text: str,
        sort: str,
        limit: int,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """A page of wants for the API, each with its origin ``source`` label and
        ``active``: whether some source hunts it now."""
        wsql, args = self._wants_where(statuses, source, text)
        sql = (
            "SELECT id, spotify_album_id, status, artist, album, year, track_count,"
            f" {_API_COLUMNS},"
            " attempts, search_misses, note, grabbed_username, grabbed_dir,"
            " datetime(created_ts,'unixepoch','localtime') AS created,"
            " datetime(updated_ts,'unixepoch','localtime') AS upd"
            f" FROM wants{wsql}"
            f" ORDER BY {self._SORTS.get(sort, self._SORTS['updated'])}"
            " LIMIT ? OFFSET ?"
        )
        return [_api_row(r) for r in self._db.execute(sql, [*args, limit, offset])]

    def wants_count_filtered(
        self,
        *,
        statuses: list[str] | tuple[str, ...] = (),
        source: str = "",
        text: str = "",
    ) -> int:
        wsql, args = self._wants_where(statuses, source, text)
        return self._db.execute(
            f"SELECT COUNT(*) FROM wants{wsql}", args
        ).fetchone()[0]


__all__ = ["Want", "WantsRepo"]
