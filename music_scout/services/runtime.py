"""Explicit background worker lifecycle runtime for Music Scout (Layer 4).

Composes ``DownloadBundleWorker``, ``TrackCountBackfillWorker``, and ``Jobs``
under one ``start()`` / ``stop()`` lifecycle rather than relying solely on
implicit module-level worker globals.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from music_scout.core.config import MusicScoutConfig
from music_scout.services import count_backfill, downloads
from music_scout.services.jobs import finalizers as job_finalizers
from music_scout.services.jobs import manager as jobs_mod

log = logging.getLogger("music_scout.runtime")


class AppRuntime:
    """Lifecycle owner for background download, backfill, and job workers."""

    def __init__(
        self,
        cfg_or_loader: MusicScoutConfig | Callable[[], MusicScoutConfig],
        *,
        download_worker: downloads.DownloadBundleWorker | None = None,
        count_backfill_worker: count_backfill.TrackCountBackfillWorker | None = None,
        finalizers: Mapping[str, Any] | None = None,
    ) -> None:
        self._cfg_or_loader = cfg_or_loader
        self.download_worker = (
            download_worker
            if download_worker is not None
            else downloads._DEFAULT_WORKER
        )
        self.count_backfill_worker = (
            count_backfill_worker
            if count_backfill_worker is not None
            else count_backfill._BACKFILL
        )
        self._finalizers = (
            dict(finalizers) if finalizers is not None else job_finalizers.REGISTRY
        )
        self.started = False

    @property
    def cfg(self) -> MusicScoutConfig:
        if callable(self._cfg_or_loader):
            return self._cfg_or_loader()
        return self._cfg_or_loader

    def jobs(self, *, with_finalizers: bool = False) -> jobs_mod.Jobs:
        return jobs_mod.Jobs(
            self.cfg,
            finalizers=self._finalizers if with_finalizers else None,
        )

    def start(self) -> dict[str, Any]:
        """Recover persisted background work and enable runtime workers."""
        self.count_backfill_worker.start()
        if self.download_worker is downloads._DEFAULT_WORKER:
            recovery = downloads.recover_on_startup(self.cfg)
        else:
            recovery = downloads.recover_on_startup(
                self.cfg, worker=self.download_worker
            )
        self.started = True
        return recovery

    def housekeep(self) -> None:
        """Reconcile finished jobs, drain finalizers, and expire old bundles."""
        cur_cfg = self.cfg
        try:
            jobs_mod.Jobs(cur_cfg, finalizers=self._finalizers).refresh()
        except Exception as exc:  # noqa: BLE001
            log.warning("job refresh failed: %s", exc)
        try:
            downloads.sweep(cur_cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("download sweep failed: %s", exc)

    def stop(self, timeout: float = 2.0) -> None:
        """Gracefully stop managed background worker threads."""
        self.started = False
        self.download_worker.stop(timeout=timeout)
        self.count_backfill_worker.stop(timeout=timeout)


__all__ = ["AppRuntime"]
