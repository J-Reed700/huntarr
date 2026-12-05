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
        cfg: Any = None,
    ) -> bool:
        """Insert if unseen. Returns True when new (or resurrected when resurrect=True)."""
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
        cur = self._db.execute(
            "INSERT INTO wants (spotify_album_id, artist, album, year,"
            " track_count, source, created_ts, updated_ts)"
            " VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(spotify_album_id) DO NOTHING",
            (spotify_album_id, artist, album, year, track_count, source, now, now),
        )
        if cur.rowcount > 0:
            self._db.commit()
            return True

        if track_count:
            self._db.execute(
                "UPDATE wants SET track_count=? WHERE spotify_album_id=?"
                " AND track_count IS NULL",
                (track_count, spotify_album_id),
            )
        if resurrect:
            cur = self._db.execute(
                "UPDATE wants SET status='wanted', attempts=0,"
                " search_misses=0, next_attempt_ts=0,"
                " grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL,"
                " drop_window_until=0, note='re-requested', updated_ts=?"
                " WHERE spotify_album_id=? AND status IN ('skipped','exhausted')",
                (now, spotify_album_id),
            )
            self._db.commit()
            return cur.rowcount > 0
        self._db.commit()
        return False

    def update_track_count(
        self, spotify_album_id: str, track_count: int | None
    ) -> None:
        if track_count:
            self._db.execute(
                "UPDATE wants SET track_count=? WHERE spotify_album_id=?"
                " AND track_count IS NULL",
                (track_count, spotify_album_id),
            )
            self._db.commit()

    def get_want(self, want_id: int) -> Want | None:
        row = self._db.execute(
            "SELECT * FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        return _row_to_want(row) if row else None

    def want_by_key(self, spotify_album_id: str) -> Want | None:
        row = self._db.execute(
            "SELECT * FROM wants WHERE spotify_album_id=?",
            (spotify_album_id,),
        ).fetchone()
        return _row_to_want(row) if row else None

    def want_row(self, want_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM wants WHERE id=?", (want_id,)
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
            "SELECT * FROM wants WHERE status IN ('wanted','grabbed')"
        ).fetchall()
        return [_row_to_want(r) for r in rows]

    def eligible_for_hunt(self, limit: int) -> list[Want]:
        now = int(time.time())
        rows = self._db.execute(
            "SELECT * FROM wants WHERE status='wanted'"
            " AND (next_attempt_ts <= ? OR drop_window_until > ?)"
            " ORDER BY CASE WHEN drop_window_until > ? THEN -1"
            "               WHEN source IN ('request','manual','drop') THEN 0"
            "               WHEN source='upgrade' THEN 3"
            "               WHEN source='gapfill' THEN 2"
            "               ELSE 1 END,"
            " priority, created_ts LIMIT ?",
            (now, now, now, limit),
        ).fetchall()
        return [_row_to_want(r) for r in rows]

    def eligible_for_ytmusic(self, min_misses: int, limit: int) -> list[Want]:
        """Return wanted non-upgrade items that already met the YouTube Music miss threshold."""
        if limit <= 0:
            return []
        now = int(time.time())
        rows = self._db.execute(
            "SELECT * FROM wants WHERE status='wanted'"
            " AND source != 'upgrade'"
            " AND search_misses >= ?"
            " AND (next_attempt_ts <= ? OR drop_window_until > ?)"
            " ORDER BY priority, search_misses DESC, created_ts LIMIT ?",
            (max(0, int(min_misses)), now, now, limit),
        ).fetchall()
        return [_row_to_want(r) for r in rows]

    def set_priority(self, spotify_album_id: str, priority: int) -> bool:
        cur = self._db.execute(
            "UPDATE wants SET priority=? WHERE spotify_album_id=?",
            (priority, spotify_album_id),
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
        self._db.execute(
            "UPDATE wants SET drop_window_until=?, next_attempt_ts=0 WHERE id=?",
            (int(time.time()) + seconds, want_id),
        )
        self._db.commit()

    def set_status(self, want_id: int, status: str, note: str = "") -> None:
        row = self._db.execute(
            "SELECT artist, album FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        self._db.execute(
            "UPDATE wants SET status=?, note=?, updated_ts=? WHERE id=?",
            (status, note, int(time.time()), want_id),
        )
        self._db.commit()
        if row and status in ("done", "exhausted", "skipped"):
            self._events.log_event(status, row["artist"], row["album"], note)

    def mark_grabbed(self, want_id: int, username: str, dir_: str) -> None:
        now = int(time.time())
        row = self._db.execute(
            "SELECT artist, album FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        self._db.execute(
            "UPDATE wants SET status='grabbed', attempts=attempts+1,"
            " grabbed_ts=?, grabbed_username=?, grabbed_dir=?, updated_ts=?"
            " WHERE id=?",
            (now, username, dir_, now, want_id),
        )
        self._db.execute(
            "INSERT INTO attempts (want_id, username, dir, ts) VALUES (?,?,?,?)",
            (want_id, username, dir_, now),
        )
        self._db.commit()
        if row:
            self._events.log_event("grab", row["artist"], row["album"], f"peer {username}")

    def revert_to_wanted(self, want_id: int, backoff_seconds: int) -> None:
        now = int(time.time())
        self._db.execute(
            "UPDATE wants SET status='wanted', next_attempt_ts=?, updated_ts=?,"
            " grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL"
            " WHERE id=?",
            (now + backoff_seconds, now, want_id),
        )
        self._db.commit()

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

    def requeue_exhausted(
        self,
        *,
        exclude_upgrades: bool = False,
        reset_searches: bool = False,
        max_search_misses: int | None = None,
        min_search_misses: int | None = None,
        source: str = "",
    ) -> int:
        """Atomically move ``exhausted`` wants back to ``wanted`` in one transaction.

        When *reset_searches* is False and *max_search_misses* is provided (e.g.
        ``search_miss_cap - 1``), clamps ``search_misses`` to that ceiling so
        ``reconcile()`` does not immediately re-exhaust them. When
        *min_search_misses* is also provided, raises non-upgrade search-exhausted
        wants (excluding grab-exhausted wants that had ``search_misses == 0``) to
        that floor so fallback providers trigger immediately.
        """
        now = int(time.time())
        args: list[Any] = []
        if reset_searches:
            misses_expr = "0"
        elif max_search_misses is not None and min_search_misses is not None:
            lo = max(0, int(min_search_misses))
            hi = max(lo, int(max_search_misses))
            misses_expr = (
                "CASE WHEN source='upgrade'"
                " THEN MIN(search_misses, ?)"
                " ELSE MIN(MAX(search_misses, ?), ?) END"
            )
            args.extend([hi, lo, hi])
        elif max_search_misses is not None:
            misses_expr = "MIN(search_misses, ?)"
            args.append(max(0, int(max_search_misses)))
        elif min_search_misses is not None:
            misses_expr = (
                "CASE WHEN source='upgrade'"
                " THEN search_misses ELSE MAX(search_misses, ?) END"
            )
            args.append(max(0, int(min_search_misses)))
        else:
            misses_expr = "search_misses"
        args.append(now)
        where = "status='exhausted'"
        if exclude_upgrades:
            where += " AND source != 'upgrade'"
        if source:
            where += " AND source = ?"
            args.append(source)
        with self._db.transaction():
            cur = self._db.execute(
                f"UPDATE wants SET status='wanted', next_attempt_ts=0, attempts=0,"
                f" search_misses={misses_expr},"
                f" grabbed_ts=NULL, grabbed_username=NULL, grabbed_dir=NULL,"
                f" parked_prev_status='', note='requeued exhausted via ui', updated_ts=?"
                f" WHERE {where}",
                args,
            )
            return cur.rowcount

    def rename_want_artist(self, old_name: str, new_name: str) -> int:
        """Sync open want artist names when an artist is re-matched in beets."""
        if not old_name or not new_name or old_name == new_name:
            return 0
        cur = self._db.execute(
            "UPDATE wants SET artist=?, updated_ts=?"
            " WHERE (artist=? OR TRIM(artist)=? COLLATE NOCASE)"
            " AND status IN ('wanted', 'grabbed', 'exhausted')",
            (new_name, int(time.time()), old_name, old_name.strip()),
        )
        self._db.commit()
        return cur.rowcount

    def want_id_by_key(self, spotify_album_id: str) -> int | None:
        row = self._db.execute(
            "SELECT id FROM wants WHERE spotify_album_id=?",
            (spotify_album_id,),
        ).fetchone()
        return row[0] if row else None

    def has_want(self, spotify_album_id: str) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM wants WHERE spotify_album_id=? LIMIT 1",
                (spotify_album_id,),
            ).fetchone()
            is not None
        )

    def source_active(self, source: str) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM wants WHERE source=? AND status != 'skipped' LIMIT 1",
                (source,),
            ).fetchone()
            is not None
        )

    def source_counts(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for source, status, n in self._db.execute(
            "SELECT source, status, COUNT(*) FROM wants GROUP BY source, status"
        ):
            group = (
                "playlist"
                if source.startswith("playlist:")
                else "release"
                if source.startswith("release:")
                else source
            )
            out.setdefault(group, {})[status] = out.get(group, {}).get(status, 0) + n
        return out

    def spotify_want_counts(self) -> dict[str, int]:
        return {
            r[0]: r[1]
            for r in self._db.execute(
                "SELECT status, COUNT(*) FROM wants"
                " WHERE source IN ('saved', 'saved_albums') OR source LIKE 'playlist:%'"
                " GROUP BY status"
            )
        }

    def playlist_want_counts(self) -> dict[str, dict[str, int]]:
        per: dict[str, dict[str, int]] = {}
        for src, status, n in self._db.execute(
            "SELECT source, status, COUNT(*) FROM wants"
            " WHERE source LIKE 'playlist:%' GROUP BY source, status"
        ):
            per.setdefault(src[9:], {})[status] = n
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
                " WHERE status IN ('wanted','grabbed') GROUP BY artist"
            )
        }

    def open_wants_count_for_artists(self, artists: list[str]) -> int:
        if not artists:
            return 0
        return self._db.chunked_count(
            "SELECT COUNT(*) FROM wants"
            " WHERE status IN ('wanted','grabbed','exhausted')"
            " AND artist IN ({ph})",
            artists,
        )

    def open_wants_count_for_keys(self, keys: list[str]) -> int:
        if not keys:
            return 0
        return self._db.chunked_count(
            "SELECT COUNT(*) FROM wants"
            " WHERE status IN ('wanted','grabbed','exhausted')"
            " AND spotify_album_id IN ({ph})",
            keys,
        )

    def wants_for_artists_and_keys(
        self, artists: list[str], keys: list[str]
    ) -> list[Want]:
        seen_ids: set[int] = set()
        out: list[Want] = []
        for col, vals in (("artist", artists), ("spotify_album_id", keys)):
            for r in self._db.chunked_rows(
                f"SELECT * FROM wants WHERE status IN ('wanted','grabbed','exhausted')"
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
        for r in self._db.chunked_rows(
            "SELECT id, spotify_album_id, status, attempts FROM wants"
            " WHERE spotify_album_id IN ({ph})",
            clean,
        ):
            out[r["spotify_album_id"]] = {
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
            clauses = ["status IN ('wanted','grabbed','exhausted')"]
            args: list[Any] = [int(time.time())]
            if artist_like != "%":
                clauses.append("artist LIKE ? ESCAPE '\\'")
                args.append(domain.escape_like(artist_like))
            if album_like != "%":
                clauses.append("album LIKE ? ESCAPE '\\'")
                args.append(domain.escape_like(album_like))
            if source_like and source_like != "%":
                clauses.append("source LIKE ? ESCAPE '\\'")
                args.append(domain.escape_like(source_like))
            where = " AND ".join(clauses)
            cur = self._db.execute(
                f"UPDATE wants SET status='skipped', updated_ts=? WHERE {where}",
                args,
            )
        else:
            cur = self._db.execute(
                "UPDATE wants SET status='skipped', updated_ts=?"
                " WHERE status IN ('wanted','grabbed','exhausted')"
                " AND artist LIKE ? AND album LIKE ? AND source LIKE ?",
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
            "SELECT id, artist FROM wants"
            " WHERE status IN ('wanted','grabbed','exhausted')"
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
        now = int(time.time())
        with self._db.transaction():
            n = 0
            if artists:
                n += self._db.chunked_exec(
                    "UPDATE wants SET parked_prev_status=status, status='skipped',"
                    " updated_ts=?, note=?"
                    " WHERE status IN ('wanted','grabbed','exhausted')"
                    " AND artist IN ({ph})",
                    (now, note),
                    artists,
                )
            if keys:
                n += self._db.chunked_exec(
                    "UPDATE wants SET parked_prev_status=status, status='skipped',"
                    " updated_ts=?, note=?"
                    " WHERE status IN ('wanted','grabbed','exhausted')"
                    " AND spotify_album_id IN ({ph})",
                    (now, note),
                    keys,
                )
            return n

    def restore_parked(self, note: str) -> int:
        cur = self._db.execute(
            "UPDATE wants"
            " SET status = CASE WHEN parked_prev_status != '' THEN parked_prev_status ELSE 'wanted' END,"
            "     parked_prev_status = '',"
            "     updated_ts = ?,"
            "     note = ''"
            " WHERE status = 'skipped' AND note = ?",
            (int(time.time()), note),
        )
        self._db.commit()
        return cur.rowcount

    def recent_open(self, limit: int) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT status, artist, album, source, attempts,"
            " datetime(updated_ts,'unixepoch','localtime') AS upd"
            " FROM wants WHERE status != 'done'"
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
            where.append("source LIKE ? ESCAPE '\\'")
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
            "SELECT id, spotify_album_id, status, artist, album, year, track_count, source,"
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
                "SELECT DISTINCT CASE WHEN source LIKE 'playlist:%' THEN 'playlist'"
                " WHEN source LIKE 'release:%' THEN 'release' ELSE source END AS s"
                " FROM wants ORDER BY s"
            )
        ]

    def set_source_status(
        self, source: str, from_status: str, to_status: str
    ) -> int:
        cur = self._db.execute(
            "UPDATE wants SET status=?, updated_ts=? WHERE status=?"
            " AND source = ?",
            (to_status, int(time.time()), from_status, source),
        )
        self._db.commit()
        return cur.rowcount


__all__ = ["Want", "WantsRepo"]
