"""Shared read-only beets DB helpers, constants, and schema-safe SQL builders.

Layer 2 — uses ``huntarr.db.open_readonly_db``, ``huntarr.domain``, and
``huntarr.library`` schema-aware helpers.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.db import open_readonly_db
from huntarr.domain import (
    LOSSLESS_SQL,
    chunked,
    container_to_host_path,
)
from huntarr.library_backends.beets_oracle import album_total_subquery, has_items_column

_LOSSLESS_EXPR = f"UPPER(COALESCE(i.format,'')) IN {LOSSLESS_SQL}"
_TRACK_FROM = " FROM items i LEFT JOIN albums a ON i.album_id=a.id"

_ADDED_WINDOWS = {
    "1d": 86_400,
    "7d": 7 * 86_400,
    "30d": 30 * 86_400,
    "90d": 90 * 86_400,
    "365d": 365 * 86_400,
}


def connect(cfg: HuntarrConfig) -> sqlite3.Connection:
    return open_readonly_db(cfg.beets_db, timeout=15.0)


def host_path(cfg: HuntarrConfig, raw: str | bytes | None) -> Path | None:
    """Strictly confine container paths beneath ``cfg.music_root``."""
    return container_to_host_path(cfg, raw)


def text(raw: Any) -> str:
    if raw is None:
        return ""
    return raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)


def _chunked_in(col: str, values: list[str], negate: bool = False) -> tuple[str, list[str]]:
    if not values:
        return ("1" if negate else "0"), []
    parts: list[str] = []
    args: list[str] = []
    op = "NOT IN" if negate else "IN"
    joiner = " AND " if negate else " OR "
    for batch in chunked(values, 400):
        ph = ",".join("?" * len(batch))
        parts.append(f"{col} {op} ({ph})")
        args.extend(batch)
    return "(" + joiner.join(parts) + ")", args


def _split_filters(filt: str) -> list[str]:
    return [f.strip() for f in (filt or "").split(",") if f.strip()]


def disctotal_expr(has_disctotal: bool, alias: str = "i") -> str:
    """Schema-safe SQL expression for an album's disc count."""
    if has_disctotal:
        return f"COALESCE(MAX({alias}.disctotal), 1)"
    return f"COALESCE(MAX(NULLIF({alias}.disc, 0)), 1)"


def album_select(has_disctotal: bool, extra_album_cols: str = "") -> str:
    """Build the canonical album SELECT + JOIN using a schema-safe total subquery."""
    subq = album_total_subquery(has_disctotal)
    dt_expr = disctotal_expr(has_disctotal)
    extra = f" {extra_album_cols.strip().rstrip(',')}," if extra_album_cols.strip() else ""
    return (
        f"SELECT a.id, a.albumartist AS artist, a.album, a.year, a.genre, a.albumtype,"
        f" a.mb_releasegroupid AS rgid, a.mb_albumid, a.comp, a.label, a.country,"
        f" a.mb_albumartistid, a.added AS album_added,{extra}"
        f" CASE WHEN a.artpath IS NULL OR a.artpath = '' OR a.artpath = X'' THEN 0 ELSE 1 END AS has_art,"
        f" COUNT(i.id) AS tracks,"
        f" COALESCE(MAX(_at.expected_tracks), 0) AS tracktotal,"
        f" {dt_expr} AS disctotal,"
        f" SUM(CASE WHEN {_LOSSLESS_EXPR} THEN 1 ELSE 0 END) AS lossless,"
        f" CAST(SUM(CASE WHEN {_LOSSLESS_EXPR} THEN 1 ELSE 0 END) AS REAL) / MAX(COUNT(i.id),1) AS lossless_share,"
        f" CASE WHEN COALESCE(MAX(_at.expected_tracks),0) > 0"
        f"      THEN CAST(COUNT(i.id) AS REAL) / MAX(_at.expected_tracks) ELSE 1.0 END AS coverage,"
        f" GROUP_CONCAT(DISTINCT UPPER(i.format)) AS formats,"
        f" MAX(i.bitrate) AS max_bitrate, MAX(i.bitdepth) AS max_bitdepth,"
        f" MAX(i.samplerate) AS max_samplerate,"
        f" COALESCE(SUM(i.length),0) AS length,"
        f" MAX(i.added) AS added_ts"
        f" FROM albums a"
        f" LEFT JOIN items i ON i.album_id = a.id"
        f" {subq}"
    )


__all__ = [
    "_ADDED_WINDOWS",
    "_LOSSLESS_EXPR",
    "_TRACK_FROM",
    "_chunked_in",
    "_split_filters",
    "album_select",
    "album_total_subquery",
    "connect",
    "disctotal_expr",
    "has_items_column",
    "host_path",
    "text",
]
