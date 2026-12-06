"""Wants and their identity: asking for an album (one want per album, its other keys
kept as aliases), finding a want by id or key, and correcting its fields and priority.

Layer 2 — operates on ``StateDB``, links sources via ``SourcesRepo`` and logs a
blocked request via ``EventsRepo``.
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from huntarr import blocklist as _blocklist
from huntarr import domain
from huntarr.repos.base import StateDB
from huntarr.repos.events import EventsRepo
from huntarr.repos.sources import SourcesRepo
from huntarr.repos.want_rows import (
    ID_BY_KEY_SQL,
    OPEN_SQL,
    UNCLAIM_SQL,
    WANTS_SQL,
    Want,
    hunt_afresh,
    row_identity,
    row_to_want,
)

if TYPE_CHECKING:
    from huntarr.config import HuntarrConfig

_UNSET = object()


class WantsRepo:
    """Persistence for ``wants`` rows and ``want_aliases``: creation, lookup, edits."""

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
                    f"UPDATE wants SET status='wanted', {hunt_afresh()}, next_attempt_ts=0,"
                    f" {UNCLAIM_SQL}, drop_window_until=0, note='re-requested', updated_ts=?"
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
            f" WHERE status IN ({OPEN_SQL}) AND ({' OR '.join(f'{col}=?' for col in known)})"
            " ORDER BY ident_rgid=? DESC, id",
            (*known.values(), ident.rgid),
        )
        return next((r["id"] for r in rows if ident.matches(row_identity(r))), None)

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
                f"UPDATE wants SET track_count=? WHERE id=({ID_BY_KEY_SQL})"
                " AND track_count IS NULL",
                (track_count, spotify_album_id, spotify_album_id),
            )

    def get_want(self, want_id: int) -> Want | None:
        row = self._db.execute(
            f"{WANTS_SQL} WHERE id=?", (want_id,)
        ).fetchone()
        return row_to_want(row) if row else None

    def want_by_key(self, spotify_album_id: str) -> Want | None:
        want_id = self.want_id_by_key(spotify_album_id)
        return None if want_id is None else self.get_want(want_id)

    def want_id_by_key(self, spotify_album_id: str) -> int | None:
        """The want for a key: the key it was created under, or an alias."""
        row = self._db.execute(
            ID_BY_KEY_SQL, (spotify_album_id, spotify_album_id)
        ).fetchone()
        return row[0] if row else None

    def has_want(self, spotify_album_id: str) -> bool:
        return self.want_id_by_key(spotify_album_id) is not None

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

    def set_priority(self, spotify_album_id: str, priority: int) -> bool:
        cur = self._db.execute(
            f"UPDATE wants SET priority=? WHERE id=({ID_BY_KEY_SQL})",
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


__all__ = ["WantsRepo"]
