"""Background MusicBrainz track-count backfill for wants (Layer 4)."""
from __future__ import annotations

import logging
import sqlite3
import threading

import requests

from music_scout.clients import mb
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState

log = logging.getLogger("music_scout.count_backfill")


class CountBackfill:
    """One on-demand worker draining a bounded, deduplicated queue of
    ``(want key, release-group id)`` MusicBrainz track-count lookups."""

    def __init__(self, max_pending: int) -> None:
        self._max_pending = max_pending
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], MusicScoutConfig] = {}
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        """Allow background backfill workers to spawn."""
        self._stop.clear()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop draining new backfill items and join any active worker."""
        self._stop.set()
        with self._lock:
            t = self._worker
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self._stop.clear()

    def submit(self, cfg: MusicScoutConfig, pairs: list[tuple[str, str]]) -> None:
        if self._stop.is_set():
            return
        with self._lock:
            for pair in pairs:
                if pair not in self._pending and len(self._pending) >= self._max_pending:
                    log.debug("count backfill queue full; dropped %s", pair[1])
                    continue
                self._pending.setdefault(pair, cfg)
            if (
                not self._stop.is_set()
                and self._pending
                and (self._worker is None or not self._worker.is_alive())
            ):
                self._worker = threading.Thread(
                    target=self._drain, daemon=True, name="count-backfill"
                )
                self._worker.start()

    def _drain(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                if not self._pending or self._stop.is_set():
                    self._worker = None
                    return
                pair, cfg = next(iter(self._pending.items()))
            try:
                self._fetch(cfg, *pair)
            except Exception:
                log.exception("count backfill failed for %s", pair[1])
            finally:
                with self._lock:
                    self._pending.pop(pair, None)
        with self._lock:
            self._worker = None

    @staticmethod
    def _fetch(cfg: MusicScoutConfig, key: str, rgid: str) -> None:
        try:
            tracks = mb.rg_track_count(rgid, cfg=cfg)
        except (mb.MBUnavailable, requests.RequestException, ValueError) as exc:
            log.debug("count backfill skipped for %s: %s", rgid, exc)
            return
        if tracks:
            try:
                with MusicScoutState(cfg.state_db) as st:
                    st.wants.update_track_count(key, tracks)
            except (sqlite3.Error, OSError) as exc:
                log.debug("count backfill save failed for %s: %s", key, exc)


TrackCountBackfillWorker = CountBackfill

_BACKFILL = CountBackfill(max_pending=256)


def start() -> None:
    """Start / enable the process track-count backfill worker."""
    _BACKFILL.start()


def stop(timeout: float = 2.0) -> None:
    """Stop the process track-count backfill worker."""
    _BACKFILL.stop(timeout=timeout)


def submit(cfg: MusicScoutConfig, pairs: list[tuple[str, str]]) -> None:
    """Look up MusicBrainz track counts for ``(want key, rgid)`` pairs."""
    _BACKFILL.submit(cfg, pairs)


__all__ = ["CountBackfill", "TrackCountBackfillWorker", "start", "stop", "submit"]
