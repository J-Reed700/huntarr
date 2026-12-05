"""Background MusicBrainz track-count backfill for wants.

Layer 4. A want saved without a track count gets one from MusicBrainz after
the request that saved it has been answered. One on-demand worker drains a
bounded, deduplicated queue, so a burst of requests never becomes a burst of
threads or of duplicate lookups.
"""
from __future__ import annotations

import logging
import sqlite3
import threading

import requests

from huntarr import mb
from huntarr.config import HuntarrConfig
from huntarr.state import HuntarrState

log = logging.getLogger("huntarr.count_backfill")


class CountBackfill:
    """One on-demand worker draining a bounded, deduplicated queue of
    ``(want key, release-group id)`` MusicBrainz track-count lookups.

    The queue keeps a pair until its lookup finishes, so a pair asked for
    again while queued or in flight is not fetched twice. Past
    ``max_pending`` new pairs are dropped: the next request for that want
    asks again. A lookup that fails unexpectedly is logged and skipped. The
    worker exits when the queue is empty."""

    def __init__(self, max_pending: int) -> None:
        self._max_pending = max_pending
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], HuntarrConfig] = {}
        self._worker: threading.Thread | None = None

    def submit(self, cfg: HuntarrConfig, pairs: list[tuple[str, str]]) -> None:
        with self._lock:
            for pair in pairs:
                if pair not in self._pending and len(self._pending) >= self._max_pending:
                    log.debug("count backfill queue full; dropped %s", pair[1])
                    continue
                self._pending.setdefault(pair, cfg)
            if self._pending and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(
                    target=self._drain, daemon=True, name="count-backfill"
                )
                self._worker.start()

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._worker = None
                    return
                pair, cfg = next(iter(self._pending.items()))
            try:
                self._fetch(cfg, *pair)
            except Exception:                    # noqa: BLE001 - keep draining the queue
                log.exception("count backfill failed for %s", pair[1])
            finally:
                with self._lock:
                    del self._pending[pair]

    @staticmethod
    def _fetch(cfg: HuntarrConfig, key: str, rgid: str) -> None:
        try:
            tracks = mb.rg_track_count(rgid)
        except (mb.MBUnavailable, requests.RequestException, ValueError) as exc:
            log.debug("count backfill skipped for %s: %s", rgid, exc)
            return
        if tracks:
            try:
                with HuntarrState(cfg.state_db) as st:
                    st.update_track_count(key, tracks)
            except (sqlite3.Error, OSError) as exc:
                log.debug("count backfill save failed for %s: %s", key, exc)


# The process's single backfill worker. One queue is what makes the
# deduplication and the bound hold across every request thread.
_BACKFILL = CountBackfill(max_pending=256)


def submit(cfg: HuntarrConfig, pairs: list[tuple[str, str]]) -> None:
    """Look up MusicBrainz track counts for ``(want key, rgid)`` pairs in the
    background, after the calling request has answered."""
    _BACKFILL.submit(cfg, pairs)


__all__ = ["CountBackfill", "submit"]
