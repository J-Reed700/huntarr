"""Shared helpers for route modules: the owned-oracle cache, state/DB
context managers, zombie-free pass spawning, and async MB track-count backfill.
"""
from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
import threading
from contextlib import contextmanager
from typing import Any

import requests

from huntarr import domain, http_client, libops, library as library_mod, mb, proc_registry
from huntarr.config import HuntarrConfig
from huntarr.jobs import Jobs
from huntarr.ports import LibraryOracle
from huntarr.state import HuntarrState

log = logging.getLogger("huntarr.webui")

ART_CLIENT = http_client.PoliteClient(
    component="huntarr-art", timeout=10.0, min_interval=0.0
)

_JOB_FINALIZERS = {"library": libops.on_library_job, "beet": libops.on_beet_job}


class _ChildrenSetView:
    """Backwards-compatible set view over ``proc_registry``."""

    def add(self, proc: Any) -> None:
        proc_registry._procs.setdefault(proc, None)

    def discard(self, proc: Any) -> None:
        proc_registry._procs.pop(proc, None)

    def __iter__(self):
        return iter(proc_registry._procs)

    def __len__(self) -> int:
        return len(proc_registry._procs)

    def __contains__(self, proc: Any) -> bool:
        return proc in proc_registry._procs


_children_lock = proc_registry._lock
_children = _ChildrenSetView()


def library(cfg: HuntarrConfig) -> LibraryOracle | None:
    return library_mod.get_cached_library(cfg)


def invalidate_library() -> None:
    library_mod.invalidate_library_cache()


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
    return Jobs(cfg, finalizers=_JOB_FINALIZERS)


def _reap_proc(proc: subprocess.Popen) -> None:
    try:
        proc.wait()
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("pass child wait failed: %s", exc)
    finally:
        proc_registry.unregister(proc)


def tracked_child_pids() -> set[int]:
    """PIDs of live tracked child subprocesses."""
    return proc_registry.tracked_pids()


def reap_children() -> int:
    """Poll tracked spawned child processes and discard exited ones."""
    return proc_registry.reap_exited()


def spawn_pass(*extra: str) -> subprocess.Popen | None:
    key = ("web_pass", tuple(extra))
    existing = proc_registry.find_active_by_tag(key)
    if existing is not None:
        return existing
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "huntarr.cli", "pass", *extra]
        )
    except OSError as exc:
        log.warning("failed to spawn pass: %s", exc)
        return None
    proc_registry.register(proc, tag=key)
    threading.Thread(
        target=_reap_proc, args=(proc,), daemon=True, name="pass-reaper"
    ).start()
    return proc


def fetch_counts_async(
    cfg: HuntarrConfig, pairs: list[tuple[str, str]]
) -> None:
    """Backfill MB track counts after responding without blocking the request."""
    mb_exc = getattr(mb, "MBUnavailable", RuntimeError)

    def work() -> None:
        for key, rgid in pairs:
            try:
                tracks = mb.rg_track_count(rgid)
            except (mb_exc, requests.RequestException, ValueError) as exc:
                log.debug("count backfill skipped for %s: %s", rgid, exc)
                continue
            if tracks:
                try:
                    with state(cfg) as st:
                        st.update_track_count(key, tracks)
                except (sqlite3.Error, OSError) as exc:
                    log.debug("count backfill save failed for %s: %s", key, exc)

    threading.Thread(
        target=work, daemon=True, name="count-backfill"
    ).start()
