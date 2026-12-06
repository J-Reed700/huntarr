"""Facet vocabularies: the genres and album types the browse filters offer.

Layer 2 — strictly read-only SQLite access via ``huntarr.libquery_common``.
"""
from __future__ import annotations

from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.libquery_common import connect


def genres(cfg: HuntarrConfig, limit: int = 200) -> list[dict[str, Any]]:
    conn = connect(cfg)
    try:
        return [
            {"genre": r[0], "items": r[1], "albums": r[2]}
            for r in conn.execute(
                "SELECT genre, COUNT(*), COUNT(DISTINCT album_id) FROM items"
                " WHERE genre != '' GROUP BY genre ORDER BY COUNT(*) DESC LIMIT ?",
                (limit,),
            )
        ]
    finally:
        conn.close()


def albumtypes(cfg: HuntarrConfig) -> list[dict[str, Any]]:
    conn = connect(cfg)
    try:
        return [
            {"type": r[0] or "", "count": r[1]}
            for r in conn.execute(
                "SELECT albumtype, COUNT(*) FROM albums GROUP BY albumtype"
                " ORDER BY COUNT(*) DESC"
            )
        ]
    finally:
        conn.close()


__all__ = [
    "albumtypes",
    "genres",
]
