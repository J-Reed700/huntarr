"""Navidrome album browse queries and cover-art lookup.

Layer 2 — read-only SQLite queries against ``navidrome.db``.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from music_scout.core.domain import LOSSLESS_FORMATS
from music_scout.data.library.backends.navidrome.common import (
    ALBUM_GROUP_KEYS,
    ALBUM_SORTS,
    album_clauses,
    album_select,
)
from music_scout.data.library.backends.navidrome_common import (
    NavidromeSchema,
    connect,
    find_album_art_file,
    host_path,
    library_path_map,
    resolve_media_path,
)


def albums(
    cfg: Any,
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
        schema = NavidromeSchema.detect(conn)
        sql, args = album_clauses(
            schema,
            q=q,
            artist=artist,
            genre=genre,
            label=label,
            year=year,
            decade=decade,
            year_from=year_from,
            year_to=year_to,
            filt=filt,
            fmt=fmt,
            albumtype=albumtype,
            added=added,
            letter=letter,
            min_tracks=min_tracks,
            max_tracks=max_tracks,
        )
        conn.execute("BEGIN")
        total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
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
        r["coverage"] = round(r["coverage"] or 0, 3)
        r["lossless_share"] = round(r["lossless_share"] or 0, 3)
    return {"total": total, "albums": rows, "offset": offset, "limit": limit}


def album_ids(cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        sql, args = album_clauses(schema, **kw)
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


def album_groups(
    cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
) -> dict[str, Any]:
    key = ALBUM_GROUP_KEYS.get(by)
    if not key:
        return {"by": by, "groups": [], "error": "unknown group key"}
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        sql, args = album_clauses(schema, **kw)
        rows = conn.execute(
            f"SELECT {key} AS k, COUNT(*) AS albums, SUM(tracks) AS tracks,"
            f" COUNT(DISTINCT artist) AS artists,"
            f" ROUND(AVG(lossless_share), 3), SUM(length) FROM ({sql})"
            f" GROUP BY k ORDER BY albums DESC, k LIMIT ?",
            [*args, limit],
        ).fetchall()
    finally:
        conn.close()
    return {
        "by": by,
        "groups": [
            {
                "key": str(r[0]),
                "albums": r[1],
                "tracks": r[2] or 0,
                "artists": r[3] or 0,
                "lossless_share": r[4] or 0,
                "hours": round((r[5] or 0) / 3600, 1),
            }
            for r in rows
        ],
    }


def _compute_missing_tracks(
    out: dict[str, Any],
    disc_totals: dict[int, int],
    have: set[tuple[int, int]],
    have_tracks_any_disc: set[int],
) -> list[str]:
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
        return missing_tracks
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
    return missing_tracks[:60]


def album(cfg: Any, album_id: int) -> dict[str, Any] | None:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        conn.execute("BEGIN")
        extra_parts = [
            f"{schema.album_sort_artist('a')} AS albumartist_sort",
            f"{schema.album_status('a')} AS albumstatus",
            f"{schema.album_disambig('a')} AS albumdisambig",
            f"{schema.album_catalognum('a')} AS catalognum",
            f"{schema.album_orig_year('a')} AS original_year",
            "a.id AS _nav_id",
            "COALESCE(a.embed_art_path, '') AS embed_art_path",
            f"{schema.album_library_id('a')} AS library_id",
        ]
        if "folder_ids" in schema.album_cols:
            extra_parts.append("a.folder_ids AS folder_ids")
        id_row = conn.execute(
            f"SELECT a.id FROM album a WHERE a.rowid = ? AND {schema.album_live('a')}",
            (int(album_id),),
        ).fetchone()
        if not id_row:
            return None
        nav_album_id = id_row[0]
        head = conn.execute(
            album_select(
                schema,
                extra_cols=", ".join(extra_parts),
                extra_mf_where="mf.album_id = ?",
            )
            + f" WHERE a.rowid = ? AND {schema.album_live('a')} GROUP BY a.rowid",
            (nav_album_id, int(album_id)),
        ).fetchone()
        if not head:
            return None

        art_file = find_album_art_file(cfg, conn, schema, head, lib_paths)
        out = dict(head)
        for hidden in ("_nav_id", "folder_ids", "embed_art_path", "library_id"):
            out.pop(hidden, None)

        items = [
            dict(r)
            for r in conn.execute(
                f"SELECT mf.rowid AS id, mf.disc_number AS disc, mf.track_number AS track,"
                f" mf.title, mf.artist, mf.duration AS length,"
                f" COALESCE(mf.bit_rate, 0) * 1000 AS bitrate,"
                f" {schema.mf_format('mf')} AS format,"
                f" {schema.mf_samplerate('mf')} AS samplerate,"
                f" {schema.mf_bitdepth('mf')} AS bitdepth,"
                f" {schema.mf_channels('mf')} AS channels,"
                f" {schema.mf_genre('mf')} AS genre,"
                f" {schema.mf_bpm('mf')} AS bpm,"
                f" {schema.mf_key('mf')} AS initial_key,"
                f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
                f" {schema.mf_mb_albumid('mf')} AS mb_albumid,"
                f" '' AS acoustid_id,"
                f" mf.path AS _raw_path,"
                f" {schema.mf_library_id('mf')} AS _lib_id,"
                f" {schema.mf_added_ts('mf')} AS added,"
                f" {schema.mf_comment('mf')} AS comments,"
                f" {schema.mf_has_lyrics('mf')} AS has_lyrics,"
                f" {schema.mf_mtime_ts('mf')} AS mtime,"
                f" {schema.mf_tracktotal('mf')} AS tracktotal"
                f" FROM media_file mf"
                f" WHERE mf.album_id = ? AND {schema.mf_live('mf')}"
                f" ORDER BY mf.disc_number, mf.track_number, mf.title COLLATE NOCASE",
                (nav_album_id,),
            )
        ]
    finally:
        conn.close()

    out["artpath"] = str(art_file) if art_file is not None else ""
    out["art_exists"] = bool(art_file and art_file.is_file())
    out["coverage"] = round(out.get("coverage") or 0, 3)
    out["lossless_share"] = round(out.get("lossless_share") or 0, 3)

    dirs: set[str] = set()
    missing_files = 0
    disc_totals: dict[int, int] = {}
    have: set[tuple[int, int]] = set()
    have_tracks_any_disc: set[int] = set()

    for it in items:
        raw_p = it.pop("_raw_path", "")
        lp = lib_paths.get(int(it.pop("_lib_id", 0) or 0), "")
        mapped = resolve_media_path(cfg, raw_p, lp)
        hp = host_path(cfg, raw_p, lp)
        it["exists"] = bool(hp and hp.is_file())
        if not it["exists"]:
            missing_files += 1
        it["path"] = mapped
        it["file"] = os.path.basename(mapped)
        if mapped:
            dirs.add(os.path.dirname(mapped))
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
    out["missing_tracks"] = _compute_missing_tracks(out, disc_totals, have, have_tracks_any_disc)
    return out


def album_art_path(cfg: Any, album_id: int) -> Path | None:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        cols = [
            "COALESCE(embed_art_path, '') AS embed_art_path",
            f"{schema.album_library_id('a')} AS library_id",
        ]
        if "folder_ids" in schema.album_cols:
            cols.append("folder_ids")
        row = conn.execute(
            f"SELECT {', '.join(cols)} FROM album a"
            f" WHERE a.rowid = ? AND {schema.album_live('a')}",
            (int(album_id),),
        ).fetchone()
        if not row:
            return None
        return find_album_art_file(cfg, conn, schema, row, lib_paths)
    finally:
        conn.close()
