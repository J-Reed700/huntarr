"""The one registry of job finalizers: job kind -> ``fn(jobs, job)``.

Layer 4. The scheduler — the only reconciler — hands ``REGISTRY`` to
``Jobs(cfg, finalizers=...)``; ``Jobs.refresh()`` runs a settled job's hook
from its durable outbox, retrying with backoff on failure. Delivery is
at-least-once: a hook writes its effects through ``Jobs.complete(job)``, which
commits them with the job's done mark, or is idempotent.
"""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from music_scout.data.library import library
from music_scout.services.beets import removal_saga
from music_scout.services.beets import watcher as beets_watcher
from music_scout.services.jobs.manager import Finalizer, Jobs


def _refresh_library_views(_jobs: Jobs, job: dict) -> None:
    """An apply-mode job may have changed the beets library: drop every
    in-process view of it now that it has finished (not when it started,
    which would just re-cache the old library for the whole run)."""
    if job.get("mode") == "apply":
        library.invalidate_library_cache()
        beets_watcher.cache.clear()


def _library_job(jobs: Jobs, job: dict) -> None:
    _refresh_library_views(jobs, job)
    removal_saga.on_library_job(jobs, job)


REGISTRY: Mapping[str, Finalizer] = MappingProxyType({
    "beet": _refresh_library_views,
    "script": _refresh_library_views,
    "library": _library_job,
})

__all__ = ["REGISTRY"]
