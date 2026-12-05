"""Library hygiene read queries: duplicate detection and junk signal summaries.

Layer 2 — strictly read-only SQLite access via ``huntarr.libquery_common``.
"""
from __future__ import annotations

from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.domain import escape_like
from huntarr.libquery_common import (
    _LOSSLESS_EXPR,
    _TRACK_FROM,
    _chunked_in,
    album_total_subquery,
    connect,
    text,
)

_DUP_KEY = (
    "CASE WHEN i.mb_trackid IS NOT NULL AND i.mb_trackid != ''"
    " THEN 'mb:' || i.mb_trackid"
    " ELSE 'tag:' || LOWER(TRIM(i.artist)) || '|' || LOWER(TRIM(i.title))"
    " || '|' || CAST(ROUND(i.length/4.0) AS INT) END"
)


def duplicates(
    cfg: HuntarrConfig,
    *,
    q: str = "",
    scope: str = "all",
    offset: int = 0,
    limit: int = 60,
    sort: str = "waste",
) -> dict[str, Any]:
    where: list[str] = []
    args: list[Any] = []
    if q:
        pat = f"%{escape_like(q)}%"
        where.append(
            "(i.artist LIKE ? ESCAPE '\\' OR i.title LIKE ? ESCAPE '\\'"
            " OR a.album LIKE ? ESCAPE '\\')"
        )
        args.extend([pat, pat, pat])
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    hav = {
        "cross_album": " AND COUNT(DISTINCT i.album_id) > 1",
        "same_album": " AND COUNT(DISTINCT i.album_id) = 1",
    }.get(scope, "")
    order = {
        "waste": "waste DESC",
        "count": "n DESC, artist",
        "artist": "artist COLLATE NOCASE, title",
    }.get(sort, "waste DESC")
    grp = (
        f"SELECT {_DUP_KEY} AS k, COUNT(*) AS n, MIN(i.artist) AS artist,"
        f" MIN(i.title) AS title,"
        f" SUM(i.length * COALESCE(i.bitrate,0) / 8)"
        f" - MAX(i.length * COALESCE(i.bitrate,0) / 8) AS waste,"
        f" COUNT(DISTINCT i.album_id) AS albums"
        + _TRACK_FROM
        + wsql
        + f" GROUP BY k HAVING COUNT(*) > 1{hav}"
    )
    conn = connect(cfg)
    try:
        conn.execute("BEGIN")
        total, extra_tracks = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(n - 1),0) FROM ({grp})", args
        ).fetchone()
        keys = conn.execute(
            f"SELECT k, n, waste FROM ({grp}) ORDER BY {order} LIMIT ? OFFSET ?",
            args + [limit, offset],
        ).fetchall()
        by_key: dict[str, list[dict[str, Any]]] = {k: [] for k, _, _ in keys}
        if keys:
            key_list = [k for k, _, _ in keys]
            k_clause, k_args = _chunked_in(_DUP_KEY, key_list, negate=False)
            extra_where = f" AND ({' AND '.join(where)})" if where else ""
            for r in conn.execute(
                f"SELECT {_DUP_KEY} AS k, i.id, i.artist, i.albumartist,"
                f" i.title, a.album, i.album_id, a.year, a.albumtype, a.comp,"
                f" i.format, i.bitrate/1000 AS kbps, i.bitdepth, i.samplerate,"
                f" CAST(i.length AS INT) AS secs, i.track, i.disc, i.added,"
                f" i.path, i.mb_trackid,"
                f" CASE WHEN {_LOSSLESS_EXPR} THEN 1 ELSE 0 END AS lossless"
                + _TRACK_FROM
                + f" WHERE {k_clause}{extra_where}",
                k_args + args,
            ):
                d = dict(r)
                d["path"] = text(d["path"])
                by_key[d.pop("k")].append(d)
        groups = []
        for k, n, waste in keys:
            rows = sorted(
                by_key.get(k, []),
                key=lambda r: (
                    -r["lossless"],
                    -(r["bitdepth"] or 0),
                    -(r["samplerate"] or 0),
                    -(r["kbps"] or 0),
                    r["added"] or 0,
                ),
            )
            groups.append(
                {
                    "key": k,
                    "count": len(rows),
                    "waste_bytes": int(waste or 0),
                    "by": "mbid" if k.startswith("mb:") else "tags",
                    "suggest_keep": rows[0]["id"] if rows else None,
                    "tracks": rows,
                }
            )
    finally:
        conn.close()
    return {
        "total": total,
        "extra_tracks": int(extra_tracks or 0),
        "groups": groups,
        "offset": offset,
        "limit": limit,
    }


def junk(cfg: HuntarrConfig) -> dict[str, Any]:
    """Counts for every junk signal, aligned with ``_album_clauses``."""
    conn = connect(cfg)
    try:
        subq = album_total_subquery(conn)
        t_row = conn.execute(
            f"WITH album_counts AS ("
            f"  SELECT album_id, COUNT(*) AS cnt FROM items"
            f"  WHERE album_id IS NOT NULL GROUP BY album_id"
            f")"
            f" SELECT"
            f"  COALESCE(SUM(CASE WHEN i.length > 0 AND i.length < 45 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN NOT {_LOSSLESS_EXPR} AND i.bitrate > 0 AND i.bitrate < 128000 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN i.title = '' OR i.artist = ''"
            f"    OR LOWER(i.title) IN ('unknown','untitled','track')"
            f"    OR LOWER(i.artist) IN ('unknown','unknown artist','various artists','va') THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN i.mb_trackid IS NULL OR i.mb_trackid = '' THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN a.comp = 1 AND ac.cnt = 1 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN a.id IS NULL THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN i.acoustid_id IS NULL OR i.acoustid_id = '' THEN 1 ELSE 0 END), 0)"
            f" FROM items i"
            f" LEFT JOIN albums a ON i.album_id = a.id"
            f" LEFT JOIN album_counts ac ON ac.album_id = a.id"
        ).fetchone()
        t = {
            "short": t_row[0],
            "lowbit": t_row[1],
            "untitled": t_row[2],
            "nombid": t_row[3],
            "lone_va": t_row[4],
            "noalbum": t_row[5],
            "nofingerprint": t_row[6],
        }

        al_row = conn.execute(
            f"SELECT"
            f"  COALESCE(SUM(CASE WHEN tracks = 1 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN tracks = 0 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN nombid = 1 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN noart = 1 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN tracks < expected_tracks THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN noyear = 1 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN nogenre = 1 THEN 1 ELSE 0 END), 0)"
            f" FROM ("
            f"  SELECT a.id,"
            f"         COUNT(i.id) AS tracks,"
            f"         COALESCE(MAX(_at.expected_tracks), 0) AS expected_tracks,"
            f"         CASE WHEN a.mb_albumid IS NULL OR a.mb_albumid = '' THEN 1 ELSE 0 END AS nombid,"
            f"         CASE WHEN a.artpath IS NULL OR a.artpath = '' OR a.artpath = X'' THEN 1 ELSE 0 END AS noart,"
            f"         CASE WHEN a.year IS NULL OR a.year = 0 THEN 1 ELSE 0 END AS noyear,"
            f"         CASE WHEN a.genre IS NULL OR a.genre = '' THEN 1 ELSE 0 END AS nogenre"
            f"  FROM albums a"
            f"  LEFT JOIN items i ON i.album_id = a.id"
            f"  {subq}"
            f"  GROUP BY a.id"
            f" )"
        ).fetchone()
        al = {
            "onetrack": al_row[0],
            "empty": al_row[1],
            "nombid": al_row[2],
            "noart": al_row[3],
            "incomplete": al_row[4],
            "noyear": al_row[5],
            "nogenre": al_row[6],
        }

        dup_groups, dup_extra = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(n-1),0) FROM"
            f" (SELECT {_DUP_KEY} AS k, COUNT(*) AS n{_TRACK_FROM}"
            f" GROUP BY k HAVING COUNT(*) > 1)"
        ).fetchone()

        one_track_artists = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT a.albumartist FROM albums a"
            "  JOIN items i ON i.album_id = a.id"
            "  WHERE a.albumartist != ''"
            "  GROUP BY a.albumartist HAVING COUNT(i.id) = 1"
            ")"
        ).fetchone()[0]
        no_artist_id = conn.execute(
            "SELECT COUNT(DISTINCT albumartist) FROM albums"
            " WHERE albumartist != ''"
            " AND (mb_albumartistid IS NULL OR mb_albumartistid = '')"
        ).fetchone()[0]
        ar = {"one_track": one_track_artists, "noartistid": no_artist_id}
    finally:
        conn.close()

    return {
        "tracks": t,
        "albums": al,
        "artists": ar,
        "duplicates": {"groups": dup_groups, "extra_tracks": int(dup_extra or 0)},
    }


__all__ = ["duplicates", "junk"]
