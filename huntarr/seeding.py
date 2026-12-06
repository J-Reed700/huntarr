"""Want seeding (gapfill, lossless upgrades, weekly auto-reseed) & Navidrome play-weighting.

Layer 4 — reads beets/Navidrome via ``libquery`` / ``db`` and writes wants via ``HuntarrState``.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time

from huntarr import db, domain, libquery
from huntarr.config import HuntarrConfig
from huntarr.state import HuntarrState

log = logging.getLogger("huntarr.pipeline")


def gap_rows(
    cfg: HuntarrConfig,
    coverage: float | None = None,
    min_missing: int = 2,
    min_expected: int = 4,
    max_expected: int = 40,
) -> list[tuple[int, str, str, int, int, int]]:
    """Partial albums in beets: ``(id, artist, album, year, have, expected)``."""
    return libquery.gap_rows(
        cfg,
        coverage=coverage,
        min_missing=min_missing,
        min_expected=min_expected,
        max_expected=max_expected,
    )


def lossy_rows(
    cfg: HuntarrConfig,
    min_tracks: int = 4,
) -> list[tuple[int, str, str, int, int]]:
    """Zero-lossless albums in beets: ``(id, artist, album, year, n)``."""
    return libquery.lossy_rows(cfg, min_tracks=min_tracks)


def seed_gaps(
    cfg: HuntarrConfig,
    state: HuntarrState,
    *,
    coverage: float | None = None,
    min_missing: int = 2,
    min_expected: int = 4,
    max_expected: int = 40,
    limit: int = 0,
    apply: bool = True,
    rows: list[tuple[int, str, str, int, int, int]] | None = None,
) -> int:
    if rows is None:
        rows = gap_rows(cfg, coverage, min_missing, min_expected, max_expected)
    if limit > 0:
        rows = rows[:limit]
    if not apply:
        return len(rows)
    be = (getattr(cfg, "library_backend", "beets") or "beets").strip().lower()
    new = 0
    with state.transaction():
        for album_id, artist, album, year, _have, expected in rows:
            new += int(
                state.upsert_want(
                    f"gapfill:{be}:{album_id}",
                    artist,
                    album,
                    year or 0,
                    int(expected),
                    "gapfill",
                    cfg=cfg,
                )
            )
    return new


def seed_upgrades(
    cfg: HuntarrConfig,
    state: HuntarrState,
    *,
    min_tracks: int = 4,
    limit: int = 0,
    apply: bool = True,
    rows: list[tuple[int, str, str, int, int]] | None = None,
) -> int:
    if rows is None:
        rows = lossy_rows(cfg, min_tracks)
    if limit > 0:
        rows = rows[:limit]
    if not apply:
        return len(rows)
    be = (getattr(cfg, "library_backend", "beets") or "beets").strip().lower()
    new = 0
    with state.transaction():
        for album_id, artist, album, year, n in rows:
            new += int(
                state.upsert_want(
                    f"upgrade:{be}:{album_id}",
                    artist,
                    album,
                    year or 0,
                    n,
                    "upgrade",
                    cfg=cfg,
                )
            )
    return new


def auto_reseed(cfg: HuntarrConfig, state: HuntarrState) -> dict[str, int] | None:
    """Weekly maintenance re-scan of beets for active gapfill/upgrade programs."""
    try:
        last = float(state.get_meta("last_reseed", "0"))
    except ValueError:
        last = 0.0
    if time.time() - last < 7 * 86_400:
        return None
    out: dict[str, int] = {}
    if state.source_active("gapfill"):
        out["gapfill"] = seed_gaps(cfg, state, coverage=cfg.owned_coverage, apply=True)
    if state.source_active("upgrade"):
        out["upgrade"] = seed_upgrades(cfg, state, apply=True)
    state.set_meta("last_reseed", str(time.time()))
    if any(out.values()):
        log.info("auto-reseed: %s", out)
        state.log_event("reseed", detail=json.dumps(out))
    return out


def apply_play_weights(cfg: HuntarrConfig, state: HuntarrState) -> int:
    """Weight active backlog wants (gapfill/upgrade/saved/saved_albums) by
    Navidrome play count within ``-40..0``.

    Sums duplicate ``(artist, album)`` rows and never overwrites operator or
    urgent priorities (``priority <= PRIORITY_OPERATOR``) or non-backlog sources.
    """
    if not cfg.navidrome_db.exists():
        return 0
    plays: dict[tuple[str, str], int] = {}
    nd: sqlite3.Connection | None = None
    try:
        nd = db.open_readonly_db(cfg.navidrome_db)
        for name, artist, n in nd.execute(
            "SELECT al.name, al.album_artist, an.play_count"
            " FROM album al JOIN annotation an"
            " ON an.item_id=al.id AND an.item_type='album'"
            " WHERE an.play_count > 0"
        ):
            key = (domain.norm_artist(artist or ""), domain.norm_album(name or ""))
            if key[0] and key[1]:
                plays[key] = plays.get(key, 0) + int(n or 0)
    except (sqlite3.Error, OSError) as exc:
        log.debug("play-weight read failed: %s", exc)
        return 0
    finally:
        if nd is not None:
            nd.close()
    if not plays:
        return 0

    pairs: list[tuple[int, int]] = []
    backlog_sources = ("gapfill", "upgrade", "saved", "saved_albums")
    for want in state.all_open():
        if want.source not in backlog_sources or want.priority <= domain.PRIORITY_OPERATOR:
            continue
        n = plays.get((domain.norm_artist(want.artist), domain.norm_album(want.album)), 0)
        prio = -min(n, 40)
        if prio != want.priority:
            pairs.append((want.id, prio))
    if not pairs:
        return 0
    return state.bulk_set_priority(pairs)


__all__ = [
    "apply_play_weights",
    "auto_reseed",
    "gap_rows",
    "lossy_rows",
    "seed_gaps",
    "seed_upgrades",
]
