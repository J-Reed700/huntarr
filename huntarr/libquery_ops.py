"""Dedicated read-only beets DB queries for internal L4 orchestrators
(``removal_plan``, ``recovery``, ``downloads``, ``reconcile``).

Layer 2 — eliminates raw SQL leaks from Layer 4 modules.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.domain import chunked
from huntarr.helpers.library_remove import Targets, resolve_targets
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


# What removal_targets reads of each album to give it rgid and has_art.
_RELEASE_GROUP_AND_ART = ("mb_releasegroupid", "artpath")


def removal_targets(
    cfg: HuntarrConfig,
    artists_list: list[str],
    album_ids_list: list[int],
    item_ids_list: list[int],
    *,
    item_columns: Sequence[str],
    album_columns: Sequence[str],
) -> Targets:
    """Resolve a removal request with the removal helper's own resolver, so
    the plan fingerprints exactly what the job will remove. Rows come back as
    dicts that hold *item_columns* and *album_columns*; albums gain ``rgid``
    (release group) and ``has_art``."""
    conn = connect(cfg)
    try:
        t = resolve_targets(conn, artists_list, album_ids_list, item_ids_list, item_columns=item_columns,
                            album_columns=(*album_columns, *_RELEASE_GROUP_AND_ART))
    finally:
        conn.close()
    return t._replace(
        items={iid: dict(r) for iid, r in t.items.items()},
        albums={aid: {**dict(r), "rgid": r["mb_releasegroupid"], "has_art": bool(r["artpath"])}
                for aid, r in t.albums.items()},
    )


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
