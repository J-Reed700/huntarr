"""Navidrome facet queries (genres, albumtypes).

Layer 2 — read-only SQLite queries against ``navidrome.db``.
"""
from __future__ import annotations

from typing import Any

from music_scout.data.library.backends.navidrome_common import NavidromeSchema, connect


def genres(cfg: Any, limit: int = 200) -> list[dict[str, Any]]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        gn = schema.mf_genre("mf")
        return [
            {"genre": r[0], "items": r[1], "albums": r[2]}
            for r in conn.execute(
                f"SELECT {gn} AS g, COUNT(*), COUNT(DISTINCT mf.album_id)"
                f" FROM media_file mf"
                f" WHERE {schema.mf_live('mf')} AND {gn} != ''"
                f" GROUP BY g ORDER BY COUNT(*) DESC LIMIT ?",
                (limit,),
            )
        ]
    finally:
        conn.close()


def albumtypes(cfg: Any) -> list[dict[str, Any]]:
    conn = connect(cfg)
    try:
        schema = NavidromeSchema.detect(conn)
        at = schema.album_type("a")
        return [
            {"type": r[0] or "", "count": r[1]}
            for r in conn.execute(
                f"SELECT {at} AS t, COUNT(*) FROM album a"
                f" WHERE {schema.album_live('a')}"
                f" GROUP BY t ORDER BY COUNT(*) DESC"
            )
        ]
    finally:
        conn.close()
