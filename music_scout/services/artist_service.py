"""Artist canon & MusicBrainz resolution workflows (Layer 4)."""
from __future__ import annotations

import logging
from typing import Any

import requests

from music_scout.clients import listenbrainz as lb
from music_scout.clients import mb
from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import LibraryBackendError, LibraryOracle
from music_scout.data.library.library import open_library
from music_scout.data.state import MusicScoutState

log = logging.getLogger(__name__)
_CANON_STALE_SECONDS = 604_800


_UPSTREAM_MB_ERRORS = (requests.RequestException, ValueError, mb.MBUnavailable)


def _open_library_optional(cfg: MusicScoutConfig) -> LibraryOracle | None:
    try:
        return open_library(cfg)
    except (LibraryBackendError, OSError) as exc:
        log.debug("library backend unavailable during canon lookup: %s", exc)
        return None


def _resolve_artist_mbid(cfg: MusicScoutConfig, name: str) -> str:
    try:
        hits = mb.search("artist", name, cfg=cfg)
        return str(hits[0].get("id") or "") if hits else ""
    except _UPSTREAM_MB_ERRORS as exc:
        log.debug("MusicBrainz artist search failed for %r: %s", name, exc)
        return ""


def _fetch_artist_name(cfg: MusicScoutConfig, mbid: str) -> str:
    try:
        art = mb.mb_get(f"/artist/{mbid}", {}, cfg=cfg)
        return str(art.get("name") or "")
    except _UPSTREAM_MB_ERRORS as exc:
        log.debug("MusicBrainz artist lookup failed for %s: %s", mbid, exc)
        return ""


def _fetch_canon_scores(cfg: MusicScoutConfig, mbid: str) -> tuple[list[dict[str, Any]], bool]:
    try:
        rgs = mb.artist_release_groups(mbid, cfg=cfg)
    except _UPSTREAM_MB_ERRORS as exc:
        log.debug("MusicBrainz release-groups lookup failed for %s: %s", mbid, exc)
        rgs = []
    rgs = [r for r in rgs if not r.get("secondary")]
    return lb.canon_scores_checked(rgs, cfg=cfg)


def _annotate_canon_rows(
    cfg: MusicScoutConfig,
    name: str,
    rows: list[Any],
    wm: dict[str, dict[str, Any]],
    oracle: LibraryOracle | None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        owned, have, album_id = False, 0, None
        if oracle is not None:
            res = oracle.lookup_owned(
                name, r["album"], rgid=r["rgid"], min_coverage=cfg.owned_coverage
            )
            owned, have, album_id = res.owned, res.item_count, res.album_id
        out.append(
            {
                "rgid": r["rgid"],
                "album": r["album"],
                "year": r["year"],
                "score": r["score"],
                "owned": owned,
                "have": have,
                "album_id": album_id,
                "want": wm.get(domain.request_key(r["rgid"])),
            }
        )
    return out


def _load_canon_state(
    st: MusicScoutState, mbid: str, name: str
) -> tuple[str, list[Any], dict[str, dict[str, Any]]]:
    rows = st.artists.canon_for_artist(mbid)
    if not name and rows:
        name = rows[0]["artist"] or ""
    wm = st.want_queries.wants_status_map(
        [domain.request_key(r["rgid"]) for r in rows]
    )
    return name, rows, wm


def canon(
    cfg: MusicScoutConfig,
    *,
    name: str = "",
    mbid: str = "",
    allow_refresh: bool = False,
    lib: LibraryOracle | None = None,
) -> dict[str, Any]:
    """Return an artist's ListenBrainz canon scored against wants and local library.

    Never holds ``MusicScoutState`` open across MusicBrainz / ListenBrainz network calls.
    """
    if not mbid:
        mbid = _resolve_artist_mbid(cfg, name)
    if not mbid:
        return {"canon": [], "note": "no MusicBrainz artist match"}

    if name and allow_refresh:
        stale = True
    else:
        with MusicScoutState(cfg.state_db) as st:
            if not name:
                followed_row = st.artists.artist_by_mbid(mbid)
                if followed_row:
                    name = followed_row["name"] or ""
            stale = allow_refresh or st.artists.canon_age(mbid) > _CANON_STALE_SECONDS
            if not stale:
                name, rows, wm = _load_canon_state(st, mbid, name)

    if stale:
        if not name:
            name = _fetch_artist_name(cfg, mbid)
        scores, complete = _fetch_canon_scores(cfg, mbid)
        with MusicScoutState(cfg.state_db) as st:
            if complete:
                with st.transaction():
                    for c in scores:
                        st.artists.upsert_canon(
                            c["rgid"],
                            mbid,
                            name,
                            c["name"],
                            c.get("year") or 0,
                            c["score"],
                            "",
                        )
            name, rows, wm = _load_canon_state(st, mbid, name)

    oracle = lib if lib is not None else _open_library_optional(cfg)
    out = _annotate_canon_rows(cfg, name, rows, wm, oracle)
    return {
        "canon": out,
        "mbid": mbid,
        "owned": sum(1 for x in out if x["owned"]),
        "total": len(out),
    }


__all__ = ["canon"]
