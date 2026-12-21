"""Navidrome artist browse queries.

Layer 2 — read-only SQLite queries against ``navidrome.db``.
"""
from __future__ import annotations

from typing import Any

from music_scout.data.library.backends.navidrome.common import (
    ARTIST_GROUP_KEYS,
    ARTIST_SORTS,
    album_select,
    artist_clauses,
)
from music_scout.data.library.backends.navidrome_common import NavidromeSchema, connect


def artists(
    cfg: Any,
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
    names_in: list[str] | None = None,
    names_not_in: list[str] | None = None,
) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        sql, args = artist_clauses(
            schema,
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
        total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
        order = ARTIST_SORTS.get(sort, ARTIST_SORTS["name"])
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM ({sql}) ORDER BY {order} LIMIT ? OFFSET ?",
                [*args, limit, offset],
            )
        ]
    finally:
        conn.close()
    for r in rows:
        r["lossless_share"] = round(r["lossless_share"] or 0, 3)
        r["hours"] = round((r.pop("length", 0) or 0) / 3600, 1)
    return {"total": total, "artists": rows}


def artist_names(cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        sql, args = artist_clauses(schema, **kw)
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


def artist_groups(
    cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
) -> dict[str, Any]:
    key = ARTIST_GROUP_KEYS.get(by)
    if not key:
        return {"by": by, "groups": [], "error": "unknown group key"}
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        sql, args = artist_clauses(schema, **kw)
        rows = conn.execute(
            f"SELECT {key} AS k, COUNT(*) AS artists, SUM(albums) AS albums,"
            f" SUM(tracks) AS tracks, ROUND(AVG(lossless_share), 3), SUM(length)"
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


def artist(cfg: Any, name: str) -> dict[str, Any] | None:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        rows = [
            dict(r)
            for r in conn.execute(
                album_select(schema, extra_mf_where="mf.album_artist = ?")
                + f" WHERE a.album_artist = ? AND {schema.album_live('a')}"
                + " GROUP BY a.rowid ORDER BY year, album COLLATE NOCASE",
                (name, name),
            )
        ]
        if not rows:
            return None
        gn = schema.mf_genre("mf")
        genres_list = [
            r[0]
            for r in conn.execute(
                f"SELECT {gn} AS g FROM media_file mf"
                f" WHERE mf.album_artist = ? AND {schema.mf_live('mf')} AND {gn} != ''"
                f" GROUP BY g ORDER BY COUNT(*) DESC LIMIT 6",
                (name,),
            )
        ]
        tracks_cnt, hours = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(mf.duration), 0) / 3600.0"
            f" FROM media_file mf"
            f" WHERE mf.album_artist = ? AND {schema.mf_live('mf')}",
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
