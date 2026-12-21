"""Navidrome album play-count reader implementing ``music_scout.ports.PlayCountReader``.

Layer 2 — encapsulates read-only ``navidrome.db`` annotation SQL so Layer 4
``music_scout.seeding`` carries zero direct SQL or ``open_readonly_db`` calls.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

from music_scout.core import domain
from music_scout.infra import db

log = logging.getLogger("music_scout.library_backends.navidrome")


def album_play_counts(cfg: Any) -> dict[tuple[str, str], int]:
    """Return ``{(norm_artist, norm_album): play_count}`` from ``navidrome.db``."""
    nd_path = getattr(cfg, "navidrome_db", None)
    if not nd_path or not Path(nd_path).exists():
        return {}
    plays: dict[tuple[str, str], int] = {}
    nd: sqlite3.Connection | None = None
    try:
        nd = db.open_readonly_db(Path(nd_path))
        for name, artist, count in nd.execute(
            "SELECT al.name, al.album_artist, an.play_count"
            " FROM album al JOIN annotation an"
            " ON an.item_id=al.id AND an.item_type='album'"
            " WHERE an.play_count > 0"
        ):
            key = (domain.norm_artist(artist or ""), domain.norm_album(name or ""))
            if key[0] and key[1]:
                plays[key] = plays.get(key, 0) + int(count or 0)
    except (sqlite3.Error, OSError) as exc:
        log.debug("play-weight read failed: %s", exc)
        return {}
    finally:
        if nd is not None:
            nd.close()
    return plays


class NavidromePlayCountReader:
    """``PlayCountReader`` implementation backed by ``navidrome.db``."""

    def album_play_counts(self, cfg: Any) -> dict[tuple[str, str], int]:
        return album_play_counts(cfg)


__all__ = ["NavidromePlayCountReader", "album_play_counts"]
