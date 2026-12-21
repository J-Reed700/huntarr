"""Artist browse queries: the faceted artist list, its names and groups,
and one artist's albums.

Layer 2 — strictly read-only SQLite access via ``music_scout.libquery_common``.
"""
from __future__ import annotations

from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.data.library.backends.sql_helpers import (
    ArtistSqlDialect,
    build_artist_clauses,
)
from music_scout.data.library.libquery.common import (
    LOSSLESS_EXPR,
    album_select,
    album_total_subquery,
    connect,
    has_items_column,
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


def _beets_artist_dialect(has_disctotal: bool) -> ArtistSqlDialect:
    subq = album_total_subquery(has_disctotal).replace("a.id", "a2.id")
    return ArtistSqlDialect(
        select_sql=_TOP_GENRE_CTE + _ARTIST_SELECT,
        artist_col="a.albumartist",
        album_id_col="a.id",
        item_id_col="i.id",
        lossless_expr=LOSSLESS_EXPR,
        added_expr="i.added",
        year_expr="year",
        nombid_having=(
            "COUNT(DISTINCT CASE WHEN a.mb_albumid IS NULL OR a.mb_albumid = ''"
            " THEN a.id END) > 0"
        ),
        genre_none_target="having",
        genre_none_expr="MIN(tg.genre) IS NULL",
        genre_eq_expr="a.albumartist IN (SELECT albumartist FROM albums WHERE genre = ?)",
        noartistid_target="where",
        noartistid_expr=(
            "a.albumartist IN (SELECT DISTINCT albumartist FROM albums"
            " WHERE mb_albumartistid IS NULL OR mb_albumartistid = '')"
        ),
        incomplete_where=(
            f"a.albumartist IN ("
            f"  SELECT DISTINCT a2.albumartist FROM albums a2"
            f"  LEFT JOIN items i2 ON i2.album_id = a2.id"
            f"  {subq}"
            f"  GROUP BY a2.id"
            f"  HAVING COUNT(i2.id) < COALESCE(MAX(_at.expected_tracks), 0)"
            f")"
        ),
        base_where=("a.albumartist != ''",),
        decade_in_subquery="a.albumartist IN (SELECT albumartist FROM albums WHERE {cond})",
        extra_having_tokens={"nogenre": "MIN(tg.genre) IS NULL"},
    )


def _artist_clauses(
    *,
    q: str = "",
    letter: str = "",
    genre: str = "",
    decade: int | None = None,
    filt: str = "",
    added: str = "",
    min_albums: int | None = None,
    max_albums: int | None = None,
    names_in: list[str] | None = None,
    names_not_in: list[str] | None = None,
    has_disctotal: bool = True,
) -> tuple[str, list[Any]]:
    return build_artist_clauses(
        _beets_artist_dialect(has_disctotal),
        q=q,
        letter=letter,
        genre=genre,
        decade=decade,
        filt=filt,
        added=added,
        min_albums=min_albums,
        max_albums=max_albums,
        names_in=names_in,
        names_not_in=names_not_in,
    )


def artists(
    cfg: MusicScoutConfig,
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


def artist_names(cfg: MusicScoutConfig, cap: int = 5000, **kw) -> dict[str, Any]:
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
    cfg: MusicScoutConfig, by: str = "genre", limit: int = 400, **kw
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


def artist(cfg: MusicScoutConfig, name: str) -> dict[str, Any] | None:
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
