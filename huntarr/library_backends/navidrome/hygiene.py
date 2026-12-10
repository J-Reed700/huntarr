"""Navidrome hygiene queries (duplicates and library junk audit).

Layer 2 — read-only SQLite queries against ``navidrome.db``.
"""
from __future__ import annotations

from typing import Any

from huntarr.library_backends.navidrome.common import dup_key_expr
from huntarr.library_backends.navidrome_common import (
    NavidromeSchema,
    connect,
    library_path_map,
    resolve_media_path,
)
from huntarr.library_backends.sql_helpers import chunked_in, like_pattern


def duplicates(
    cfg: Any,
    *,
    q: str = "",
    scope: str = "all",
    offset: int = 0,
    limit: int = 60,
    sort: str = "waste",
) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        dup_key = dup_key_expr(schema)
        ll = schema.mf_lossless("mf")
        join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
        where: list[str] = [schema.mf_live("mf")]
        args: list[Any] = []
        if q:
            pat = like_pattern(q)
            where.append(
                "(mf.artist LIKE ? ESCAPE '\\' OR mf.title LIKE ? ESCAPE '\\'"
                " OR COALESCE(a.name, mf.album) LIKE ? ESCAPE '\\')"
            )
            args.extend([pat, pat, pat])
        wsql = " WHERE " + " AND ".join(where)
        hav = {
            "cross_album": " AND COUNT(DISTINCT mf.album_id) > 1",
            "same_album": " AND COUNT(DISTINCT mf.album_id) = 1",
        }.get(scope, "")
        order = {
            "waste": "waste DESC",
            "count": "n DESC, artist",
            "artist": "artist COLLATE NOCASE, title",
        }.get(sort, "waste DESC")
        size_expr = "COALESCE(NULLIF(mf.size, 0), mf.duration * COALESCE(mf.bit_rate, 0) * 125)"
        grp = (
            f"SELECT {dup_key} AS k, COUNT(*) AS n, MIN(mf.artist) AS artist,"
            f" MIN(mf.title) AS title,"
            f" SUM({size_expr}) - MAX({size_expr}) AS waste,"
            f" COUNT(DISTINCT mf.album_id) AS albums"
            + join
            + wsql
            + f" GROUP BY k HAVING COUNT(*) > 1{hav}"
        )
        conn.execute("BEGIN")
        total, extra_tracks = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(n - 1), 0) FROM ({grp})", args
        ).fetchone()
        keys = conn.execute(
            f"SELECT k, n, waste FROM ({grp}) ORDER BY {order} LIMIT ? OFFSET ?",
            [*args, limit, offset],
        ).fetchall()
        by_key: dict[str, list[dict[str, Any]]] = {k: [] for k, _, _ in keys}
        if keys:
            key_list = [k for k, _, _ in keys]
            k_clause, k_args = chunked_in(dup_key, key_list, negate=False)
            for r in conn.execute(
                f"SELECT {dup_key} AS k, mf.rowid AS id, mf.artist,"
                f" mf.album_artist AS albumartist, mf.title,"
                f" COALESCE(a.name, mf.album) AS album, a.rowid AS album_id,"
                f" COALESCE(NULLIF({schema.album_year('a')}, 0), mf.year, 0) AS year,"
                f" {schema.album_type('a')} AS albumtype,"
                f" COALESCE(a.compilation, mf.compilation, 0) AS comp,"
                f" {schema.mf_format('mf')} AS format,"
                f" COALESCE(mf.bit_rate, 0) AS kbps,"
                f" {schema.mf_bitdepth('mf')} AS bitdepth,"
                f" {schema.mf_samplerate('mf')} AS samplerate,"
                f" CAST(COALESCE(mf.duration, 0) AS INT) AS secs,"
                f" mf.track_number AS track, mf.disc_number AS disc,"
                f" {schema.mf_added_ts('mf')} AS added,"
                f" mf.path AS _raw_path, {schema.mf_library_id('mf')} AS _lib_id,"
                f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
                f" CASE WHEN {ll} THEN 1 ELSE 0 END AS lossless"
                + join
                + f" WHERE {k_clause} AND {' AND '.join(where)}",
                k_args + args,
            ):
                d = dict(r)
                raw_p = d.pop("_raw_path", "")
                lp = lib_paths.get(int(d.pop("_lib_id", 0) or 0), "")
                d["path"] = resolve_media_path(cfg, raw_p, lp)
                by_key[d.pop("k")].append(d)
        groups = []
        for k, _n, waste in keys:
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


def junk(cfg: Any) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        subq = schema.album_totals_subquery()
        ll = schema.mf_lossless("mf")
        a_live = schema.album_live("a")
        mf_live = schema.mf_live("mf")
        mb_t = schema.mf_mb_trackid("mf")
        mb_a = schema.album_mbid("a")
        has_art = schema.album_has_art("a")
        yr = schema.album_year("a")
        gn = schema.album_genre("a")
        amb = schema.album_artist_mbid("a")

        t_row = conn.execute(
            f"WITH album_counts AS ("
            f"  SELECT album_id, COUNT(*) AS cnt FROM media_file mf"
            f"  WHERE album_id IS NOT NULL AND album_id != '' AND {mf_live}"
            f"  GROUP BY album_id"
            f")"
            f" SELECT"
            f"  COALESCE(SUM(CASE WHEN mf.duration > 0 AND mf.duration < 45 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN NOT ({ll}) AND COALESCE(mf.bit_rate, 0) > 0 AND mf.bit_rate < 128 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN mf.title = '' OR mf.artist = ''"
            f"    OR LOWER(mf.title) IN ('unknown','untitled','track')"
            f"    OR LOWER(mf.artist) IN ('unknown','unknown artist','various artists','va') THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN {mb_t} = '' THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN COALESCE(a.compilation, 0) = 1 AND ac.cnt = 1 THEN 1 ELSE 0 END), 0),"
            f"  COALESCE(SUM(CASE WHEN a.rowid IS NULL THEN 1 ELSE 0 END), 0)"
            f" FROM media_file mf"
            f" LEFT JOIN album a ON mf.album_id = a.id AND {a_live}"
            f" LEFT JOIN album_counts ac ON ac.album_id = a.id"
            f" WHERE {mf_live}"
        ).fetchone()
        t = {
            "short": t_row[0],
            "lowbit": t_row[1],
            "untitled": t_row[2],
            "nombid": t_row[3],
            "lone_va": t_row[4],
            "noalbum": t_row[5],
            "nofingerprint": 0,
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
            f"  SELECT a.rowid,"
            f"         COUNT(mf.rowid) AS tracks,"
            f"         COALESCE(MAX(_at.expected_tracks), 0) AS expected_tracks,"
            f"         CASE WHEN {mb_a} = '' THEN 1 ELSE 0 END AS nombid,"
            f"         CASE WHEN ({has_art}) = 0 THEN 1 ELSE 0 END AS noart,"
            f"         CASE WHEN {yr} = 0 THEN 1 ELSE 0 END AS noyear,"
            f"         CASE WHEN {gn} = '' THEN 1 ELSE 0 END AS nogenre"
            f"  FROM album a"
            f"  LEFT JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
            f"  {subq}"
            f"  WHERE {a_live}"
            f"  GROUP BY a.rowid"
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

        dup_key = dup_key_expr(schema)
        dup_groups, dup_extra = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(n - 1), 0) FROM"
            f" (SELECT {dup_key} AS k, COUNT(*) AS n"
            f"  FROM media_file mf WHERE {mf_live}"
            f"  GROUP BY k HAVING COUNT(*) > 1)"
        ).fetchone()

        one_track_artists = conn.execute(
            f"SELECT COUNT(*) FROM ("
            f"  SELECT a.album_artist FROM album a"
            f"  JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
            f"  WHERE {a_live} AND a.album_artist != ''"
            f"  GROUP BY a.album_artist HAVING COUNT(mf.rowid) = 1"
            f")"
        ).fetchone()[0]
        no_artist_id = conn.execute(
            f"SELECT COUNT(DISTINCT a.album_artist) FROM album a"
            f" WHERE {a_live} AND a.album_artist != '' AND {amb} = ''"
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
