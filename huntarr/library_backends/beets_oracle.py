"""beets SQLite owned-library oracle and schema-safe SQL builders.

Layer 2 — strictly read-only SQLite snapshot against ``musiclibrary.db``
(WAL: safe while beets runs). Loads ``AlbumSnapshotRecord`` rows into
``IndexedLibraryOracle`` and closes the SQLite handle immediately in
``try/finally`` so callers never hold or touch a closed DB handle.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from huntarr.db import open_readonly_db
from huntarr.domain import LOSSLESS_SQL
from huntarr.library_backends.base import IndexedLibraryOracle
from huntarr.ports import AlbumSnapshotRecord


def has_items_column(conn: sqlite3.Connection, col: str) -> bool:
    """Return True when *col* exists on the beets ``items`` table."""
    return col in {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}


def album_totals_cte(has_disctotal: bool) -> str:
    """SQLite CTE computing per-album ``tracktotal`` across all discs, including
    an estimate for entirely absent discs when ``disctotal > present_discs``."""
    if not has_disctotal:
        return (
            "WITH disc_totals AS ("
            "  SELECT album_id, COALESCE(NULLIF(disc, 0), 1) AS d,"
            "         COALESCE(MAX(tracktotal), 0) AS disc_total"
            "  FROM items WHERE album_id IS NOT NULL"
            "  GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
            "), album_totals AS ("
            "  SELECT album_id, SUM(disc_total) AS tracktotal"
            "  FROM disc_totals GROUP BY album_id"
            ")"
        )
    return (
        "WITH disc_totals AS ("
        "  SELECT album_id, COALESCE(NULLIF(disc, 0), 1) AS d,"
        "         COUNT(id) AS disc_items,"
        "         COALESCE(MAX(tracktotal), 0) AS disc_total,"
        "         COALESCE(MAX(disctotal), 0) AS max_dt"
        "  FROM items WHERE album_id IS NOT NULL"
        "  GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
        "), album_disc_agg AS ("
        "  SELECT album_id,"
        "         SUM(disc_total) AS known_total,"
        "         SUM(disc_items) AS item_count,"
        "         COUNT(*) AS present_discs,"
        "         MAX(max_dt) AS disctotal"
        "  FROM disc_totals GROUP BY album_id"
        "), album_totals AS ("
        "  SELECT album_id,"
        "         CASE WHEN disctotal > 1 AND present_discs > 0 AND present_discs < disctotal THEN"
        "           MAX(known_total,"
        "               (CASE WHEN known_total > 0 THEN known_total ELSE item_count END)"
        "               + (disctotal - present_discs)"
        "                 * MAX(1, CAST(ROUND(1.0 * (CASE WHEN known_total > 0 THEN known_total ELSE item_count END) / present_discs) AS INTEGER)))"
        "         ELSE known_total END AS tracktotal"
        "  FROM album_disc_agg"
        ")"
    )


def album_total_subquery(conn_or_has_dt: sqlite3.Connection | bool) -> str:
    """Schema-safe ``LEFT JOIN (...) _at ON _at.album_id = a.id`` subquery
    exposing ``_at.expected_tracks`` for each album.

    Checks ``has_items_column(conn, "disctotal")`` when passed a SQLite
    connection so older beets DBs without ``items.disctotal`` never crash.
    """
    has_dt = (
        conn_or_has_dt
        if isinstance(conn_or_has_dt, bool)
        else has_items_column(conn_or_has_dt, "disctotal")
    )
    if not has_dt:
        return (
            "LEFT JOIN ("
            "  SELECT album_id, SUM(disc_total) AS expected_tracks"
            "  FROM ("
            "    SELECT album_id,"
            "           COALESCE(NULLIF(disc, 0), 1) AS d,"
            "           COALESCE(MAX(tracktotal), 0) AS disc_total"
            "    FROM items"
            "    WHERE album_id IS NOT NULL"
            "    GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
            "  )"
            "  GROUP BY album_id"
            ") _at ON _at.album_id = a.id"
        )
    return (
        "LEFT JOIN ("
        "  SELECT album_id,"
        "         CASE WHEN disctotal > 1 AND present_discs > 0 AND present_discs < disctotal THEN"
        "           MAX(known_total,"
        "               (CASE WHEN known_total > 0 THEN known_total ELSE item_count END)"
        "               + (disctotal - present_discs)"
        "                 * MAX(1, CAST(ROUND(1.0 * (CASE WHEN known_total > 0 THEN known_total ELSE item_count END) / present_discs) AS INTEGER)))"
        "         ELSE known_total END AS expected_tracks"
        "  FROM ("
        "    SELECT album_id,"
        "           SUM(disc_total) AS known_total,"
        "           SUM(disc_items) AS item_count,"
        "           COUNT(*) AS present_discs,"
        "           MAX(max_dt) AS disctotal"
        "    FROM ("
        "      SELECT album_id,"
        "             COALESCE(NULLIF(disc, 0), 1) AS d,"
        "             COUNT(id) AS disc_items,"
        "             COALESCE(MAX(tracktotal), 0) AS disc_total,"
        "             COALESCE(MAX(disctotal), 0) AS max_dt"
        "      FROM items"
        "      WHERE album_id IS NOT NULL"
        "      GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
        "    )"
        "    GROUP BY album_id"
        "  )"
        ") _at ON _at.album_id = a.id"
    )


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
