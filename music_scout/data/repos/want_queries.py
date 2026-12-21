"""Read models over the wants: the API's filtered, sorted pages and single rows,
status maps for cached Spotify rows, open-want counts and lists for the CLI,
reconcile and library views.

Layer 2 — read-only over ``StateDB``.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from music_scout.core import domain
from music_scout.data.repos.base import StateDB
from music_scout.data.repos.sources import (
    ACTIVE_WANT_SQL,
    LINKED_LIKE_SQL,
    ORIGIN_LABEL_SQL,
)
from music_scout.data.repos.want_rows import (
    API_COLUMNS_SQL,
    OPEN_SQL,
    WANTS_SQL,
    Want,
    api_row,
    ids_for_keys,
    row_to_want,
)

_SORTS = {
    "updated": "updated_ts DESC",
    "created": "created_ts DESC",
    "artist": "artist COLLATE NOCASE, album COLLATE NOCASE",
    "attempts": "attempts DESC, updated_ts DESC",
    "status": "status, updated_ts DESC",
}


class WantQueriesRepo:
    """Queries over ``wants`` that write nothing."""

    def __init__(self, db: StateDB) -> None:
        self._db = db

    def want_row(self, want_id: int) -> dict[str, Any] | None:
        row = self._db.execute(
            f"SELECT *, {API_COLUMNS_SQL} FROM wants WHERE id=?", (want_id,)
        ).fetchone()
        return api_row(row) if row else None

    def all_open(self) -> list[Want]:
        rows = self._db.execute(
            f"{WANTS_SQL} WHERE status IN ({OPEN_SQL})"
        ).fetchall()
        return [row_to_want(r) for r in rows]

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
                f" WHERE status IN ({OPEN_SQL}) GROUP BY artist"
            )
        }

    def open_wants_count_for_artists(self, artists: list[str]) -> int:
        if not artists:
            return 0
        return self._db.chunked_count(
            "SELECT COUNT(*) FROM wants"
            f" WHERE status IN ({OPEN_SQL})"
            " AND artist IN ({ph})",
            artists,
        )

    def open_wants_count_for_keys(self, keys: list[str]) -> int:
        if not keys:
            return 0
        return self._db.chunked_count(
            f"SELECT COUNT(*) FROM wants WHERE status IN ({OPEN_SQL}) AND id IN ({{ph}})",
            ids_for_keys(self._db, keys),
        )

    def open_wants_only_from(self, kinds: tuple[str, ...]) -> list[Want]:
        """Open wants that sources of ``kinds`` alone want."""
        ph = ",".join("?" * len(kinds))
        rows = self._db.execute(
            f"{WANTS_SQL} WHERE status IN ({OPEN_SQL})"
            " AND EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id)"
            " AND NOT EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
            f"  AND s.kind NOT IN ({ph}))",
            kinds,
        ).fetchall()
        return [row_to_want(r) for r in rows]

    def wants_for_artists_and_keys(
        self, artists: list[str], keys: list[str]
    ) -> list[Want]:
        seen_ids: set[int] = set()
        out: list[Want] = []
        for col, vals in (("artist", artists), ("id", ids_for_keys(self._db, keys))):
            for r in self._db.chunked_rows(
                f"{WANTS_SQL} WHERE status IN ({OPEN_SQL})"
                f" AND {col} IN ({{ph}})",
                vals,
            ):
                if r["id"] not in seen_ids:
                    seen_ids.add(r["id"])
                    out.append(row_to_want(r))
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

    def recent_open(self, limit: int) -> list[sqlite3.Row]:
        """The open wants (wanted, grabbed, exhausted) changed most recently, for
        ``music-scout status``; dropped and finished ones are not listed."""
        return self._db.execute(
            f"SELECT status, artist, album, {ORIGIN_LABEL_SQL} AS source, attempts,"
            " datetime(updated_ts,'unixepoch','localtime') AS upd"
            f" FROM wants WHERE status IN ({OPEN_SQL})"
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
            f" {API_COLUMNS_SQL},"
            " attempts, search_misses, note, grabbed_username, grabbed_dir,"
            " datetime(created_ts,'unixepoch','localtime') AS created,"
            " datetime(updated_ts,'unixepoch','localtime') AS upd"
            f" FROM wants{wsql}"
            f" ORDER BY {_SORTS.get(sort, _SORTS['updated'])}"
            " LIMIT ? OFFSET ?"
        )
        return [api_row(r) for r in self._db.execute(sql, [*args, limit, offset])]

    def grabbed_dir_pairs(self) -> list[tuple[str, str]]:
        """Distinct ``(grabbed_username, grabbed_dir)`` pairs across all grabbed wants."""
        rows = self._db.execute(
            "SELECT DISTINCT grabbed_username, grabbed_dir"
            " FROM wants WHERE status = 'grabbed'"
        ).fetchall()
        return [(str(r[0] or ""), str(r[1] or "")) for r in rows]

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


__all__ = ["WantQueriesRepo"]
