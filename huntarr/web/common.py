"""Shared helpers for route modules: the owned-oracle cache, state/DB
context managers, and pass requests.

Request paths only read job state; the scheduler settles and finalizes jobs
and spawns every pass.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any

from huntarr import domain, http_client, library as library_mod, pass_trigger
from huntarr.config import HuntarrConfig
from huntarr.jobs import Jobs
from huntarr.library import BeetsLibrary
from huntarr.state import HuntarrState

log = logging.getLogger("huntarr.webui")

ART_CLIENT = http_client.PoliteClient(
    component="huntarr-art", timeout=10.0, min_interval=0.0
)


def library(cfg: HuntarrConfig) -> BeetsLibrary | None:
    return library_mod.get_cached_library(cfg)


def already_have(
    cfg: HuntarrConfig,
    artist: str,
    album: str,
    *,
    rgid: str | None = None,
    total: int | None = None,
):
    lib = library(cfg)
    if lib is None:
        return None                        # fail OPEN
    return lib.already_have(
        artist,
        album,
        rgid=rgid,
        expected_tracks=total,
        min_coverage=cfg.owned_coverage,
    )


def owned_payload(res) -> dict[str, Any]:
    return {
        "owned": True,
        "have": res.item_count,
        "expected": res.expected,
        "album_id": res.album_id,
    }


def _extract_rgid(row: dict[str, Any]) -> str | None:
    rgid = row.get("rgid")
    if rgid:
        return str(rgid)
    key = str(row.get("key") or row.get("spotify_album_id") or "")
    return domain.extract_rgid_from_key(key)


def annotate_owned(
    cfg: HuntarrConfig,
    results: list[dict[str, Any]],
    count_key: str = "tracks",
) -> list[dict[str, Any]]:
    lib = library(cfg)
    if lib is None:
        return results
    memo: dict[tuple[str | None, str, str, int | None], Any] = {}
    for r in results:
        expected = r.get(count_key) or None
        rgid = _extract_rgid(r)
        artist = r.get("artist", "")
        album = r.get("album", "")
        mkey = (rgid, artist, album, expected)
        if mkey not in memo:
            memo[mkey] = lib.lookup_owned(
                artist,
                album,
                rgid=rgid,
                expected_tracks=expected,
                min_coverage=cfg.owned_coverage,
            )
        res = memo[mkey]
        r["owned"] = res.owned
        r["have"] = res.item_count
        r["expected"] = res.expected
        r["album_id"] = res.album_id
    return results


def annotate_sp_owned(
    cfg: HuntarrConfig,
    rows: list[dict[str, Any]],
    album_key: str = "album",
) -> list[dict[str, Any]]:
    """Ownership for Spotify-cache rows, memoized per ``(artist, album, expected)``."""
    lib = library(cfg)
    if lib is None:
        return rows
    cache: dict[tuple[str, str, int | None], Any] = {}
    for r in rows:
        expected = r.get("album_total") or r.get("total_tracks") or None
        key = (r.get("artist") or "", r.get(album_key) or "", expected)
        if key not in cache:
            cache[key] = lib.lookup_owned(
                key[0],
                key[1],
                expected_tracks=expected,
                min_coverage=cfg.owned_coverage,
            )
        res = cache[key]
        r["owned"] = res.owned
        r["have"] = res.item_count
        r["expected"] = res.expected
        r["beets_album_id"] = res.album_id
    return rows


@contextmanager
def state(cfg: HuntarrConfig):
    st = HuntarrState(cfg.state_db)
    try:
        yield st
    finally:
        st.close()


def jobs(cfg: HuntarrConfig) -> Jobs:
    """A read-and-launch view of the jobs table (never reconciles)."""
    return Jobs(cfg)


def request_pass(cfg: HuntarrConfig) -> bool:
    """Ask the scheduler for a pass: it starts one promptly, or right after
    the one in flight. Requests coalesce; False if it could not be recorded."""
    return pass_trigger.request(cfg.state_dir)
