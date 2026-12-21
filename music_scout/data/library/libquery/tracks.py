"""Track browse queries: the faceted track list, its ids and groups, and one
track's tags.

Layer 2 — strictly read-only SQLite access via ``music_scout.libquery_common``.
"""
from __future__ import annotations

from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.data.library.backends.sql_helpers import (
    TrackSqlDialect,
    build_track_clauses,
)
from music_scout.data.library.libquery.common import (
    LOSSLESS_EXPR,
    TRACK_FROM,
    connect,
    host_path,
    text,
)

_TRACK_SORTS = {
    "artist": "i.artist COLLATE NOCASE, a.album, i.disc, i.track",
    "album": "a.album COLLATE NOCASE, i.disc, i.track",
    "title": "i.title COLLATE NOCASE",
    "added": "i.added DESC",
    "year": "a.year DESC, a.album, i.track",
    "bitrate": "i.bitrate DESC",
    "bitrate_asc": "i.bitrate ASC",
    "length": "i.length DESC",
    "length_asc": "i.length ASC",
    "bpm": "i.bpm DESC",
    "genre": "i.genre COLLATE NOCASE, i.artist COLLATE NOCASE",
}

_BEETS_TRACK_DIALECT = TrackSqlDialect(
    search_expr=(
        "(i.artist LIKE ? ESCAPE '\\' OR i.title LIKE ? ESCAPE '\\'"
        " OR a.album LIKE ? ESCAPE '\\')"
    ),
    genre_expr="i.genre",
    genre_empty="(i.genre IS NULL OR i.genre = '')",
    album_id_col="i.album_id",
    album_id_truthy_only=True,
    artist_expr="(i.albumartist = ? OR i.artist = ?)",
    year_expr="a.year",
    added_expr="i.added",
    added_as_int=False,
    fmt_expr="UPPER(i.format)",
    lossless_expr=LOSSLESS_EXPR,
    fmt_special_lossless=True,
    bitrate_col="i.bitrate",
    bitrate_scale=1000,
    filter_tokens={
        "short": "i.length > 0 AND i.length < 45",
        "long": "i.length > 1200",
        "lowbit": f"NOT {LOSSLESS_EXPR} AND i.bitrate > 0 AND i.bitrate < 128000",
        "nombid": "(i.mb_trackid IS NULL OR i.mb_trackid = '')",
        "untitled": (
            "(i.title = '' OR i.artist = ''"
            " OR LOWER(i.title) IN ('unknown','untitled','track')"
            " OR LOWER(i.artist) IN ('unknown','unknown artist','various artists','va'))"
        ),
        "nogenre": "(i.genre IS NULL OR i.genre = '')",
        "noalbum": "(i.album_id IS NULL OR a.id IS NULL)",
        "lone_va": (
            "a.comp = 1 AND a.id IN"
            " (SELECT album_id FROM items GROUP BY album_id HAVING COUNT(*) = 1)"
        ),
        "lone": "a.id IN (SELECT album_id FROM items GROUP BY album_id HAVING COUNT(*) = 1)",
        "hires": "(i.bitdepth > 16 OR i.samplerate > 48000)",
        "nofingerprint": "(i.acoustid_id IS NULL OR i.acoustid_id = '')",
        "nobpm": "(i.bpm IS NULL OR i.bpm = 0)",
        "nolyrics": "(i.lyrics IS NULL OR i.lyrics = '')",
        "notrack": "(i.track IS NULL OR i.track = 0)",
    },
)


def _track_clauses(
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
) -> tuple[str, list[Any]]:
    return build_track_clauses(
        _BEETS_TRACK_DIALECT,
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


def tracks(
    cfg: MusicScoutConfig,
    *,
    q: str = "",
    fmt: str = "",
    sort: str = "added",
    offset: int = 0,
    limit: int = 100,
    genre: str = "",
    album_id: int | None = None,
    artist: str = "",
    year: int | None = None,
    decade: int | None = None,
    filt: str = "",
    added: str = "",
    min_kbps: int | None = None,
    max_kbps: int | None = None,
) -> dict[str, Any]:
    wsql, args = _track_clauses(
        q=q, fmt=fmt, genre=genre, album_id=album_id, artist=artist,
        year=year, decade=decade, filt=filt, added=added,
        min_kbps=min_kbps, max_kbps=max_kbps,
    )
    conn = connect(cfg)
    try:
        conn.execute("BEGIN")
        total = conn.execute(
            "SELECT COUNT(*)" + TRACK_FROM + wsql, args
        ).fetchone()[0]
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT i.id, i.artist, i.albumartist, i.title, a.album,"
                " i.album_id, a.year, i.genre, i.format, i.bitrate/1000 AS kbps,"
                " i.bitdepth, i.samplerate, CAST(i.length AS INT) AS secs,"
                " i.bpm, i.track, i.disc, a.mb_releasegroupid AS rgid,"
                " i.added, i.mb_trackid, a.comp,"
                f" CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END AS lossless"
                + TRACK_FROM
                + wsql
                + f" ORDER BY {_TRACK_SORTS.get(sort, _TRACK_SORTS['added'])}"
                " LIMIT ? OFFSET ?",
                [*args, limit, offset],
            )
        ]
    finally:
        conn.close()
    return {"total": total, "tracks": rows}


def track_ids(cfg: MusicScoutConfig, cap: int = 5000, **kw) -> dict[str, Any]:
    wsql, args = _track_clauses(**kw)
    conn = connect(cfg)
    try:
        total = conn.execute(
            "SELECT COUNT(*)" + TRACK_FROM + wsql, args
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT i.id, i.artist, i.title" + TRACK_FROM + wsql + " LIMIT ?",
            [*args, cap],
        ).fetchall()
    finally:
        conn.close()
    return {
        "total": total,
        "capped": total > cap,
        "tracks": [
            {"id": r[0], "artist": r[1], "title": r[2]} for r in rows
        ],
    }


_TRACK_GROUP_KEYS = {
    "genre": "COALESCE(NULLIF(i.genre,''), '(no genre)')",
    "format": "UPPER(COALESCE(i.format,'?'))",
    "decade": "CASE WHEN a.year > 0 THEN (a.year/10)*10 ELSE 0 END",
    "year": "COALESCE(a.year, 0)",
    "kbps": (
        "CASE WHEN " + LOSSLESS_EXPR + " THEN 'lossless'"
        " WHEN i.bitrate >= 320000 THEN '320k'"
        " WHEN i.bitrate >= 256000 THEN '256k'"
        " WHEN i.bitrate >= 192000 THEN '192k'"
        " WHEN i.bitrate >= 128000 THEN '128k' ELSE '<128k' END"
    ),
    "artist": "i.albumartist",
    "album": "a.album",
}


def track_groups(
    cfg: MusicScoutConfig, by: str = "genre", limit: int = 400, **kw
) -> dict[str, Any]:
    key = _TRACK_GROUP_KEYS.get(by)
    if not key:
        return {"by": by, "groups": [], "error": "unknown group key"}
    wsql, args = _track_clauses(**kw)
    conn = connect(cfg)
    try:
        rows = conn.execute(
            f"SELECT {key} AS k, COUNT(*) AS tracks,"
            f" COUNT(DISTINCT i.album_id) AS albums,"
            f" COUNT(DISTINCT i.albumartist) AS artists, SUM(i.length) AS length,"
            f" ROUND(AVG(CASE WHEN {LOSSLESS_EXPR} THEN 1.0 ELSE 0.0 END),3)"
            + TRACK_FROM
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


def track(cfg: MusicScoutConfig, item_id: int) -> dict[str, Any] | None:
    conn = connect(cfg)
    try:
        r = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    raw_path = r["path"]
    d = {k: (text(v) if isinstance(v, (bytes, bytearray)) else v) for k, v in dict(r).items()}
    d.pop("acoustid_fingerprint", None)
    d["lyrics"] = (d.get("lyrics") or "")[:4000]
    hp = host_path(cfg, raw_path)
    d["exists"] = bool(hp and hp.is_file())
    return d


__all__ = [
    "track",
    "track_groups",
    "track_ids",
    "tracks",
]
