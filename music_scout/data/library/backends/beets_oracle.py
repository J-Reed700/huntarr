"""beets SQLite owned-library oracle and schema-safe SQL builders.

Layer 2 — strictly read-only SQLite snapshot against ``musiclibrary.db``
(WAL: safe while beets runs). Loads ``AlbumSnapshotRecord`` rows into
``IndexedLibraryOracle`` and closes the SQLite handle immediately in
``try/finally`` so callers never hold or touch a closed DB handle.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from music_scout.core.domain import LOSSLESS_SQL
from music_scout.core.ports import AlbumSnapshotRecord
from music_scout.data.library.backends.base import IndexedLibraryOracle
from music_scout.data.library.libquery.common import (
    album_total_subquery,
    album_totals_cte,
    has_items_column,
)
from music_scout.infra.db import open_readonly_db


class BeetsLibrary(IndexedLibraryOracle):
    """Read-only owned-library oracle loaded from a beets ``musiclibrary.db``."""

    def __init__(self, db_path: Path) -> None:
        conn = open_readonly_db(db_path, timeout=15.0)
        try:
            records = self._load_records(conn)
        finally:
            conn.close()
        super().__init__(records)

    @staticmethod
    def _load_records(conn: sqlite3.Connection) -> list[AlbumSnapshotRecord]:
        has_dt = has_items_column(conn, "disctotal")
        cte = album_totals_cte(has_dt)
        rows = conn.execute(
            f"{cte} "
            f"SELECT a.id, a.albumartist, a.album, a.mb_releasegroupid,"
            f"       COUNT(i.id) AS item_count,"
            f"       COALESCE(MAX(at.tracktotal), 0) AS tracktotal,"
            f"       SUM(CASE WHEN UPPER(COALESCE(i.format, '')) IN {LOSSLESS_SQL}"
            f"           THEN 1 ELSE 0 END) AS lossless_count"
            f" FROM albums a"
            f" LEFT JOIN items i ON i.album_id = a.id"
            f" LEFT JOIN album_totals at ON at.album_id = a.id"
            f" GROUP BY a.id"
        ).fetchall()

        return [
            AlbumSnapshotRecord(
                album_id=int(album_id),
                artist=artist or "",
                album=album or "",
                rgid=rgid or "",
                item_count=int(items or 0),
                tracktotal=int(tracktotal or 0),
                lossless_count=int(lossless or 0),
            )
            for album_id, artist, album, rgid, items, tracktotal, lossless in rows
        ]


__all__ = [
    "BeetsLibrary",
    "album_total_subquery",
    "album_totals_cte",
    "has_items_column",
]
