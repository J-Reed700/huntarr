"""Artist canon & MusicBrainz resolution workflows (Layer 4)."""
from __future__ import annotations

import logging
from typing import Any

import requests

from huntarr import domain, mb
from huntarr import listenbrainz as lb
from huntarr.config import HuntarrConfig
from huntarr.library import open_library
from huntarr.ports import LibraryBackendError, LibraryOracle
from huntarr.state import HuntarrState

log = logging.getLogger(__name__)
_CANON_STALE_SECONDS = 604_800


def _open_library_optional(cfg: HuntarrConfig) -> LibraryOracle | None:
    try:
        return open_library(cfg)
    except (LibraryBackendError, OSError) as exc:
        log.debug("library backend unavailable during canon lookup: %s", exc)
        return None


def canon(
    cfg: HuntarrConfig,
    *,
    name: str = "",
    mbid: str = "",
    allow_refresh: bool = False,
    lib: LibraryOracle | None = None,
) -> dict[str, Any]:
    """Return an artist's ListenBrainz canon scored against wants and local library."""
    with HuntarrState(cfg.state_db) as st:
        if not mbid:
            try:
                hits = mb.search("artist", name, cfg=cfg)
                mbid = hits[0]["id"] if hits else ""
            except (requests.RequestException, ValueError, mb.MBUnavailable):
                pass
        if not mbid:
            return {"canon": [], "note": "no MusicBrainz artist match"}

        if not name:
            followed_row = st.artists.artist_by_mbid(mbid)
            if followed_row:
                name = followed_row["name"] or ""

        if st.artists.canon_age(mbid) > _CANON_STALE_SECONDS or allow_refresh:
            if not name:
                try:
                    art = mb.mb_get(f"/artist/{mbid}", {}, cfg=cfg)
                    name = str(art.get("name") or "")
                except (requests.RequestException, ValueError, mb.MBUnavailable):
                    pass
            try:
                rgs = mb.artist_release_groups(mbid, cfg=cfg)
            except (requests.RequestException, ValueError, mb.MBUnavailable):
                rgs = []
            rgs = [r for r in rgs if not r.get("secondary")]
            scores, complete = lb.canon_scores_checked(rgs, cfg=cfg)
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

        rows = st.artists.canon_for_artist(mbid)
        if not name and rows:
            name = rows[0]["artist"] or ""
        wm = st.want_queries.wants_status_map(
            [domain.request_key(r["rgid"]) for r in rows]
        )

    oracle = lib if lib is not None else _open_library_optional(cfg)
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
    return {
        "canon": out,
        "mbid": mbid,
        "owned": sum(1 for x in out if x["owned"]),
        "total": len(out),
    }


__all__ = ["canon"]
