"""Navidrome track browse queries.

Layer 2 — read-only SQLite queries against ``navidrome.db``.
"""
from __future__ import annotations

from typing import Any

from music_scout.data.library.backends.navidrome.common import (
    TRACK_SORTS,
    track_clauses,
)
from music_scout.data.library.backends.navidrome_common import (
    NavidromeSchema,
    connect,
    host_path,
    library_path_map,
    parse_lyrics_text,
    resolve_media_path,
)


def tracks(
    cfg: Any,
    *,
    q: str = "",
    fmt: str = "",
    genre: str = "",
    album_id: int | None = None,
    artist: str = "",
    year: int | None = None,
    decade: int | None = None,
    filt: str = "",
    added: str = "",
    min_kbps: int | None = None,
    max_kbps: int | None = None,
    sort: str = "added",
    offset: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        wsql, args = track_clauses(
            schema,
            q=q,
            fmt=fmt,
            genre=genre,
            album_id=album_id,
            artist=artist,
            year=year,
            decade=decade,
            filt=filt,
            added=added,
            min_kbps=min_kbps,
            max_kbps=max_kbps,
        )
        join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
        ll = schema.mf_lossless("mf")
        order = TRACK_SORTS.get(sort, TRACK_SORTS["added"])
        conn.execute("BEGIN")
        total = conn.execute("SELECT COUNT(*)" + join + wsql, args).fetchone()[0]
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT mf.rowid AS id, mf.artist, mf.album_artist AS albumartist,"
                f" mf.title, COALESCE(a.name, mf.album) AS album,"
                f" a.rowid AS album_id,"
                f" COALESCE(NULLIF({schema.album_year('a')}, 0), mf.year, 0) AS year,"
                f" {schema.mf_genre('mf')} AS genre,"
                f" {schema.mf_format('mf')} AS format,"
                f" COALESCE(mf.bit_rate, 0) AS kbps,"
                f" {schema.mf_bitdepth('mf')} AS bitdepth,"
                f" {schema.mf_samplerate('mf')} AS samplerate,"
                f" CAST(COALESCE(mf.duration, 0) AS INT) AS secs,"
                f" {schema.mf_bpm('mf')} AS bpm,"
                f" mf.track_number AS track, mf.disc_number AS disc,"
                f" {schema.album_rgid('a')} AS rgid,"
                f" {schema.mf_added_ts('mf')} AS added,"
                f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
                f" COALESCE(a.compilation, mf.compilation, 0) AS comp,"
                f" CASE WHEN {ll} THEN 1 ELSE 0 END AS lossless"
                + join
                + wsql
                + f" ORDER BY {order} LIMIT ? OFFSET ?",
                [*args, limit, offset],
            )
        ]
    finally:
        conn.close()
    return {"total": total, "tracks": rows}


def track_ids(cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        wsql, args = track_clauses(schema, **kw)
        join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
        total = conn.execute("SELECT COUNT(*)" + join + wsql, args).fetchone()[0]
        rows = conn.execute(
            "SELECT mf.rowid, mf.artist, mf.title" + join + wsql + " LIMIT ?",
            [*args, cap],
        ).fetchall()
    finally:
        conn.close()
    return {
        "total": total,
        "capped": total > cap,
        "tracks": [{"id": r[0], "artist": r[1], "title": r[2]} for r in rows],
    }


def track_groups(
    cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        ll = schema.mf_lossless("mf")
        yr = f"COALESCE(NULLIF({schema.album_year('a')}, 0), mf.year, 0)"
        group_keys = {
            "genre": f"COALESCE(NULLIF({schema.mf_genre('mf')}, ''), '(no genre)')",
            "format": f"COALESCE(NULLIF({schema.mf_format('mf')}, ''), '?')",
            "decade": f"CASE WHEN {yr} > 0 THEN ({yr}/10)*10 ELSE 0 END",
            "year": yr,
            "kbps": (
                f"CASE WHEN {ll} THEN 'lossless'"
                f" WHEN COALESCE(mf.bit_rate, 0) >= 320 THEN '320k'"
                f" WHEN COALESCE(mf.bit_rate, 0) >= 256 THEN '256k'"
                f" WHEN COALESCE(mf.bit_rate, 0) >= 192 THEN '192k'"
                f" WHEN COALESCE(mf.bit_rate, 0) >= 128 THEN '128k' ELSE '<128k' END"
            ),
            "artist": "mf.album_artist",
            "album": "COALESCE(a.name, mf.album)",
        }
        key = group_keys.get(by)
        if not key:
            return {"by": by, "groups": [], "error": "unknown group key"}
        wsql, args = track_clauses(schema, **kw)
        join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
        rows = conn.execute(
            f"SELECT {key} AS k, COUNT(*) AS tracks,"
            f" COUNT(DISTINCT a.rowid) AS albums,"
            f" COUNT(DISTINCT mf.album_artist) AS artists, SUM(mf.duration) AS length,"
            f" ROUND(AVG(CASE WHEN {ll} THEN 1.0 ELSE 0.0 END), 3)"
            + join
            + wsql
            + " GROUP BY k ORDER BY tracks DESC, k LIMIT ?",
            [*args, limit],
        ).fetchall()
    finally:
        conn.close()
    return {
        "by": by,
        "groups": [
            {
                "key": str(r[0]),
                "tracks": r[1],
                "albums": r[2],
                "artists": r[3],
                "hours": round((r[4] or 0) / 3600, 1),
                "lossless_share": r[5] or 0,
            }
            for r in rows
        ],
    }


def track(cfg: Any, item_id: int) -> dict[str, Any] | None:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        row = conn.execute(
            f"SELECT mf.rowid AS id, a.rowid AS album_id,"
            f" mf.artist, mf.album_artist AS albumartist,"
            f" COALESCE(a.name, mf.album) AS album, mf.title,"
            f" mf.disc_number AS disc, mf.track_number AS track,"
            f" {schema.mf_tracktotal('mf')} AS tracktotal,"
            f" {schema.mf_disctotal('mf')} AS disctotal,"
            f" COALESCE(mf.year, 0) AS year,"
            f" {schema.mf_genre('mf')} AS genre,"
            f" {schema.mf_format('mf')} AS format,"
            f" COALESCE(mf.bit_rate, 0) * 1000 AS bitrate,"
            f" {schema.mf_bitdepth('mf')} AS bitdepth,"
            f" {schema.mf_samplerate('mf')} AS samplerate,"
            f" {schema.mf_channels('mf')} AS channels,"
            f" mf.duration AS length,"
            f" {schema.mf_bpm('mf')} AS bpm,"
            f" {schema.mf_key('mf')} AS initial_key,"
            f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
            f" {schema.mf_mb_albumid('mf')} AS mb_albumid,"
            f" '' AS acoustid_id,"
            f" {schema.mf_comment('mf')} AS comments,"
            f" {schema.mf_added_ts('mf')} AS added,"
            f" {schema.mf_mtime_ts('mf')} AS mtime,"
            f" mf.path AS _raw_path,"
            f" {schema.mf_library_id('mf')} AS _lib_id,"
            + ("mf.lyrics AS _raw_lyrics" if "lyrics" in schema.mf_cols else "'' AS _raw_lyrics")
            + " FROM media_file mf"
            + f" LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
            + f" WHERE mf.rowid = ? AND {schema.mf_live('mf')}",
            (int(item_id),),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    d = dict(row)
    raw_p = d.pop("_raw_path", "")
    lp = lib_paths.get(int(d.pop("_lib_id", 0) or 0), "")
    raw_lyrics = d.pop("_raw_lyrics", "")
    d["path"] = resolve_media_path(cfg, raw_p, lp)
    hp = host_path(cfg, raw_p, lp)
    d["exists"] = bool(hp and hp.is_file())
    d["lyrics"] = parse_lyrics_text(raw_lyrics)[:4000]
    return d
