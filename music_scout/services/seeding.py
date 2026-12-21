"""Want seeding (gapfill, lossless upgrades, weekly auto-reseed) & Navidrome play-weighting.

Layer 4 — reads library/play counts via ports (``libquery`` / ``PlayCountReader``)
and writes wants via ``MusicScoutState``. Zero direct DB/SQL coupling.
"""
from __future__ import annotations

import json
import logging
import time

from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import PlayCountReader
from music_scout.core.refusal import Refusal, Refused
from music_scout.data import blocklist
from music_scout.data.library import backends as library_backends
from music_scout.data.library.libquery import facade as libquery
from music_scout.data.state import MusicScoutState

log = logging.getLogger("music_scout.pipeline")


def gap_rows(
    cfg: MusicScoutConfig,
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
    cfg: MusicScoutConfig,
    min_tracks: int = 4,
) -> list[tuple[int, str, str, int, int]]:
    """Zero-lossless albums in beets: ``(id, artist, album, year, n)``."""
    return libquery.lossy_rows(cfg, min_tracks=min_tracks)


def seed_gaps(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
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
    new = 0
    with state.transaction():
        for album_id, artist, album, year, _have, expected in rows:
            new += int(
                state.wants.upsert_want(
                    domain.library_want_key("gapfill", cfg.library_backend, album_id),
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
    cfg: MusicScoutConfig,
    state: MusicScoutState,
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
    new = 0
    with state.transaction():
        for album_id, artist, album, year, n in rows:
            new += int(
                state.wants.upsert_want(
                    domain.library_want_key("upgrade", cfg.library_backend, album_id),
                    artist,
                    album,
                    year or 0,
                    n,
                    "upgrade",
                    cfg=cfg,
                )
            )
    return new


def auto_reseed(cfg: MusicScoutConfig, state: MusicScoutState) -> dict[str, int] | None:
    """Weekly maintenance re-scan of beets for running (started, not paused) programs."""
    try:
        last = float(state.events.get_meta("last_reseed", "0"))
    except ValueError:
        last = 0.0
    if time.time() - last < 7 * 86_400:
        return None
    out: dict[str, int] = {}
    if state.sources.program_running("gapfill"):
        out["gapfill"] = seed_gaps(cfg, state, coverage=cfg.owned_coverage, apply=True)
    if state.sources.program_running("upgrade"):
        out["upgrade"] = seed_upgrades(cfg, state, apply=True)
    state.events.set_meta("last_reseed", str(time.time()))
    if any(out.values()):
        log.info("auto-reseed: %s", out)
        state.events.log_event("reseed", detail=json.dumps(out))
    return out


def apply_play_weights(
    cfg: MusicScoutConfig,
    state: MusicScoutState,
    *,
    play_reader: PlayCountReader | None = None,
) -> int:
    """Weight open backlog wants (only gapfill/upgrade/saved/saved_albums sources want
    them) by Navidrome play count within ``-40..0``.

    Sums duplicate ``(artist, album)`` rows and never overwrites operator or
    urgent priorities (``priority <= PRIORITY_OPERATOR``) or wants another source wants.
    """
    if play_reader is None:
        reader = library_backends.get_backend("navidrome")
        if not isinstance(reader, PlayCountReader):
            return 0
        play_reader = reader
    plays = play_reader.album_play_counts(cfg)
    if not plays:
        return 0

    pairs: list[tuple[int, int]] = []
    for want in state.want_queries.open_wants_only_from(("gapfill", "upgrade", "saved", "saved_albums")):
        if want.priority <= domain.PRIORITY_OPERATOR:
            continue
        n = plays.get((domain.norm_artist(want.artist), domain.norm_album(want.album)), 0)
        prio = -min(n, 40)
        if prio != want.priority:
            pairs.append((want.id, prio))
    if not pairs:
        return 0
    return state.wants.bulk_set_priority(pairs)


# The wants an operator can ask for on a library album.
LIBRARY_WANT_KINDS = ("gapfill", "upgrade")


def request_album(cfg: MusicScoutConfig, album_id: int, kind: str, expected: int) -> dict:
    """Turn a library album into a want: complete (gapfill) or upgrade.
    *expected* is the track count the caller expects when beets has none.
    Returns ``{"added": ...}`` and, when the album needs nothing, a detail."""
    a = libquery.album(cfg, album_id)
    if not a:
        raise Refused(Refusal.NOT_FOUND, "unknown album")
    if blocklist.is_blocked(a["artist"], cfg):
        raise blocklist.refusal(a["artist"])
    total = a.get("tracktotal") or expected or None
    if kind == "gapfill" and total and a["tracks"] >= total:
        return {"added": False, "detail": "album is already complete"}
    if kind == "upgrade" and (a.get("lossless_share") or 0) >= 1:
        return {"added": False, "detail": "album is already lossless"}
    key = domain.library_want_key(kind, cfg.library_backend, album_id)
    album = (key, a["artist"], a["album"], a.get("year") or 0, total)
    with MusicScoutState(cfg.state_db) as st, st.transaction():
        # The program's album, and the user's own request: hunted while the program is
        # paused, kept when it is cleared.
        added = st.wants.upsert_want(*album, kind, resurrect=True, cfg=cfg)
        added = st.wants.upsert_want(*album, "request", cfg=cfg) or added
        if added:
            st.wants.set_priority(key, domain.PRIORITY_OPERATOR)
            st.events.log_event(
                "request", a["artist"], a["album"], f"{kind} from library via ui"
            )
    return {"added": bool(added)}


__all__ = [
    "LIBRARY_WANT_KINDS",
    "apply_play_weights",
    "auto_reseed",
    "gap_rows",
    "lossy_rows",
    "request_album",
    "seed_gaps",
    "seed_upgrades",
]
