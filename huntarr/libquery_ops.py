"""Dedicated read-only beets DB queries for internal L4 orchestrators
(``libops``, ``recovery``, ``downloads``, ``reconcile``).

Layer 2 — eliminates raw SQL leaks from Layer 4 modules.
"""
from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterator
from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.domain import chunked
from huntarr.libquery_common import connect, disctotal_expr, has_items_column


def album_item_paths(cfg: HuntarrConfig, album_id: int) -> list[Any]:
    """Return raw beets ``items.path`` values for *album_id*."""
    conn = connect(cfg)
    try:
        return [
            r[0]
            for r in conn.execute(
                "SELECT path FROM items WHERE album_id = ?", (album_id,)
            ).fetchall()
        ]
    finally:
        conn.close()


def removal_targets(
    cfg: HuntarrConfig,
    artists_list: list[str],
    album_ids_list: list[int],
    item_ids_list: list[int],
) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], set[int], set[int], dict[int, int]]:
    """Resolve beets items/albums affected by a removal request.

    Returns ``(items_by_id, albums_by_id, full_album_ids, partial_album_ids, counts_by_aid)``.
    """
    album_cols = (
        "id, albumartist, album, year, mb_releasegroupid AS rgid,"
        " artpath IS NOT NULL AND artpath != '' AND artpath != X'' AS has_art"
    )
    item_cols = "id, album_id, albumartist, artist, album, title, length, bitrate, format"
    conn = connect(cfg)
    counts_by_aid: dict[int, int] = {}
    items: dict[int, dict[str, Any]] = {}
    albums_map: dict[int, dict[str, Any]] = {}
    try:
        for chunk in chunked(artists_list, 400):
            qm = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT {album_cols} FROM albums WHERE albumartist IN ({qm})", chunk
            ):
                albums_map[r["id"]] = dict(r)
            for r in conn.execute(
                f"SELECT {item_cols} FROM items WHERE albumartist IN ({qm})", chunk
            ):
                items[r["id"]] = dict(r)
        for chunk in chunked(album_ids_list, 400):
            qm = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT {album_cols} FROM albums WHERE id IN ({qm})", chunk
            ):
                albums_map[r["id"]] = dict(r)
            for r in conn.execute(
                f"SELECT {item_cols} FROM items WHERE album_id IN ({qm})", chunk
            ):
                items[r["id"]] = dict(r)
        for chunk in chunked(item_ids_list, 400):
            qm = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT {item_cols} FROM items WHERE id IN ({qm})", chunk
            ):
                items[r["id"]] = dict(r)

        touched = {r["album_id"] for r in items.values() if r["album_id"]}
        full = set(albums_map)
        partial: set[int] = set()
        need_counts = sorted(touched - full)
        for chunk in chunked(need_counts, 400):
            qm = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT album_id, COUNT(*) AS n FROM items WHERE album_id IN ({qm}) GROUP BY album_id",
                chunk,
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
        for chunk in chunked(missing_album_meta, 400):
            qm = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT {album_cols} FROM albums WHERE id IN ({qm})", chunk
            ):
                albums_map[r["id"]] = dict(r)
    finally:
        conn.close()
    return items, albums_map, full, partial, counts_by_aid


def iter_recovery_items(
    cfg: HuntarrConfig,
    batch_size: int = 2000,
    *,
    connect_fn: Any = None,
) -> Iterator[list[sqlite3.Row]]:
    """Stream all beets item rows needed by recovery disk scans in bounded batches."""
    conn = (connect_fn or connect)(cfg)
    try:
        cur = conn.execute(
            "SELECT i.id, i.path, i.album_id, i.artist, i.albumartist, i.album,"
            "       i.title, i.track, i.disc, i.year, i.format, i.bitrate,"
            "       i.length, i.added, i.mb_albumid, i.mb_trackid"
            "  FROM items i"
        )
        while True:
            batch = cur.fetchmany(batch_size)
            if not batch:
                break
            yield batch
    finally:
        conn.close()


def recovery_items_by_ids(
    cfg: HuntarrConfig,
    item_ids: list[int],
    *,
    connect_fn: Any = None,
) -> tuple[list[sqlite3.Row], dict[int, int]]:
    """Fetch item rows and per-album total track counts for recovery verification."""
    wanted = sorted({int(i) for i in item_ids})
    if not wanted:
        return [], {}
    rows: list[sqlite3.Row] = []
    album_totals: dict[int, int] = {}
    conn = (connect_fn or connect)(cfg)
    try:
        for chunk in chunked(wanted, 400):
            qmarks = ",".join("?" * len(chunk))
            rows.extend(
                conn.execute(
                    "SELECT id, path, album_id, albumartist, artist, album, title, year, track"
                    f"  FROM items WHERE id IN ({qmarks})",
                    chunk,
                ).fetchall()
            )
        aids = sorted({int(r[2]) for r in rows if r[2]})
        for chunk in chunked(aids, 400):
            qmarks = ",".join("?" * len(chunk))
            for ar in conn.execute(
                f"SELECT album_id, COUNT(*) FROM items WHERE album_id IN ({qmarks}) GROUP BY album_id",
                chunk,
            ).fetchall():
                album_totals[int(ar[0])] = int(ar[1])
    finally:
        conn.close()
    return rows, album_totals


def download_selection_rows(
    cfg: HuntarrConfig,
    *,
    item_ids: list[int] = (),
    album_ids: list[int] = (),
    artists_list: list[str] = (),
    max_files: int = 20_000,
) -> list[dict[str, Any]]:
    """Fetch deduplicated beets rows for building a download bundle."""
    conn = connect(cfg)
    try:
        dt_expr = disctotal_expr(has_items_column(conn, "disctotal"))
        sql = (
            f"SELECT i.id, i.path, i.title, i.artist, i.albumartist, a.album, a.year,"
            f" i.track, i.disc, {dt_expr} AS disctotal, i.format, i.album_id, a.artpath"
            " FROM items i LEFT JOIN albums a ON a.id = i.album_id WHERE %s GROUP BY i.id"
        )
        chunks: list[dict[str, Any]] = []
        ids = [int(x) for x in item_ids][:max_files]
        for part in chunked(ids, 400):
            chunks.extend(
                dict(r)
                for r in conn.execute(
                    sql % f"i.id IN ({','.join('?' * len(part))})", part
                ).fetchall()
            )
        aids = [int(x) for x in album_ids][:5000]
        for part in chunked(aids, 400):
            if len(chunks) > max_files + 1:
                break
            chunks.extend(
                dict(r)
                for r in conn.execute(
                    sql % f"i.album_id IN ({','.join('?' * len(part))})", part
                ).fetchall()
            )
        artist_names_clean = [a for a in dict.fromkeys(artists_list) if a][:500]
        for part in chunked(artist_names_clean, 400):
            if len(chunks) > max_files + 1:
                break
            chunks.extend(
                dict(r)
                for r in conn.execute(
                    sql % f"i.albumartist IN ({','.join('?' * len(part))})", part
                ).fetchall()
            )
        return chunks
    finally:
        conn.close()


def track_file_row(cfg: HuntarrConfig, item_id: int) -> dict[str, Any] | None:
    """Fetch minimal path + naming columns for a single track download."""
    conn = connect(cfg)
    try:
        r = conn.execute(
            "SELECT i.path, i.title, i.artist, i.track FROM items i WHERE i.id = ?",
            (item_id,),
        ).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


__all__ = [
    "album_item_paths",
    "download_selection_rows",
    "iter_recovery_items",
    "recovery_items_by_ids",
    "removal_targets",
    "track_file_row",
]
