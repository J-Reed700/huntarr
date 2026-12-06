"""Library owned-oracle data-layer facade.

Layer 2 — resolves the active ``LibraryBackend`` via
``huntarr.library_backends.get_backend(cfg)`` and opens/caches backend-agnostic
``LibraryOracle`` snapshots. Concrete beets classes and helpers remain
re-exported here for backwards compatibility.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from typing import Any

from huntarr.library_backends import get_backend
from huntarr.library_backends.base import (
    IndexedLibraryOracle,
    _album_keys,
    _artist_keys,
    _evaluate_matches,
    effective_track_total,
)
from huntarr.library_backends.beets_oracle import (
    BeetsLibrary,
    album_total_subquery,
    album_totals_cte,
    has_items_column,
)
from huntarr.ports import (
    AlbumSnapshotRecord,
    LibraryBackendError,
    LibraryOracle,
    OwnedResult,
)

log = logging.getLogger("huntarr.library")


def open_library(cfg: Any) -> LibraryOracle:
    """Open a fresh owned-library oracle from the configured ``LibraryBackend``."""
    return get_backend(cfg).open_oracle(cfg)


class LibraryCache:
    """Thread-safe TTL cache for ``LibraryOracle`` snapshots across any backend."""

    def __init__(self, default_ttl_s: float = 120.0):
        self._lock = threading.Lock()
        self._default_ttl_s = default_ttl_s
        self._entry: tuple[tuple[Any, ...], float, LibraryOracle] | None = None

    def get(self, cfg: Any, ttl_s: float | None = None) -> LibraryOracle | None:
        ttl = self._default_ttl_s if ttl_s is None else float(ttl_s)
        now = time.monotonic()
        with self._lock:
            try:
                backend = get_backend(cfg)
                key = (id(backend), backend.cache_key(cfg))
            except (LibraryBackendError, OSError, AttributeError, TypeError) as exc:
                log.warning("failed to resolve library backend: %s", exc)
                return None

            if self._entry is not None:
                cached_key, cached_ts, lib = self._entry
                if cached_key == key and (now - cached_ts) < ttl:
                    return lib
            try:
                lib = backend.open_oracle(cfg)
            except (LibraryBackendError, sqlite3.Error, OSError) as exc:
                log.warning("failed to load %s library: %s", backend.name, exc)
                return None
            self._entry = (key, time.monotonic(), lib)
            return lib

    def invalidate(self) -> None:
        with self._lock:
            self._entry = None


library_cache = LibraryCache()


def get_cached_library(cfg: Any, ttl_s: float = 120.0) -> LibraryOracle | None:
    return library_cache.get(cfg, ttl_s=ttl_s)


def invalidate_library_cache() -> None:
    library_cache.invalidate()


__all__ = [
    "AlbumSnapshotRecord",
    "BeetsLibrary",
    "IndexedLibraryOracle",
    "LibraryCache",
    "OwnedResult",
    "_album_keys",
    "_artist_keys",
    "_evaluate_matches",
    "album_total_subquery",
    "album_totals_cte",
    "effective_track_total",
    "get_cached_library",
    "has_items_column",
    "invalidate_library_cache",
    "library_cache",
    "open_library",
]
