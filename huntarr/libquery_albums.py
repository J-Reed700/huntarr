"""Album browse queries: the faceted album list, its ids and groups, one
album's detail (files on disk, missing tracks) and its cover art.

Layer 2 — strictly read-only SQLite access via ``huntarr.libquery_common``.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.domain import LOSSLESS_FORMATS, escape_like
from huntarr.libquery_common import (
    ADDED_WINDOWS,
    LOSSLESS_EXPR,
    album_select,
    chunked_in,
    connect,
    disctotal_expr,
    has_items_column,
    host_path,
    split_filters,
    text,
)

ALBUM_SORTS = {
    "artist": "a.albumartist COLLATE NOCASE, a.year, a.album COLLATE NOCASE",
    "album": "a.album COLLATE NOCASE",
    "year": "a.year DESC, a.albumartist COLLATE NOCASE",
    "year_asc": "a.year ASC, a.albumartist COLLATE NOCASE",
    "added": "a.added DESC",
    "tracks": "tracks DESC",
    "coverage": "coverage ASC, a.albumartist COLLATE NOCASE",
    "quality": "lossless_share ASC, a.albumartist COLLATE NOCASE",
    "genre": "a.genre COLLATE NOCASE, a.albumartist COLLATE NOCASE",
    "length": "length DESC",
    "bitrate": "max_bitrate DESC",
}


def _album_clauses(
    *,
    q: str = "",
    artist: str = "",
    genre: str = "",
    label: str = "",
    year=None,
    decade=None,
    year_from=None,
    year_to=None,
    filt: str = "",
    fmt: str = "",
    albumtype: str = "",
    added: str = "",
    letter: str = "",
    min_tracks=None,
    max_tracks=None,
    names_in: list | None = None,
    names_not_in: list | None = None,
    has_disctotal: bool = True,
) -> tuple[str, list[Any]]:
    where: list[str] = []
    having: list[str] = []
    args: list[Any] = []
    hargs: list[Any] = []

    if q:
        pat = f"%{escape_like(q)}%"
        where.append("(a.album LIKE ? ESCAPE '\\' OR a.albumartist LIKE ? ESCAPE '\\')")
        args.extend([pat, pat])
    if artist:
        where.append("a.albumartist = ?")
        args.append(artist)
    if genre:
        if genre == "__none__":
            where.append("(a.genre IS NULL OR a.genre = '')")
        else:
            where.append("a.genre = ?")
            args.append(genre)
    if label:
        if label == "__none__":
            where.append("(a.label IS NULL OR a.label = '')")
        else:
            where.append("a.label = ?")
            args.append(label)
    if year:
        where.append("a.year = ?")
        args.append(year)
    if decade:
        where.append("a.year >= ? AND a.year < ?")
        args.extend([decade, decade + 10])
    if year_from:
        where.append("a.year >= ?")
        args.append(year_from)
    if year_to:
        where.append("a.year <= ?")
        args.append(year_to)
    if albumtype:
        if albumtype == "__none__":
            where.append("(a.albumtype IS NULL OR a.albumtype = '')")
        else:
            where.append("a.albumtype = ?")
            args.append(albumtype)
    if letter:
        if letter == "#":
            where.append("NOT (UPPER(SUBSTR(a.albumartist,1,1)) BETWEEN 'A' AND 'Z')")
        else:
            where.append("UPPER(SUBSTR(a.albumartist,1,1)) = ?")
            args.append(letter.upper()[:1])
    if added in ADDED_WINDOWS:
        where.append("a.added > ?")
        args.append(time.time() - ADDED_WINDOWS[added])
    if names_in is not None:
        clause, cargs = chunked_in("a.albumartist", list(names_in), negate=False)
        where.append(clause)
        args.extend(cargs)
    if names_not_in:
        clause, cargs = chunked_in("a.albumartist", list(names_not_in), negate=True)
        where.append(clause)
        args.extend(cargs)

    for f in split_filters(filt):
        if f == "incomplete":
            having.append("COUNT(i.id) < COALESCE(MAX(_at.expected_tracks),0)")
        elif f == "complete":
            having.append(
                "COUNT(i.id) > 0 AND COUNT(i.id) >= COALESCE(MAX(_at.expected_tracks),0)"
            )
        elif f == "noart":
            where.append("(a.artpath IS NULL OR a.artpath = '' OR a.artpath = X'')")
        elif f == "art":
            where.append("NOT (a.artpath IS NULL OR a.artpath = '' OR a.artpath = X'')")
        elif f == "lossy":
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
        elif f == "hires":
            having.append("(MAX(i.bitdepth) > 16 OR MAX(i.samplerate) > 48000)")
        elif f == "nombid":
            where.append("(a.mb_albumid IS NULL OR a.mb_albumid = '')")
        elif f == "mbid":
            where.append("(a.mb_albumid IS NOT NULL AND a.mb_albumid != '')")
        elif f in ("singles", "onetrack"):
            having.append("COUNT(i.id) = 1")
        elif f == "empty":
            having.append("COUNT(i.id) = 0")
        elif f == "comp":
            where.append("a.comp = 1")
        elif f == "nogenre":
            where.append("(a.genre IS NULL OR a.genre = '')")
        elif f == "noyear":
            where.append("(a.year IS NULL OR a.year = 0)")
        elif f == "recent":
            where.append("a.added > ?")
            args.append(time.time() - 7 * 86_400)
        elif f == "multidisc":
            having.append(f"{disctotal_expr(has_disctotal)} > 1")

    if fmt:
        having.append(
            "',' || COALESCE(GROUP_CONCAT(DISTINCT UPPER(i.format)), '') || ','"
            " LIKE ? ESCAPE '\\'"
        )
        hargs.append(f"%,{escape_like(fmt.upper())},%")
    if min_tracks is not None:
        having.append("COUNT(i.id) >= ?")
        hargs.append(int(min_tracks))
    if max_tracks is not None:
        having.append("COUNT(i.id) <= ?")
        hargs.append(int(max_tracks))

    sql = album_select(has_disctotal)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " GROUP BY a.id"
    if having:
        sql += " HAVING " + " AND ".join(having)
    return sql, args + hargs


def albums(
    cfg: HuntarrConfig,
    *,
    q: str = "",
    sort: str = "added",
    offset: int = 0,
    limit: int = 60,
    artist: str = "",
    genre: str = "",
    label: str = "",
    year: int | None = None,
    decade: int | None = None,
    filt: str = "",
    fmt: str = "",
    albumtype: str = "",
    added: str = "",
    letter: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    min_tracks: int | None = None,
    max_tracks: int | None = None,
) -> dict[str, Any]:
    order = ALBUM_SORTS.get(sort, ALBUM_SORTS["added"])
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        sql, args = _album_clauses(
            q=q, artist=artist, genre=genre, label=label, year=year, decade=decade,
            year_from=year_from, year_to=year_to, filt=filt, fmt=fmt,
            albumtype=albumtype, added=added, letter=letter,
            min_tracks=min_tracks, max_tracks=max_tracks, has_disctotal=has_dt,
        )
        conn.execute("BEGIN")
        total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
        rows = [
            dict(r)
            for r in conn.execute(
                f"{sql} ORDER BY {order} LIMIT ? OFFSET ?", [*args, limit, offset]
            )
        ]
    finally:
        conn.close()
    for r in rows:
        r["coverage"] = round(r["coverage"] or 0, 3)
        r["lossless_share"] = round(r["lossless_share"] or 0, 3)
    return {"total": total, "albums": rows, "offset": offset, "limit": limit}


def album_ids(cfg: HuntarrConfig, cap: int = 5000, **kw) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        sql, args = _album_clauses(has_disctotal=has_dt, **kw)
        total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT id, artist, album, tracks FROM ({sql}) LIMIT ?",
            [*args, cap],
        ).fetchall()
    finally:
        conn.close()
    return {
        "total": total,
        "capped": total > cap,
        "albums": [
            {"id": r[0], "artist": r[1], "album": r[2], "tracks": r[3]}
            for r in rows
        ],
    }


_ALBUM_GROUP_KEYS = {
    "genre": "COALESCE(NULLIF(genre,''), '(no genre)')",
    "decade": "CASE WHEN year > 0 THEN (year/10)*10 ELSE 0 END",
    "year": "COALESCE(year, 0)",
    "type": "COALESCE(NULLIF(albumtype,''), '(untyped)')",
    "artist": "artist",
    "letter": (
        "CASE WHEN UPPER(SUBSTR(artist,1,1)) BETWEEN 'A' AND 'Z'"
        " THEN UPPER(SUBSTR(artist,1,1)) ELSE '#' END"
    ),
    "quality": (
        "CASE WHEN tracks = 0 THEN 'empty'"
        " WHEN lossless_share >= 1 THEN 'lossless'"
        " WHEN lossless_share > 0 THEN 'mixed' ELSE 'lossy' END"
    ),
    "format": "COALESCE(formats, '')",
    "label": "COALESCE(NULLIF(label,''), '(no label)')",
    "country": "COALESCE(NULLIF(country,''), '(unknown)')",
}


def album_groups(
    cfg: HuntarrConfig, by: str = "genre", limit: int = 400, **kw
) -> dict[str, Any]:
    key = _ALBUM_GROUP_KEYS.get(by)
    if not key:
        return {"by": by, "groups": [], "error": "unknown group key"}
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        sql, args = _album_clauses(has_disctotal=has_dt, **kw)
        rows = conn.execute(
            f"SELECT {key} AS k, COUNT(*) AS albums, SUM(tracks) AS tracks,"
            f" COUNT(DISTINCT artist) AS artists,"
            f" ROUND(AVG(lossless_share),3), SUM(length) FROM ({sql})"
            f" GROUP BY k ORDER BY albums DESC, k LIMIT ?",
            [*args, limit],
        ).fetchall()
    finally:
        conn.close()
    if by == "format":
        merged: dict[str, dict[str, Any]] = {}
        for r in rows:
            canon = ",".join(sorted(f.strip() for f in str(r[0]).split(",") if f.strip()))
            cur = merged.get(canon)
            if cur is None:
                merged[canon] = {
                    "key": canon,
                    "albums": r[1],
                    "tracks": r[2] or 0,
                    "artists": r[3],
                    "_ll_weighted": (r[4] or 0) * r[1],
                    "_secs": r[5] or 0,
                }
            else:
                cur["albums"] += r[1]
                cur["tracks"] += r[2] or 0
                cur["artists"] += r[3]
                cur["_ll_weighted"] += (r[4] or 0) * r[1]
                cur["_secs"] += r[5] or 0
        ordered = sorted(merged.values(), key=lambda x: (-x["albums"], x["key"]))[:limit]
        return {
            "by": by,
            "groups": [
                {
                    "key": g["key"],
                    "albums": g["albums"],
                    "tracks": g["tracks"],
                    "artists": g["artists"],
                    "lossless_share": round(g["_ll_weighted"] / max(g["albums"], 1), 3),
                    "hours": round(g["_secs"] / 3600, 1),
                }
                for g in ordered
            ],
        }
    return {
        "by": by,
        "groups": [
            {
                "key": str(r[0]),
                "albums": r[1],
                "tracks": r[2] or 0,
                "artists": r[3],
                "lossless_share": r[4] or 0,
                "hours": round((r[5] or 0) / 3600, 1),
            }
            for r in rows
        ],
    }


def album(cfg: HuntarrConfig, album_id: int) -> dict[str, Any] | None:
    conn = connect(cfg)
    try:
        has_dt = has_items_column(conn, "disctotal")
        conn.execute("BEGIN")
        head = conn.execute(
            album_select(
                has_dt,
                extra_album_cols=(
                    "a.artpath, a.albumartist_sort, a.albumstatus,"
                    " a.albumdisambig, a.catalognum, a.original_year"
                ),
                album_id=album_id,
            )
            + " WHERE a.id = ? GROUP BY a.id",
            (album_id,),
        ).fetchone()
        if not head:
            return None
        out = dict(head)
        items = [
            dict(r)
            for r in conn.execute(
                "SELECT id, disc, track, title, artist, length, bitrate, format,"
                " samplerate, bitdepth, channels, genre, bpm, initial_key,"
                " mb_trackid, mb_albumid, acoustid_id, path, added, comments,"
                " lyrics != '' AS has_lyrics, mtime, tracktotal"
                " FROM items WHERE album_id=?"
                " ORDER BY disc, track, title COLLATE NOCASE",
                (album_id,),
            )
        ]
    finally:
        conn.close()

    raw_art = out.get("artpath")
    art = host_path(cfg, raw_art)
    out["artpath"] = text(raw_art)
    out["art_exists"] = bool(art and art.is_file())

    dirs: set[str] = set()
    missing_files = 0
    disc_totals: dict[int, int] = {}
    have: set[tuple[int, int]] = set()
    have_tracks_any_disc: set[int] = set()

    for it in items:
        raw_path = it["path"]
        hp = host_path(cfg, raw_path)
        it["exists"] = bool(hp and hp.is_file())
        if not it["exists"]:
            missing_files += 1
        p = text(raw_path)
        it["path"] = p
        it["file"] = os.path.basename(p)
        dirs.add(os.path.dirname(p))
        it["lossless"] = (it["format"] or "").upper() in LOSSLESS_FORMATS
        it["kbps"] = int((it["bitrate"] or 0) / 1000)

        disc_no = it["disc"] or 1
        if it["track"]:
            have.add((disc_no, it["track"]))
            have_tracks_any_disc.add(it["track"])
        tt = it.get("tracktotal") or 0
        if tt > disc_totals.get(disc_no, 0):
            disc_totals[disc_no] = tt

    out["items"] = items
    out["dirs"] = sorted(dirs)
    out["missing_files"] = missing_files

    disctotal = min(int(out.get("disctotal") or 1), 100)
    missing_tracks: list[str] = []
    if disctotal <= 1:
        total = min(int(out.get("tracktotal") or 0), 500)
        if total:
            for n in range(1, total + 1):
                if n not in have_tracks_any_disc:
                    missing_tracks.append(str(n))
                    if len(missing_tracks) >= 60:
                        break
    else:
        all_discs = sorted(set(disc_totals) | set(range(1, disctotal + 1)))
        for d in all_discs:
            dt = min(int(disc_totals.get(d, 0)), 500)
            if dt <= 0:
                missing_tracks.append(f"disc {d}")
                if len(missing_tracks) >= 60:
                    break
                continue
            for n in range(1, dt + 1):
                if (d, n) not in have:
                    missing_tracks.append(f"{d}.{n}")
                    if len(missing_tracks) >= 60:
                        break
            if len(missing_tracks) >= 60:
                break
    out["missing_tracks"] = missing_tracks[:60]
    return out


def album_art_path(cfg: HuntarrConfig, album_id: int) -> Path | None:
    conn = connect(cfg)
    try:
        r = conn.execute(
            "SELECT artpath FROM albums WHERE id=?", (album_id,)
        ).fetchone()
    finally:
        conn.close()
    if not r or not r["artpath"]:
        return None
    p = host_path(cfg, r["artpath"])
    return p if p and p.is_file() else None


__all__ = [
    "ALBUM_SORTS",
    "album",
    "album_art_path",
    "album_groups",
    "album_ids",
    "albums",
]
