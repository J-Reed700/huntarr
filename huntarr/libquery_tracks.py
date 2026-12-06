"""Track browse queries: the faceted track list, its ids and groups, and one
track's tags.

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
    TRACK_FROM,
    connect,
    host_path,
    split_filters,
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


def _track_clauses(
    *,
    q: str = "",
    fmt: str = "",
    genre: str = "",
    album_id=None,
    artist: str = "",
    year=None,
    decade=None,
    filt: str = "",
    added: str = "",
    min_kbps=None,
    max_kbps=None,
) -> tuple[str, list[Any]]:
    where: list[str] = []
    args: list[Any] = []
    if q:
        pat = f"%{escape_like(q)}%"
        where.append(
            "(i.artist LIKE ? ESCAPE '\\' OR i.title LIKE ? ESCAPE '\\'"
            " OR a.album LIKE ? ESCAPE '\\')"
        )
        args.extend([pat, pat, pat])
    if genre:
        if genre == "__none__":
            where.append("(i.genre IS NULL OR i.genre = '')")
        else:
            where.append("i.genre = ?")
            args.append(genre)
    if album_id:
        where.append("i.album_id = ?")
        args.append(album_id)
    if artist:
        where.append("(i.albumartist = ? OR i.artist = ?)")
        args.extend([artist, artist])
    if year:
        where.append("a.year = ?")
        args.append(year)
    if decade:
        where.append("a.year >= ? AND a.year < ?")
        args.extend([decade, decade + 10])
    if added in ADDED_WINDOWS:
        where.append("i.added > ?")
        args.append(time.time() - ADDED_WINDOWS[added])
    fmt = (fmt or "").upper()
    if fmt == "LOSSLESS":
        where.append(LOSSLESS_EXPR)
    elif fmt == "LOSSY":
        where.append(f"NOT {LOSSLESS_EXPR}")
    elif fmt:
        where.append("UPPER(i.format) = ?")
        args.append(fmt)
    if min_kbps is not None:
        where.append("i.bitrate >= ?")
        args.append(int(min_kbps) * 1000)
    if max_kbps is not None:
        where.append("i.bitrate <= ?")
        args.append(int(max_kbps) * 1000)
    for f in split_filters(filt):
        if f == "short":
            where.append("i.length > 0 AND i.length < 45")
        elif f == "long":
            where.append("i.length > 1200")
        elif f == "lowbit":
            where.append(f"NOT {LOSSLESS_EXPR} AND i.bitrate > 0 AND i.bitrate < 128000")
        elif f == "nombid":
            where.append("(i.mb_trackid IS NULL OR i.mb_trackid = '')")
        elif f == "untitled":
            where.append(
                "(i.title = '' OR i.artist = ''"
                " OR LOWER(i.title) IN ('unknown','untitled','track')"
                " OR LOWER(i.artist) IN ('unknown','unknown artist','various artists','va'))"
            )
        elif f == "nogenre":
            where.append("(i.genre IS NULL OR i.genre = '')")
        elif f == "noalbum":
            where.append("(i.album_id IS NULL OR a.id IS NULL)")
        elif f == "lone_va":
            where.append(
                "a.comp = 1 AND a.id IN"
                " (SELECT album_id FROM items GROUP BY album_id HAVING COUNT(*) = 1)"
            )
        elif f == "lone":
            where.append(
                "a.id IN (SELECT album_id FROM items GROUP BY album_id HAVING COUNT(*) = 1)"
            )
        elif f == "hires":
            where.append("(i.bitdepth > 16 OR i.samplerate > 48000)")
        elif f == "nofingerprint":
            where.append("(i.acoustid_id IS NULL OR i.acoustid_id = '')")
        elif f == "nobpm":
            where.append("(i.bpm IS NULL OR i.bpm = 0)")
        elif f == "nolyrics":
            where.append("(i.lyrics IS NULL OR i.lyrics = '')")
        elif f == "notrack":
            where.append("(i.track IS NULL OR i.track = 0)")
    return (" WHERE " + " AND ".join(where)) if where else "", args


def tracks(
    cfg: HuntarrConfig,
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


def track_ids(cfg: HuntarrConfig, cap: int = 5000, **kw) -> dict[str, Any]:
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
    cfg: HuntarrConfig, by: str = "genre", limit: int = 400, **kw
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


def track(cfg: HuntarrConfig, item_id: int) -> dict[str, Any] | None:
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
