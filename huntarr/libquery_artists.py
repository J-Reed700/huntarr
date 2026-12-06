"""Artist browse queries: the faceted artist list, its names and groups,
and one artist's albums.

Layer 2 — strictly read-only SQLite access via ``huntarr.libquery_common``.
"""
from __future__ import annotations

import time
from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.domain import escape_like
from huntarr.libquery_common import (
    ADDED_WINDOWS,
    LOSSLESS_EXPR,
    album_select,
    album_total_subquery,
    chunked_in,
    connect,
    has_items_column,
    split_filters,
)

_ARTIST_SELECT = f"""
SELECT a.albumartist AS name, COUNT(DISTINCT a.id) AS albums,
       COUNT(i.id) AS tracks, MAX(i.added) AS last_added,
       CAST(SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END) AS REAL)/MAX(COUNT(i.id),1) AS lossless_share,
       MIN(NULLIF(a.year,0)) AS first_year, MAX(a.year) AS last_year,
       COALESCE(MAX(NULLIF(a.mb_albumartistid, '')), '') AS mbid,
       MIN(tg.genre) AS genre,
       COUNT(DISTINCT CASE WHEN a.mb_albumid IS NULL OR a.mb_albumid = '' THEN a.id END) AS albums_nombid,
       COALESCE(SUM(i.length),0) AS length
FROM albums a LEFT JOIN items i ON i.album_id = a.id
LEFT JOIN top_genre tg ON tg.albumartist = a.albumartist
"""

_TOP_GENRE_CTE = """WITH top_genre AS (
  SELECT albumartist, genre FROM (
    SELECT albumartist, genre, ROW_NUMBER() OVER (PARTITION BY albumartist ORDER BY COUNT(*) DESC, genre) AS rn
    FROM albums WHERE genre != '' GROUP BY albumartist, genre)
  WHERE rn = 1)
"""

_ARTIST_SORTS = {
    "name": "name COLLATE NOCASE",
    "albums": "albums DESC, name COLLATE NOCASE",
    "tracks": "tracks DESC",
    "added": "last_added DESC",
    "quality": "lossless_share ASC, name COLLATE NOCASE",
    "year": "first_year ASC, name COLLATE NOCASE",
    "newest": "last_year DESC, name COLLATE NOCASE",
    "genre": "genre COLLATE NOCASE, name COLLATE NOCASE",
    "length": "length DESC",
}


def _artist_clauses(
    *,
    q: str = "",
    letter: str = "",
    genre: str = "",
    decade=None,
    filt: str = "",
    added: str = "",
    min_albums=None,
    max_albums=None,
    names_in: list | None = None,
    names_not_in: list | None = None,
    has_disctotal: bool = True,
) -> tuple[str, list[Any]]:
    where: list[str] = ["a.albumartist != ''"]
    having: list[str] = []
    args: list[Any] = []
    hargs: list[Any] = []

    if q:
        where.append("a.albumartist LIKE ? ESCAPE '\\'")
        args.append(f"%{escape_like(q)}%")
    if letter:
        if letter == "#":
            where.append("NOT (UPPER(SUBSTR(a.albumartist,1,1)) BETWEEN 'A' AND 'Z')")
        else:
            where.append("UPPER(SUBSTR(a.albumartist,1,1)) = ?")
            args.append(letter.upper()[:1])
    if genre:
        if genre == "__none__":
            having.append("MIN(tg.genre) IS NULL")
        else:
            where.append("a.albumartist IN (SELECT albumartist FROM albums WHERE genre = ?)")
            args.append(genre)
    if decade:
        where.append("a.albumartist IN (SELECT albumartist FROM albums WHERE year >= ? AND year < ?)")
        args.extend([decade, decade + 10])
    if added in ADDED_WINDOWS:
        having.append("MAX(i.added) > ?")
        hargs.append(time.time() - ADDED_WINDOWS[added])
    if names_in is not None:
        clause, cargs = chunked_in("a.albumartist", list(names_in), negate=False)
        where.append(clause)
        args.extend(cargs)
    if names_not_in:
        clause, cargs = chunked_in("a.albumartist", list(names_not_in), negate=True)
        where.append(clause)
        args.extend(cargs)

    for f in split_filters(filt):
        if f == "lossy":
            having.append(
                f"SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END) = 0"
                f" AND COUNT(i.id) > 0"
            )
        elif f == "lossless":
            having.append(
                f"SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END) = COUNT(i.id)"
                f" AND COUNT(i.id) > 0"
            )
        elif f == "mixed":
            having.append(
                f"SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END)"
                f" BETWEEN 1 AND COUNT(i.id)-1"
            )
        elif f == "one_album":
            having.append("COUNT(DISTINCT a.id) = 1")
        elif f == "one_track":
            having.append("COUNT(i.id) = 1")
        elif f == "nombid":
            having.append(
                "COUNT(DISTINCT CASE WHEN a.mb_albumid IS NULL OR a.mb_albumid = ''"
                " THEN a.id END) > 0"
            )
        elif f == "noartistid":
            where.append(
                "a.albumartist IN (SELECT DISTINCT albumartist FROM albums"
                " WHERE mb_albumartistid IS NULL OR mb_albumartistid = '')"
            )
        elif f == "nogenre":
            having.append("MIN(tg.genre) IS NULL")
        elif f == "incomplete":
            subq = album_total_subquery(has_disctotal).replace("a.id", "a2.id")
            where.append(
                f"a.albumartist IN ("
                f"  SELECT DISTINCT a2.albumartist FROM albums a2"
                f"  LEFT JOIN items i2 ON i2.album_id = a2.id"
                f"  {subq}"
                f"  GROUP BY a2.id"
                f"  HAVING COUNT(i2.id) < COALESCE(MAX(_at.expected_tracks), 0)"
                f")"
            )

    if min_albums is not None:
        having.append("COUNT(DISTINCT a.id) >= ?")
        hargs.append(int(min_albums))
    if max_albums is not None:
        having.append("COUNT(DISTINCT a.id) <= ?")
        hargs.append(int(max_albums))

    sql = (
        _TOP_GENRE_CTE
        + _ARTIST_SELECT
        + " WHERE "
        + " AND ".join(where)
        + " GROUP BY a.albumartist"
    )
    if having:
        sql += " HAVING " + " AND ".join(having)
    return sql, args + hargs


def artists(
    cfg: HuntarrConfig,
    *,
    q: str = "",
    offset: int = 0,
    limit: int = 100,
    sort: str = "name",
    letter: str = "",
    genre: str = "",
    decade: int | None = None,
    filt: str = "",
    added: str = "",
    min_albums: int | None = None,
    max_albums: int | None = None,
    names_in: list | None = None,
    names_not_in: list | None = None,
) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        sql, args = _artist_clauses(
            q=q, letter=letter, genre=genre, decade=decade, filt=filt,
            added=added, min_albums=min_albums, max_albums=max_albums,
            names_in=names_in, names_not_in=names_not_in, has_disctotal=has_dt,
        )
        total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
        rows = [
            dict(r)
            for r in conn.execute(
                f"{sql} ORDER BY {_ARTIST_SORTS.get(sort, _ARTIST_SORTS['name'])}"
                f" LIMIT ? OFFSET ?",
                [*args, limit, offset],
            )
        ]
    finally:
        conn.close()
    for r in rows:
        r["lossless_share"] = round(r["lossless_share"] or 0, 3)
        r["hours"] = round((r.pop("length", 0) or 0) / 3600, 1)
    return {"total": total, "artists": rows}


def artist_names(cfg: HuntarrConfig, cap: int = 5000, **kw) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        sql, args = _artist_clauses(has_disctotal=has_dt, **kw)
        total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT name, albums, tracks FROM ({sql}) ORDER BY name COLLATE NOCASE LIMIT ?",
            [*args, cap],
        ).fetchall()
    finally:
        conn.close()
    return {
        "total": total,
        "capped": total > cap,
        "artists": [
            {"name": r[0], "albums": r[1], "tracks": r[2]} for r in rows
        ],
    }


_ARTIST_GROUP_KEYS = {
    "genre": "COALESCE(genre, '(no genre)')",
    "decade": "CASE WHEN first_year > 0 THEN (first_year/10)*10 ELSE 0 END",
    "quality": (
        "CASE WHEN lossless_share >= 1 THEN 'lossless'"
        " WHEN lossless_share > 0 THEN 'mixed' ELSE 'lossy' END"
    ),
    "letter": (
        "CASE WHEN UPPER(SUBSTR(name,1,1)) BETWEEN 'A' AND 'Z'"
        " THEN UPPER(SUBSTR(name,1,1)) ELSE '#' END"
    ),
    "size": (
        "CASE WHEN albums >= 10 THEN '10+ albums'"
        " WHEN albums >= 4 THEN '4-9 albums'"
        " WHEN albums >= 2 THEN '2-3 albums' ELSE '1 album' END"
    ),
}


def artist_groups(
    cfg: HuntarrConfig, by: str = "genre", limit: int = 400, **kw
) -> dict[str, Any]:
    key = _ARTIST_GROUP_KEYS.get(by)
    if not key:
        return {"by": by, "groups": [], "error": "unknown group key"}
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        sql, args = _artist_clauses(has_disctotal=has_dt, **kw)
        rows = conn.execute(
            f"SELECT {key} AS k, COUNT(*) AS artists, SUM(albums) AS albums,"
            f" SUM(tracks) AS tracks, ROUND(AVG(lossless_share),3), SUM(length)"
            f" FROM ({sql}) GROUP BY k ORDER BY artists DESC, k LIMIT ?",
            [*args, limit],
        ).fetchall()
    finally:
        conn.close()
    return {
        "by": by,
        "groups": [
            {
                "key": str(r[0]),
                "artists": r[1],
                "albums": r[2] or 0,
                "tracks": r[3] or 0,
                "lossless_share": r[4] or 0,
                "hours": round((r[5] or 0) / 3600, 1),
            }
            for r in rows
        ],
    }


def artist(cfg: HuntarrConfig, name: str) -> dict[str, Any] | None:
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        rows = [
            dict(r)
            for r in conn.execute(
                album_select(has_dt) + " WHERE a.albumartist = ? GROUP BY a.id"
                " ORDER BY a.year, a.album COLLATE NOCASE",
                (name,),
            )
        ]
        if not rows:
            return None
        genres_list = [
            r[0]
            for r in conn.execute(
                "SELECT genre FROM items WHERE albumartist=? AND genre != ''"
                " GROUP BY genre ORDER BY COUNT(*) DESC LIMIT 6",
                (name,),
            )
        ]
        tracks_cnt, hours = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(length),0)/3600.0 FROM items WHERE albumartist=?",
            (name,),
        ).fetchone()
    finally:
        conn.close()
    for r in rows:
        r["coverage"] = round(r["coverage"] or 0, 3)
        r["lossless_share"] = round(r["lossless_share"] or 0, 3)
    return {
        "name": name,
        "albums": rows,
        "genres": genres_list,
        "tracks": tracks_cnt,
        "hours": round(hours, 1),
        "mbid": next(
            (r["mb_albumartistid"] for r in rows if r.get("mb_albumartistid")),
            "",
        ),
    }


__all__ = [
    "artist",
    "artist_groups",
    "artist_names",
    "artists",
]
