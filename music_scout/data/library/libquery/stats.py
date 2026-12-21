"""Library aggregate stats & pipeline candidate queries (overview, pulse, gaps, lossy).

Layer 2 — strictly read-only SQLite access via ``music_scout.libquery_common``.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.data.library.libquery.common import (
    LOSSLESS_EXPR,
    album_total_subquery,
    connect,
)
from music_scout.infra.ttl_cache import TTLCache

_STATS_CACHE = TTLCache(max_keys=16)
_STATS_CACHE_TTL = 120.0
_CACHE_SIZE_THRESHOLD = 1_000_000


def _db_fingerprint(cfg: MusicScoutConfig) -> tuple[str, int, int] | None:
    try:
        st = Path(cfg.beets_db).stat()
    except OSError:
        return None
    if st.st_size < _CACHE_SIZE_THRESHOLD:
        return None
    return (str(cfg.beets_db), st.st_mtime_ns, st.st_size)


def overview(cfg: MusicScoutConfig) -> dict[str, Any]:
    fp = _db_fingerprint(cfg)
    if fp is not None:
        return _STATS_CACHE.get(("overview", *fp), _STATS_CACHE_TTL, lambda: _compute_overview(cfg))
    return _compute_overview(cfg)


def _compute_overview(cfg: MusicScoutConfig) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        subq = album_total_subquery(conn)
        now = time.time()
        c24, c7, c30 = now - 86_400, now - 604_800, now - 2_592_000

        items, lossless, hours, est_bytes, a24, a7, a30 = conn.execute(
            f"SELECT COUNT(*),"
            f" COALESCE(SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(length), 0) / 3600.0,"
            f" COALESCE(SUM(length * bitrate / 8.0), 0),"
            f" COALESCE(SUM(CASE WHEN added > ? THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(CASE WHEN added > ? THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(CASE WHEN added > ? THEN 1 ELSE 0 END), 0)"
            f" FROM items i",
            (c24, c7, c30),
        ).fetchone()

        albums_n, artists_n, noart, no_mbid = conn.execute(
            "SELECT COUNT(*),"
            " COUNT(DISTINCT albumartist),"
            " COALESCE(SUM(CASE WHEN artpath IS NULL OR artpath = '' OR artpath = X'' THEN 1 ELSE 0 END), 0),"
            " COALESCE(SUM(CASE WHEN mb_albumid IS NULL OR mb_albumid = '' THEN 1 ELSE 0 END), 0)"
            " FROM albums"
        ).fetchone()

        incomplete, lossy_albums = conn.execute(
            f"SELECT"
            f" COALESCE(SUM(CASE WHEN cnt < expected_tracks THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(CASE WHEN ll = 0 THEN 1 ELSE 0 END), 0)"
            f" FROM ("
            f"   SELECT a.id,"
            f"          COUNT(i.id) AS cnt,"
            f"          COALESCE(MAX(_at.expected_tracks), 0) AS expected_tracks,"
            f"          SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END) AS ll"
            f"   FROM albums a"
            f"   JOIN items i ON i.album_id = a.id"
            f"   {subq}"
            f"   GROUP BY a.id"
            f" )"
        ).fetchone()

        formats = [
            {"format": (r[0] or "?").upper(), "count": r[1]}
            for r in conn.execute(
                "SELECT format, COUNT(*) FROM items GROUP BY UPPER(format)"
                " ORDER BY COUNT(*) DESC LIMIT 12"
            )
        ]
        added = {"24h": a24, "7d": a7, "30d": a30}
        timeline = [
            {"day": r[0], "count": r[1]}
            for r in conn.execute(
                "SELECT date(added,'unixepoch','localtime') AS d, COUNT(*) FROM items"
                " WHERE added > ? GROUP BY d ORDER BY d",
                (c30,),
            )
        ]
        genres_list = [
            {"genre": r[0], "count": r[1]}
            for r in conn.execute(
                "SELECT genre, COUNT(*) FROM items WHERE genre != '' GROUP BY genre"
                " ORDER BY COUNT(*) DESC LIMIT 15"
            )
        ]
        decades = [
            {"decade": r[0], "count": r[1]}
            for r in conn.execute(
                "SELECT (year/10)*10 AS dec, COUNT(*) FROM albums WHERE year > 1900"
                " GROUP BY dec ORDER BY dec"
            )
        ]
        recent = [
            dict(r)
            for r in conn.execute(
                "SELECT a.id, a.albumartist AS artist, a.album, a.year,"
                " COUNT(i.id) AS tracks, MAX(i.added) AS added_ts"
                " FROM albums a JOIN items i ON i.album_id=a.id"
                " GROUP BY a.id ORDER BY added_ts DESC LIMIT 12"
            )
        ]
    finally:
        conn.close()

    return {
        "items": items,
        "albums": albums_n,
        "artists": artists_n,
        "lossless": lossless,
        "lossless_pct": round(100.0 * lossless / items, 1) if items else 0,
        "hours": round(hours, 1),
        "est_bytes": int(est_bytes),
        "formats": formats,
        "added": added,
        "timeline": timeline,
        "incomplete_albums": incomplete,
        "no_art_albums": noart,
        "lossy_albums": lossy_albums,
        "no_mbid_albums": no_mbid,
        "genres": genres_list,
        "decades": decades,
        "recent": recent,
    }


def gap_rows(
    cfg: MusicScoutConfig,
    *,
    coverage: float | None = None,
    min_missing: int = 2,
    min_expected: int = 4,
    max_expected: int = 40,
) -> list[tuple[int, str, str, int, int, int]]:
    """Incomplete albums in beets: ``(id, artist, album, year, have, expected)``."""
    cov = cfg.owned_coverage if coverage is None else float(coverage)
    conn = connect(cfg)
    try:
        subq = album_total_subquery(conn)
        rows = conn.execute(
            f"SELECT a.id, a.albumartist, a.album, COALESCE(a.year, 0) AS year,"
            f"       COUNT(i.id) AS have,"
            f"       COALESCE(MAX(_at.expected_tracks), 0) AS expected"
            f" FROM albums a"
            f" JOIN items i ON i.album_id = a.id"
            f" {subq}"
            f" WHERE a.albumartist NOT IN ('', 'Various Artists')"
            f"   AND LOWER(a.albumartist) != 'various artists'"
            f"   AND a.album != ''"
            f" GROUP BY a.id"
            f" HAVING expected BETWEEN ? AND ?"
            f"    AND have * 1.0 / expected < ?"
            f"    AND expected - have >= ?"
            f" ORDER BY have * 1.0 / expected, a.id",
            (min_expected, max_expected, cov, min_missing),
        ).fetchall()
        return [
            (
                int(r["id"]),
                str(r["albumartist"]),
                str(r["album"]),
                int(r["year"] or 0),
                int(r["have"]),
                int(r["expected"]),
            )
            for r in rows
        ]
    finally:
        conn.close()


def lossy_rows(
    cfg: MusicScoutConfig,
    *,
    min_tracks: int = 4,
) -> list[tuple[int, str, str, int, int]]:
    """Zero-lossless albums in beets: ``(id, artist, album, year, n)``."""
    conn = connect(cfg)
    try:
        rows = conn.execute(
            f"SELECT a.id, a.albumartist, a.album, COALESCE(a.year, 0) AS year,"
            f"       COUNT(i.id) AS n"
            f" FROM albums a"
            f" JOIN items i ON i.album_id = a.id"
            f" WHERE a.albumartist NOT IN ('', 'Various Artists')"
            f"   AND LOWER(a.albumartist) != 'various artists'"
            f"   AND a.album != ''"
            f" GROUP BY a.id"
            f" HAVING n >= ?"
            f"    AND SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END) = 0"
            f" ORDER BY n DESC, a.id",
            (min_tracks,),
        ).fetchall()
        return [
            (
                int(r["id"]),
                str(r["albumartist"]),
                str(r["album"]),
                int(r["year"] or 0),
                int(r["n"]),
            )
            for r in rows
        ]
    finally:
        conn.close()


def pulse_counts(cfg: MusicScoutConfig) -> dict[str, Any]:
    """Lightweight library counters for the Dashboard pulse endpoint."""
    fp = _db_fingerprint(cfg)
    if fp is not None:
        return _STATS_CACHE.get(("pulse", *fp), _STATS_CACHE_TTL, lambda: _compute_pulse_counts(cfg))
    return _compute_pulse_counts(cfg)


def _compute_pulse_counts(cfg: MusicScoutConfig) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        conn.execute("BEGIN")
        now = time.time()
        albums_n = conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        items_n, lossless_n, a24, a7 = conn.execute(
            f"SELECT COUNT(*),"
            f"       COALESCE(SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END), 0),"
            f"       COALESCE(SUM(CASE WHEN added > ? THEN 1 ELSE 0 END), 0),"
            f"       COALESCE(SUM(CASE WHEN added > ? THEN 1 ELSE 0 END), 0)"
            f" FROM items i",
            (now - 86_400, now - 604_800),
        ).fetchone()
        return {
            "albums": int(albums_n or 0),
            "items": int(items_n or 0),
            "lossless_pct": round(100.0 * (lossless_n or 0) / items_n, 1) if items_n else 0.0,
            "added_24h": int(a24 or 0),
            "added_7d": int(a7 or 0),
        }
    finally:
        conn.close()


__all__ = ["gap_rows", "lossy_rows", "overview", "pulse_counts"]
