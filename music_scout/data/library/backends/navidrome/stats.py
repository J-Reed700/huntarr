"""Navidrome overview statistics, pulse counts, and gap/lossy seeding queries.

Layer 2 — read-only SQLite queries against ``navidrome.db``.
"""
from __future__ import annotations

import time
from typing import Any

from music_scout.data.library.backends.navidrome_common import NavidromeSchema, connect


def overview(cfg: Any) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        subq = schema.album_totals_subquery()
        ll = schema.mf_lossless("mf")
        a_live = schema.album_live("a")
        mf_live = schema.mf_live("mf")
        mf_ad = schema.mf_added_ts("mf")
        has_art = schema.album_has_art("a")
        mb_a = schema.album_mbid("a")
        yr = schema.album_year("a")
        mf_fmt = schema.mf_format("mf")
        mf_gn = schema.mf_genre("mf")

        now = int(time.time())
        c24, c7, c30 = now - 86_400, now - 604_800, now - 2_592_000

        size_expr = "COALESCE(NULLIF(mf.size, 0), mf.duration * COALESCE(mf.bit_rate, 0) * 125, 0)"
        items, lossless, hours, est_bytes, a24, a7, a30 = conn.execute(
            f"SELECT COUNT(*),"
            f" COALESCE(SUM(CASE WHEN {ll} THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(mf.duration), 0) / 3600.0,"
            f" COALESCE(SUM({size_expr}), 0),"
            f" COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0)"
            f" FROM media_file mf WHERE {mf_live}",
            (c24, c7, c30),
        ).fetchone()

        albums_n, artists_n, noart, no_mbid = conn.execute(
            f"SELECT COUNT(*),"
            f" COUNT(DISTINCT a.album_artist),"
            f" COALESCE(SUM(CASE WHEN ({has_art}) = 0 THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(CASE WHEN {mb_a} = '' THEN 1 ELSE 0 END), 0)"
            f" FROM album a WHERE {a_live}"
        ).fetchone()

        incomplete, lossy_albums = conn.execute(
            f"SELECT"
            f" COALESCE(SUM(CASE WHEN cnt < expected_tracks THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(CASE WHEN ll = 0 THEN 1 ELSE 0 END), 0)"
            f" FROM ("
            f"   SELECT a.rowid,"
            f"          COUNT(mf.rowid) AS cnt,"
            f"          COALESCE(MAX(_at.expected_tracks), 0) AS expected_tracks,"
            f"          SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) AS ll"
            f"   FROM album a"
            f"   JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
            f"   {subq}"
            f"   WHERE {a_live}"
            f"   GROUP BY a.rowid"
            f" )"
        ).fetchone()

        formats = [
            {"format": (r[0] or "?").upper(), "count": r[1]}
            for r in conn.execute(
                f"SELECT {mf_fmt} AS f, COUNT(*) FROM media_file mf"
                f" WHERE {mf_live} GROUP BY f ORDER BY COUNT(*) DESC LIMIT 12"
            )
        ]
        added = {"24h": a24, "7d": a7, "30d": a30}
        timeline = [
            {"day": r[0], "count": r[1]}
            for r in conn.execute(
                f"SELECT date({mf_ad}, 'unixepoch', 'localtime') AS d, COUNT(*)"
                f" FROM media_file mf WHERE {mf_live} AND {mf_ad} > ?"
                f" GROUP BY d ORDER BY d",
                (c30,),
            )
        ]
        genres_list = [
            {"genre": r[0], "count": r[1]}
            for r in conn.execute(
                f"SELECT {mf_gn} AS g, COUNT(*) FROM media_file mf"
                f" WHERE {mf_live} AND {mf_gn} != ''"
                f" GROUP BY g ORDER BY COUNT(*) DESC LIMIT 15"
            )
        ]
        decades = [
            {"decade": r[0], "count": r[1]}
            for r in conn.execute(
                f"SELECT ({yr} / 10) * 10 AS dec, COUNT(*) FROM album a"
                f" WHERE {a_live} AND {yr} > 1900 GROUP BY dec ORDER BY dec"
            )
        ]
        recent = [
            dict(r)
            for r in conn.execute(
                f"SELECT a.rowid AS id, a.album_artist AS artist, a.name AS album,"
                f" {yr} AS year, COUNT(mf.rowid) AS tracks,"
                f" MAX({mf_ad}) AS added_ts"
                f" FROM album a"
                f" JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
                f" WHERE {a_live}"
                f" GROUP BY a.rowid ORDER BY added_ts DESC LIMIT 12"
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


def pulse_counts(cfg: Any) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        ll = schema.mf_lossless("mf")
        mf_ad = schema.mf_added_ts("mf")
        conn.execute("BEGIN")
        now = int(time.time())
        albums_n = conn.execute(
            f"SELECT COUNT(*) FROM album a WHERE {schema.album_live('a')}"
        ).fetchone()[0]
        items_n, lossless_n, a24, a7 = conn.execute(
            f"SELECT COUNT(*),"
            f"       COALESCE(SUM(CASE WHEN {ll} THEN 1 ELSE 0 END), 0),"
            f"       COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0),"
            f"       COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0)"
            f" FROM media_file mf WHERE {schema.mf_live('mf')}",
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


def gap_rows(
    cfg: Any,
    *,
    coverage: float | None = None,
    min_missing: int = 2,
    min_expected: int = 4,
    max_expected: int = 40,
) -> list[tuple[int, str, str, int, int, int]]:
    cov = cfg.owned_coverage if coverage is None else float(coverage)
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        subq = schema.album_totals_subquery()
        yr = schema.album_year("a")
        rows = conn.execute(
            f"SELECT a.rowid AS id, a.album_artist, a.name, {yr} AS year,"
            f"       COUNT(mf.rowid) AS have,"
            f"       COALESCE(MAX(_at.expected_tracks), 0) AS expected"
            f" FROM album a"
            f" JOIN media_file mf ON mf.album_id = a.id AND {schema.mf_live('mf')}"
            f" {subq}"
            f" WHERE {schema.album_live('a')}"
            f"   AND a.album_artist NOT IN ('', 'Various Artists')"
            f"   AND LOWER(a.album_artist) != 'various artists'"
            f"   AND a.name != ''"
            f" GROUP BY a.rowid"
            f" HAVING expected BETWEEN ? AND ?"
            f"    AND have * 1.0 / expected < ?"
            f"    AND expected - have >= ?"
            f" ORDER BY have * 1.0 / expected, a.rowid",
            (min_expected, max_expected, cov, min_missing),
        ).fetchall()
        return [
            (
                int(r["id"]),
                str(r["album_artist"]),
                str(r["name"]),
                int(r["year"] or 0),
                int(r["have"]),
                int(r["expected"]),
            )
            for r in rows
        ]
    finally:
        conn.close()


def lossy_rows(
    cfg: Any,
    *,
    min_tracks: int = 4,
) -> list[tuple[int, str, str, int, int]]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        ll = schema.mf_lossless("mf")
        yr = schema.album_year("a")
        rows = conn.execute(
            f"SELECT a.rowid AS id, a.album_artist, a.name, {yr} AS year,"
            f"       COUNT(mf.rowid) AS n"
            f" FROM album a"
            f" JOIN media_file mf ON mf.album_id = a.id AND {schema.mf_live('mf')}"
            f" WHERE {schema.album_live('a')}"
            f"   AND a.album_artist NOT IN ('', 'Various Artists')"
            f"   AND LOWER(a.album_artist) != 'various artists'"
            f"   AND a.name != ''"
            f" GROUP BY a.rowid"
            f" HAVING n >= ?"
            f"    AND SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = 0"
            f" ORDER BY n DESC, a.rowid",
            (min_tracks,),
        ).fetchall()
        return [
            (
                int(r["id"]),
                str(r["album_artist"]),
                str(r["name"]),
                int(r["year"] or 0),
                int(r["n"]),
            )
            for r in rows
        ]
    finally:
        conn.close()
