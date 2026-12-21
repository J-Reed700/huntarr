"""Navidrome operational reads (reconcile, removal planning, recovery, downloads).

Layer 2 — read-only SQLite queries against ``navidrome.db``.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from typing import Any, cast

from music_scout.core.domain import chunked
from music_scout.data.library.backends.navidrome_common import (
    NavidromeSchema,
    connect,
    find_album_art_file,
    library_path_map,
    resolve_media_path,
)
from music_scout.data.removal.library_remove import Targets


def album_item_paths(cfg: Any, album_id: int) -> list[Any]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        rows = conn.execute(
            f"SELECT mf.path, {schema.mf_library_id('mf')}"
            f" FROM media_file mf"
            f" JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
            f" WHERE a.rowid = ? AND {schema.mf_live('mf')}",
            (int(album_id),),
        ).fetchall()
        return [
            resolve_media_path(cfg, r[0], lib_paths.get(int(r[1] or 0), ""))
            for r in rows
        ]
    finally:
        conn.close()


def removal_targets(
    cfg: Any,
    artists_list: list[str],
    album_ids_list: list[int],
    item_ids_list: list[int],
    *,
    item_columns: Sequence[str] = (),
    album_columns: Sequence[str] = (),
) -> Any:
    del item_columns, album_columns
    conn = connect(cfg)
    counts_by_aid: dict[int, int] = {}
    items: dict[int, dict[str, Any]] = {}
    albums_map: dict[int, dict[str, Any]] = {}
    try:
        schema = NavidromeSchema.detect(conn)
        a_live = schema.album_live("a")
        mf_live = schema.mf_live("mf")
        album_cols = (
            f"a.rowid AS id, a.album_artist AS albumartist, a.name AS album,"
            f" {schema.album_year('a')} AS year,"
            f" {schema.album_rgid('a')} AS rgid,"
            f" {schema.album_has_art('a')} AS has_art"
        )
        item_cols = (
            f"mf.rowid AS id, a.rowid AS album_id, mf.album_artist AS albumartist,"
            f" mf.artist, COALESCE(a.name, mf.album) AS album, mf.title,"
            f" mf.duration AS length, COALESCE(mf.bit_rate, 0) * 1000 AS bitrate,"
            f" {schema.mf_format('mf')} AS format"
        )
        item_join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {a_live}"

        for artist_chunk in chunked(artists_list, 400):
            qm = ",".join("?" * len(artist_chunk))
            for r in conn.execute(
                f"SELECT {album_cols} FROM album a WHERE {a_live} AND a.album_artist IN ({qm})",
                artist_chunk,
            ):
                albums_map[r["id"]] = dict(r)
            for r in conn.execute(
                f"SELECT {item_cols}{item_join} WHERE {mf_live} AND mf.album_artist IN ({qm})",
                artist_chunk,
            ):
                items[r["id"]] = dict(r)
        for aid_chunk in chunked(album_ids_list, 400):
            qm = ",".join("?" * len(aid_chunk))
            for r in conn.execute(
                f"SELECT {album_cols} FROM album a WHERE {a_live} AND a.rowid IN ({qm})",
                aid_chunk,
            ):
                albums_map[r["id"]] = dict(r)
            for r in conn.execute(
                f"SELECT {item_cols}{item_join} WHERE {mf_live} AND a.rowid IN ({qm})",
                aid_chunk,
            ):
                items[r["id"]] = dict(r)
        for iid_chunk in chunked(item_ids_list, 400):
            qm = ",".join("?" * len(iid_chunk))
            for r in conn.execute(
                f"SELECT {item_cols}{item_join} WHERE {mf_live} AND mf.rowid IN ({qm})",
                iid_chunk,
            ):
                items[r["id"]] = dict(r)

        touched = {r["album_id"] for r in items.values() if r["album_id"]}
        full = set(albums_map)
        partial: set[int] = set()
        need_counts = sorted(touched - full)
        for need_chunk in chunked(need_counts, 400):
            qm = ",".join("?" * len(need_chunk))
            for r in conn.execute(
                f"SELECT a.rowid AS album_id, COUNT(mf.rowid) AS n"
                f" FROM media_file mf"
                f" JOIN album a ON mf.album_id = a.id AND {a_live}"
                f" WHERE {mf_live} AND a.rowid IN ({qm})"
                f" GROUP BY a.rowid",
                need_chunk,
            ):
                counts_by_aid[r["album_id"]] = int(r["n"])
        mine_by_aid = Counter(r["album_id"] for r in items.values() if r["album_id"])
        for aid in need_counts:
            total = counts_by_aid.get(aid, 0)
            mine = mine_by_aid.get(aid, 0)
            if total > 0 and mine >= total:
                full.add(aid)
            else:
                partial.add(aid)
        missing_album_meta = sorted((full | partial) - set(albums_map))
        for meta_chunk in chunked(missing_album_meta, 400):
            qm = ",".join("?" * len(meta_chunk))
            for r in conn.execute(
                f"SELECT {album_cols} FROM album a WHERE {a_live} AND a.rowid IN ({qm})",
                meta_chunk,
            ):
                albums_map[r["id"]] = dict(r)
    finally:
        conn.close()
    return Targets(cast(Any, items), cast(Any, albums_map), full, partial, counts_by_aid)


def iter_recovery_items(
    cfg: Any,
    batch_size: int = 2000,
    *,
    connect_fn: Any = None,
) -> Iterator[list[Any]]:
    del connect_fn  # Navidrome opens cfg.navidrome_db directly
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        cur = conn.execute(
            f"SELECT mf.rowid, mf.path, a.rowid, mf.artist, mf.album_artist,"
            f"       COALESCE(a.name, mf.album), mf.title,"
            f"       mf.track_number, mf.disc_number, COALESCE(mf.year, 0),"
            f"       {schema.mf_format('mf')}, COALESCE(mf.bit_rate, 0) * 1000,"
            f"       mf.duration, {schema.mf_added_ts('mf')},"
            f"       {schema.mf_mb_albumid('mf')}, {schema.mf_mb_trackid('mf')},"
            f"       {schema.mf_library_id('mf')}"
            f" FROM media_file mf"
            f" LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
            f" WHERE {schema.mf_live('mf')}"
        )
        while True:
            raw_batch = cur.fetchmany(batch_size)
            if not raw_batch:
                break
            yield [
                (
                    r[0],
                    resolve_media_path(cfg, r[1], lib_paths.get(int(r[16] or 0), "")),
                    r[2],
                    r[3],
                    r[4],
                    r[5],
                    r[6],
                    r[7],
                    r[8],
                    r[9],
                    r[10],
                    r[11],
                    r[12],
                    r[13],
                    r[14],
                    r[15],
                )
                for r in raw_batch
            ]
    finally:
        conn.close()


def recovery_items_by_ids(
    cfg: Any,
    item_ids: list[int],
    *,
    connect_fn: Any = None,
) -> tuple[list[Any], dict[int, int]]:
    del connect_fn
    wanted = sorted({int(i) for i in item_ids})
    if not wanted:
        return [], {}
    rows: list[Any] = []
    album_totals: dict[int, int] = {}
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        for chunk in chunked(wanted, 400):
            qm = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT mf.rowid, mf.path, a.rowid, mf.album_artist, mf.artist,"
                f"       COALESCE(a.name, mf.album), mf.title, COALESCE(mf.year, 0),"
                f"       mf.track_number, {schema.mf_library_id('mf')}"
                f" FROM media_file mf"
                f" LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
                f" WHERE {schema.mf_live('mf')} AND mf.rowid IN ({qm})",
                chunk,
            ).fetchall():
                rows.append(
                    (
                        r[0],
                        resolve_media_path(cfg, r[1], lib_paths.get(int(r[9] or 0), "")),
                        r[2],
                        r[3],
                        r[4],
                        r[5],
                        r[6],
                        r[7],
                        r[8],
                    )
                )
        aids = sorted({int(r[2]) for r in rows if r[2]})
        for chunk in chunked(aids, 400):
            qm = ",".join("?" * len(chunk))
            for ar in conn.execute(
                f"SELECT a.rowid, COUNT(mf.rowid)"
                f" FROM media_file mf"
                f" JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
                f" WHERE {schema.mf_live('mf')} AND a.rowid IN ({qm})"
                f" GROUP BY a.rowid",
                chunk,
            ).fetchall():
                album_totals[int(ar[0])] = int(ar[1])
    finally:
        conn.close()
    return rows, album_totals


def download_selection_rows(
    cfg: Any,
    *,
    item_ids: Sequence[int] = (),
    album_ids: Sequence[int] = (),
    artists_list: Sequence[str] = (),
    max_files: int = 20_000,
) -> list[dict[str, Any]]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        a_live = schema.album_live("a")
        mf_live = schema.mf_live("mf")
        sql = (
            f"SELECT mf.rowid AS id, mf.path AS _raw_path, mf.title, mf.artist,"
            f" mf.album_artist AS albumartist, COALESCE(a.name, mf.album) AS album,"
            f" {schema.album_year('a')} AS year, mf.track_number AS track,"
            f" mf.disc_number AS disc, {schema.mf_disctotal('mf')} AS disctotal,"
            f" {schema.mf_format('mf')} AS format, a.rowid AS album_id,"
            f" {schema.mf_library_id('mf')} AS _lib_id"
            f" FROM media_file mf"
            f" LEFT JOIN album a ON a.id = mf.album_id AND {a_live}"
            f" WHERE {mf_live} AND %s"
        )
        art_cache: dict[int, str] = {}

        def _art_for(aid: int | None) -> str:
            if not aid:
                return ""
            if aid not in art_cache:
                cols = [
                    "COALESCE(embed_art_path, '') AS embed_art_path",
                    f"{schema.album_library_id('a')} AS library_id",
                ]
                if "folder_ids" in schema.album_cols:
                    cols.append("folder_ids")
                arow = conn.execute(
                    f"SELECT {', '.join(cols)} FROM album a WHERE a.rowid = ? AND {a_live}",
                    (aid,),
                ).fetchone()
                p = find_album_art_file(cfg, conn, schema, arow, lib_paths) if arow else None
                art_cache[aid] = str(p) if p is not None else ""
            return art_cache[aid]

        def _convert(rows: list[Any]) -> list[dict[str, Any]]:
            out_rows: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                raw_p = d.pop("_raw_path", "")
                lp = lib_paths.get(int(d.pop("_lib_id", 0) or 0), "")
                d["path"] = resolve_media_path(cfg, raw_p, lp)
                d["artpath"] = _art_for(d.get("album_id"))
                out_rows.append(d)
            return out_rows

        chunks: list[dict[str, Any]] = []
        ids = [int(x) for x in item_ids][:max_files]
        for part in chunked(ids, 400):
            chunks.extend(
                _convert(
                    conn.execute(
                        sql % f"mf.rowid IN ({','.join('?' * len(part))})", part
                    ).fetchall()
                )
            )
        aids = [int(x) for x in album_ids][:5000]
        for part in chunked(aids, 400):
            if len(chunks) > max_files + 1:
                break
            chunks.extend(
                _convert(
                    conn.execute(
                        sql % f"a.rowid IN ({','.join('?' * len(part))})", part
                    ).fetchall()
                )
            )
        artist_names_clean = [a for a in dict.fromkeys(artists_list) if a][:500]
        for artist_part in chunked(artist_names_clean, 400):
            if len(chunks) > max_files + 1:
                break
            chunks.extend(
                _convert(
                    conn.execute(
                        sql % f"mf.album_artist IN ({','.join('?' * len(artist_part))})",
                        artist_part,
                    ).fetchall()
                )
            )
        return chunks
    finally:
        conn.close()


def track_file_row(cfg: Any, item_id: int) -> dict[str, Any] | None:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        lib_paths = library_path_map(conn, schema)
        r = conn.execute(
            f"SELECT mf.path, mf.title, mf.artist, mf.track_number AS track,"
            f" {schema.mf_library_id('mf')} AS _lib_id"
            f" FROM media_file mf"
            f" WHERE mf.rowid = ? AND {schema.mf_live('mf')}",
            (int(item_id),),
        ).fetchone()
        if not r:
            return None
        lp = lib_paths.get(int(r["_lib_id"] or 0), "")
        return {
            "path": resolve_media_path(cfg, r["path"], lp),
            "title": r["title"],
            "artist": r["artist"],
            "track": r["track"],
        }
    finally:
        conn.close()
