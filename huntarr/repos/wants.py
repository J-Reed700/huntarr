"""Wants lifecycle & grab attempt repository.

Layer 2 — operates on ``StateDB`` and emits lifecycle events via ``EventsRepo``.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from huntarr import blocklist as _blocklist, domain
from huntarr.repos.base import StateDB
from huntarr.repos.events import EventsRepo

_UNSET = object()
_OPEN = ", ".join(f"'{s}'" for s in domain.OPEN_STATUSES)

# Link kinds whose ``ref`` is a followed artist's MBID (the release watch's wants).
ARTIST_SOURCE_KINDS = ("release", "drop")
_ARTIST_KINDS = ", ".join(f"'{k}'" for k in ARTIST_SOURCE_KINDS)
_LABEL_SQL = "CASE WHEN s.name = '' THEN s.kind ELSE s.kind || ':' || s.name END"
# A want's ``source`` label is its origin: its first link.
_SOURCE_SQL = (
    f"COALESCE((SELECT {_LABEL_SQL} FROM want_sources s"
    " WHERE s.want_id = wants.id ORDER BY s.rowid LIMIT 1), '')"
)
_WANTS = f"SELECT wants.*, {_SOURCE_SQL} AS source FROM wants"
# A link is active while its source still wants albums: the playlist is hunted, the
# artist followed. Links without a stable id (requests, saved albums, programs) always are.
_ACTIVE_SQL = (
    "CASE WHEN s.ref = '' THEN 1"
    " WHEN s.kind = 'playlist' THEN EXISTS"
    " (SELECT 1 FROM playlists p WHERE p.spotify_id = s.ref AND p.hunt = 1)"
    f" WHEN s.kind IN ({_ARTIST_KINDS}) THEN EXISTS"
    " (SELECT 1 FROM artists a WHERE a.mbid = s.ref)"
    " ELSE 1 END"
)
# Some linked source still wants the album (a want without links, which only raw-SQL
# fixtures make, counts as wanted).
_WANTED_BY_A_SOURCE = (
    "(NOT EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id)"
    " OR EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
    f" AND {_ACTIVE_SQL}))"
)
# Open, or parked for lack of an active source (bind domain.SOURCE_PARK_NOTE): a want
# that a source may still hunt, so a block or a removal must reach it too.
_LIVE = f"(status IN ({_OPEN}) OR (status='skipped' AND note=?))"
_LINKED_LIKE = (
    "EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
    f" AND {_LABEL_SQL} LIKE ? ESCAPE '\\')"
)
_ID_BY_KEY = (
    "SELECT id FROM wants WHERE spotify_album_id = ?"
    " UNION ALL SELECT want_id FROM want_aliases WHERE key = ? LIMIT 1"
)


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
    source: str
    status: str
    attempts: int               # real grabs sent
    search_misses: int          # passes that found no viable candidate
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
        searches inside the window neither count as misses nor exhaust it."""
        return self.drop_window_until > now


def _row_to_want(row: sqlite3.Row) -> Want:
    return Want(
        id=row["id"],
        spotify_album_id=row["spotify_album_id"],
        artist=row["artist"],
        album=row["album"],
        year=row["year"],
        track_count=row["track_count"],
        source=row["source"],
        status=row["status"],
        attempts=row["attempts"],
        search_misses=row["search_misses"],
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


class WantsRepo:
    """Persistence for ``wants`` and ``attempts`` tables."""

    _SORTS = {
        "updated": "updated_ts DESC",
        "created": "created_ts DESC",
        "artist": "artist COLLATE NOCASE, album COLLATE NOCASE",
        "attempts": "attempts DESC, updated_ts DESC",
        "status": "status, updated_ts DESC",
    }

    def __init__(self, db: StateDB, events: EventsRepo, *, owner: Any = None) -> None:
        self._db = db
        self._events = events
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
        cfg: Any = None,
    ) -> bool:
        """Want an album for ``source``, a label ``kind`` or ``kind:name``, linked by
        ``source_ref`` (Spotify playlist id, artist MBID) when the source has a stable id.

        An album already open under another key gains this key as an alias, and each
        source wanting it gains a link, instead of a second want (ACQ-3). Returns True
        when the album enters the queue: a new want, a want parked for lack of an active
        source that this new source wants, or (resurrect=True) a dropped or exhausted one."""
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
        ident = domain.AlbumIdentity.of(spotify_album_id, artist, album, year)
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
                self._link(cur.lastrowid, kind, source_ref, name)
                return True
            unparked = self._link(want_id, kind, source_ref, name) and bool(
                self._unpark("id=?", (want_id,))
            )
            if track_count:
                self._db.execute(
                    "UPDATE wants SET track_count=? WHERE id=? AND track_count IS NULL",
                    (track_count, want_id),
                )
            if not resurrect:
                return unparked
            cur = self._db.execute(
                "UPDATE wants SET status='wanted', attempts=0,"
                " search_misses=0, next_attempt_ts=0,"
                " grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL,"
                " drop_window_until=0, note='re-requested', updated_ts=?"
                " WHERE id=? AND status IN ('skipped','exhausted')",
                (now, want_id),
            )
            return unparked or cur.rowcount > 0

    def _open_want_for(self, ident: domain.AlbumIdentity) -> int | None:
        """The open want for the same album, by release group, else by names and year
        unless both release groups are known (and so differ)."""
        if ident.rgid:
            row = self._db.execute(
                f"SELECT id FROM wants WHERE ident_rgid=? AND status IN ({_OPEN})"
                " ORDER BY id LIMIT 1",
                (ident.rgid,),
            ).fetchone()
            if row:
                return row[0]
        if not ident.names:
            return None
        row = self._db.execute(
            f"SELECT id FROM wants WHERE ident_names=? AND status IN ({_OPEN})"
            " AND (ident_rgid='' OR ?='') AND (year=0 OR ?=0 OR year=?)"
            " ORDER BY id LIMIT 1",
            (ident.names, ident.rgid, ident.year, ident.year),
        ).fetchone()
        return row[0] if row else None

    def _add_alias(self, want_id: int, key: str, ident: domain.AlbumIdentity) -> None:
        self._db.execute(
            "INSERT INTO want_aliases (key, want_id) VALUES (?,?)", (key, want_id)
        )
        if ident.rgid:
            self._db.execute(
                "UPDATE wants SET ident_rgid=? WHERE id=? AND ident_rgid=''",
                (ident.rgid, want_id),
            )

    def _link(self, want_id: int, kind: str, ref: str, name: str) -> bool:
        """Link a source to a want, refreshing its display name; True when the link is new."""
        cur = self._db.execute(
            "INSERT INTO want_sources (want_id, kind, ref, name) VALUES (?,?,?,?)"
            " ON CONFLICT(want_id, kind, ref) DO NOTHING",
            (want_id, kind, ref, name),
        )
        if cur.rowcount:
            return True
        self._db.execute(
            "UPDATE want_sources SET name=? WHERE want_id=? AND kind=? AND ref=?",
            (name, want_id, kind, ref),
        )
        return False

    def _unpark(self, scope: str, args: tuple[Any, ...]) -> int:
        """Return to the queue the wants in ``scope`` that were parked for lack of an
        active source, once a linked source wants them again."""
        return self._db.execute(
            "UPDATE wants SET status='wanted', note='', updated_ts=?"
            f" WHERE status='skipped' AND note=? AND {scope} AND {_WANTED_BY_A_SOURCE}",
            (int(time.time()), domain.SOURCE_PARK_NOTE, *args),
        ).rowcount

    def update_track_count(
        self, spotify_album_id: str, track_count: int | None
    ) -> None:
        if track_count:
            self._db.execute(
                f"UPDATE wants SET track_count=? WHERE id=({_ID_BY_KEY})"
                " AND track_count IS NULL",
                (track_count, spotify_album_id, spotify_album_id),
            )
            self._db.commit()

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
            f"{_WANTS} WHERE id=?", (want_id,)
        ).fetchone()
        return dict(row) if row else None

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
                "SELECT spotify_album_id, artist, album, year FROM wants WHERE id=?",
                (want_id,),
            ).fetchone()
            if row:
                ident = domain.AlbumIdentity.of(row[0], artist or row[1], album or row[2], row[3])
                sets.append("ident_names=?")
                args.append(ident.names)
        if not sets:
            return False
        sets.append("updated_ts=?")
        args.extend([int(time.time()), want_id])
        cur = self._db.execute(
            f"UPDATE wants SET {', '.join(sets)} WHERE id=?", args
        )
        self._db.commit()
        return cur.rowcount > 0

    def all_open(self) -> list[Want]:
        rows = self._db.execute(
            f"{_WANTS} WHERE status IN ({_OPEN})"
        ).fetchall()
        return [_row_to_want(r) for r in rows]

    def eligible_for_hunt(self, limit: int) -> list[Want]:
        """Due wants in hunt order (drop window, then the most urgent linked source,
        then priority), one per album (ACQ-3): a duplicate of an album that is already
        grabbed, or due earlier in the order, waits."""
        now = int(time.time())
        taken = [
            domain.AlbumIdentity(r[0], r[1], r[2])
            for r in self._db.execute(
                "SELECT ident_rgid, ident_names, year FROM wants WHERE status='grabbed'"
            )
        ]
        rows = self._db.execute(
            f"{_WANTS} WHERE status='wanted'"
            " AND (next_attempt_ts <= ? OR drop_window_until > ?)"
            " ORDER BY CASE WHEN drop_window_until > ? THEN -1"
            "               ELSE COALESCE((SELECT MIN("
            "                 CASE WHEN s.kind IN ('request','manual','drop') THEN 0"
            "                      WHEN s.kind='upgrade' THEN 3"
            "                      WHEN s.kind='gapfill' THEN 2"
            "                      ELSE 1 END)"
            "                 FROM want_sources s WHERE s.want_id = wants.id), 1) END,"
            " priority, created_ts",
            (now, now, now),
        ).fetchall()
        due: list[Want] = []
        for r in rows:
            ident = domain.AlbumIdentity(r["ident_rgid"], r["ident_names"], r["year"])
            if any(ident.matches(t) for t in taken):
                continue
            taken.append(ident)
            due.append(_row_to_want(r))
            if len(due) >= limit:
                break
        return due

    def set_priority(self, spotify_album_id: str, priority: int) -> bool:
        cur = self._db.execute(
            f"UPDATE wants SET priority=? WHERE id=({_ID_BY_KEY})",
            (priority, spotify_album_id, spotify_album_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    def set_priority_by_id(self, want_id: int, priority: int) -> bool:
        cur = self._db.execute(
            "UPDATE wants SET priority=? WHERE id=?",
            (priority, want_id),
        )
        self._db.commit()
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
            " attempts=CASE WHEN status='exhausted' THEN 0 ELSE attempts END,"
            " search_misses=CASE WHEN status='exhausted' THEN 0 ELSE search_misses END,"
            " note=CASE WHEN status='exhausted' THEN '' ELSE note END,"
            " status=CASE WHEN status='exhausted' THEN 'wanted' ELSE status END"
            " WHERE id=?",
            (int(time.time()) + seconds, want_id),
        )
        self._db.commit()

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
            expected = [*expected, *grabbed_by]
        row = self._db.execute(
            "SELECT artist, album FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        cur = self._db.execute(
            f"UPDATE wants SET status=?, note=?, updated_ts=? WHERE id=? AND {where}",
            (_check_status(status), note, int(time.time()), want_id, *expected),
        )
        self._db.commit()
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
        now = int(time.time())
        cur = self._db.execute(
            "UPDATE wants SET status='grabbed',"
            " grabbed_ts=?, grabbed_username=?, grabbed_dir=?, updated_ts=?"
            f" WHERE id=? AND {where}",
            (now, username, dir_, now, want_id, *expected),
        )
        self._db.commit()
        return cur.rowcount > 0

    def record_grab(self, want_id: int, username: str, dir_: str) -> None:
        """Count a grab that was sent: one attempt, one history row, one event."""
        now = int(time.time())
        row = self._db.execute(
            "SELECT artist, album FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        self._db.execute(
            "UPDATE wants SET attempts=attempts+1, updated_ts=? WHERE id=?",
            (now, want_id),
        )
        self._db.execute(
            "INSERT INTO attempts (want_id, username, dir, ts) VALUES (?,?,?,?)",
            (want_id, username, dir_, now),
        )
        self._db.commit()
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
            " next_attempt_ts=COALESCE(?, next_attempt_ts),"
            " grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL"
            " WHERE id=? AND status='grabbed'"
            " AND grabbed_username IS ? AND grabbed_dir IS ?",
            (
                _check_status(to_status),
                now,
                None if retry_in is None else now + retry_in,
                want_id,
                username,
                dir_,
            ),
        )
        self._db.commit()
        return cur.rowcount > 0

    def park_if_unsourced(self, want_id: int) -> bool:
        """Park a queued want that no linked source wants any more (its artist unfollowed,
        its playlists' hunt off while it was grabbed), as park_source parks (ACQ-10)."""
        cur = self._db.execute(
            "UPDATE wants SET status='skipped', note=?, updated_ts=?"
            f" WHERE id=? AND status='wanted' AND NOT {_WANTED_BY_A_SOURCE}",
            (domain.SOURCE_PARK_NOTE, int(time.time()), want_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    def set_grab_dir(self, want_id: int, username: str, claimed_dir: str, dir_: str) -> bool:
        """Record where a claimed grab landed, only while the want is still claimed by it."""
        cur = self._db.execute(
            "UPDATE wants SET grabbed_dir=?, updated_ts=?"
            " WHERE id=? AND status='grabbed' AND grabbed_username=? AND grabbed_dir=?",
            (dir_, int(time.time()), want_id, username, claimed_dir),
        )
        self._db.commit()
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
        want_id: int,
        backoff_seconds: int,
        count_attempt: bool = True,
    ) -> None:
        now = int(time.time())
        self._db.execute(
            "UPDATE wants SET search_misses=search_misses+?,"
            " next_attempt_ts=?, updated_ts=? WHERE id=?",
            (1 if count_attempt else 0, now + backoff_seconds, now, want_id),
        )
        self._db.commit()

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
        self._db.commit()

    def attempt_history(self, want_id: int) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT username, dir,"
            " datetime(ts,'unixepoch','localtime') AS at"
            " FROM attempts WHERE want_id=? ORDER BY ts DESC LIMIT 20",
            (want_id,),
        ).fetchall()

    def retry_now(self, want_id: int) -> bool:
        cur = self._db.execute(
            "UPDATE wants SET status='wanted', next_attempt_ts=0,"
            " attempts=CASE WHEN status='exhausted' THEN 0 ELSE attempts END,"
            " search_misses=CASE WHEN status='exhausted' THEN 0"
            "                    ELSE search_misses END,"
            " grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL,"
            " parked_prev_status='', note='retry forced via ui', updated_ts=?"
            " WHERE id=? AND status IN ('wanted','grabbed','exhausted','skipped')",
            (int(time.time()), want_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    def want_id_by_key(self, spotify_album_id: str) -> int | None:
        """The want for a key: the key it was created under, or an alias."""
        row = self._db.execute(
            _ID_BY_KEY, (spotify_album_id, spotify_album_id)
        ).fetchone()
        return row[0] if row else None

    def has_want(self, spotify_album_id: str) -> bool:
        return self.want_id_by_key(spotify_album_id) is not None

    def source_active(self, source: str) -> bool:
        """Whether a want linked to ``source`` (a label) is still in play."""
        kind, name = domain.split_source_label(source)
        return (
            self._db.execute(
                "SELECT 1 FROM want_sources s JOIN wants w ON w.id = s.want_id"
                " WHERE s.kind=? AND s.name=? AND w.status != 'skipped' LIMIT 1",
                (kind, name),
            ).fetchone()
            is not None
        )

    def source_counts(self) -> dict[str, dict[str, int]]:
        """Want counts by status for each source kind a want is linked to."""
        out: dict[str, dict[str, int]] = {}
        for kind, status, n in self._db.execute(
            "SELECT s.kind, w.status, COUNT(DISTINCT w.id) FROM want_sources s"
            " JOIN wants w ON w.id = s.want_id GROUP BY s.kind, w.status"
        ):
            out.setdefault(kind, {})[status] = n
        return out

    def spotify_want_counts(self) -> dict[str, int]:
        return {
            r[0]: r[1]
            for r in self._db.execute(
                "SELECT status, COUNT(*) FROM wants WHERE EXISTS"
                " (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
                "  AND s.kind IN ('saved', 'saved_albums', 'playlist'))"
                " GROUP BY status"
            )
        }

    def playlist_want_counts(self) -> dict[str, dict[str, int]]:
        """Want counts by status for each linked playlist, keyed by Spotify playlist id."""
        per: dict[str, dict[str, int]] = {}
        for pid, status, n in self._db.execute(
            "SELECT s.ref, w.status, COUNT(*) FROM want_sources s"
            " JOIN wants w ON w.id = s.want_id"
            " WHERE s.kind = 'playlist' AND s.ref != '' GROUP BY s.ref, w.status"
        ):
            per.setdefault(pid, {})[status] = n
        return per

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
        for sql in (
            (
                "SELECT spotify_album_id AS key, id, status, attempts FROM wants"
                " WHERE spotify_album_id IN ({ph})"
            ),
            (
                "SELECT a.key, w.id, w.status, w.attempts FROM want_aliases a"
                " JOIN wants w ON w.id = a.want_id WHERE a.key IN ({ph})"
            ),
        ):
            for r in self._db.chunked_rows(sql, clean):
                out[r["key"]] = {
                    "id": r["id"],
                    "status": r["status"],
                    "attempts": r["attempts"],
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
                clauses.append(_LINKED_LIKE)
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
                f" AND artist LIKE ? AND album LIKE ? AND {_LINKED_LIKE}",
                (int(time.time()), artist_like, album_like, source_like),
            )
        self._db.commit()
        return cur.rowcount

    def drop_wants_for_blocked(
        self, norm_keys: set[str], note: str = "blocked"
    ) -> int:
        if not norm_keys:
            return 0
        rows = self._db.execute(
            f"SELECT id, artist FROM wants WHERE {_LIVE}", (domain.SOURCE_PARK_NOTE,)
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
        """Park (under ``note``) the wants a removal job takes away, including ones parked
        for lack of an active source, so no source brings them back."""
        now = int(time.time())
        with self._db.transaction():
            n = 0
            if artists:
                n += self._db.chunked_exec(
                    "UPDATE wants SET parked_prev_status=status, status='skipped',"
                    f" updated_ts=?, note=? WHERE {_LIVE}"
                    " AND artist IN ({ph})",
                    (now, note, domain.SOURCE_PARK_NOTE),
                    artists,
                )
            if keys:
                n += self._db.chunked_exec(
                    "UPDATE wants SET parked_prev_status=status, status='skipped',"
                    f" updated_ts=?, note=? WHERE {_LIVE}"
                    " AND id IN ({ph})",
                    (now, note, domain.SOURCE_PARK_NOTE),
                    self._ids_for_keys(keys),
                )
            return n

    def restore_parked(self, note: str) -> int:
        """Hand back what a failed removal parked: each want to its earlier status, a
        source-parked one to its sources (queued if one is active again)."""
        source_parked = f"parked_prev_status = 'skipped' AND NOT {_WANTED_BY_A_SOURCE}"
        cur = self._db.execute(
            "UPDATE wants"
            f" SET status = CASE WHEN {source_parked} THEN 'skipped'"
            "                    WHEN parked_prev_status IN ('', 'skipped') THEN 'wanted'"
            "                    ELSE parked_prev_status END,"
            f"     note = CASE WHEN {source_parked} THEN ? ELSE '' END,"
            "     parked_prev_status = '',"
            "     updated_ts = ?"
            " WHERE status = 'skipped' AND note = ?",
            (domain.SOURCE_PARK_NOTE, int(time.time()), note),
        )
        self._db.commit()
        return cur.rowcount

    def recent_open(self, limit: int) -> list[sqlite3.Row]:
        return self._db.execute(
            f"SELECT status, artist, album, {_SOURCE_SQL} AS source, attempts,"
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
            where.append(_LINKED_LIKE)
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
    ) -> list[sqlite3.Row]:
        wsql, args = self._wants_where(statuses, source, text)
        sql = (
            "SELECT id, spotify_album_id, status, artist, album, year, track_count,"
            f" {_SOURCE_SQL} AS source,"
            " attempts, search_misses, note, grabbed_username, grabbed_dir,"
            " datetime(created_ts,'unixepoch','localtime') AS created,"
            " datetime(updated_ts,'unixepoch','localtime') AS upd"
            f" FROM wants{wsql}"
            f" ORDER BY {self._SORTS.get(sort, self._SORTS['updated'])}"
            " LIMIT ? OFFSET ?"
        )
        return self._db.execute(sql, [*args, limit, offset]).fetchall()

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

    def want_sources(self) -> list[str]:
        return [
            r[0]
            for r in self._db.execute(
                "SELECT DISTINCT kind FROM want_sources ORDER BY kind"
            )
        ]

    def park_source(self, kind: str, ref: str = "") -> int:
        """A source stopped wanting albums (playlist hunt off or forgotten, artist
        unfollowed, program paused): park its wanted wants that no other active source
        still wants (ACQ-3, ACQ-10)."""
        cur = self._db.execute(
            "UPDATE wants SET status='skipped', note=?, updated_ts=? WHERE status='wanted'"
            " AND id IN (SELECT want_id FROM want_sources WHERE kind=? AND ref=?)"
            " AND NOT EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
            f" AND NOT (s.kind=? AND s.ref=?) AND {_ACTIVE_SQL})",
            (domain.SOURCE_PARK_NOTE, int(time.time()), kind, ref, kind, ref),
        )
        self._db.commit()
        return cur.rowcount

    def resume_source(self, kind: str, ref: str = "") -> int:
        """A source wants albums again: the wants it links that were parked for lack of
        an active source return to the queue; user drops stay dropped."""
        n = self._unpark(
            "id IN (SELECT want_id FROM want_sources WHERE kind=? AND ref=?)", (kind, ref)
        )
        self._db.commit()
        return n


__all__ = ["ARTIST_SOURCE_KINDS", "Want", "WantsRepo"]
