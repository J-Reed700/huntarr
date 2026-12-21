"""Pluggable library backend registry and resolver.

Layer 2 — maps configured backend names (e.g. ``"beets"``, or custom/future
backends such as ``"songkong"``, ``"navidrome"``, ``"subsonic"``, etc.) to
``LibraryBackend`` implementations.

Music Scout's data layer facades (``music_scout.library`` and ``music_scout.libquery``)
resolve the active backend through ``get_backend(cfg)`` and interact strictly
through the ``LibraryBackend`` / ``LibraryOracle`` protocols.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from music_scout.core.ports import LibraryBackend, UnknownLibraryBackendError
from music_scout.data.library.backends.beets import BeetsLibraryBackend
from music_scout.data.library.backends.navidrome import NavidromeLibraryBackend

BackendFactory = Callable[[], LibraryBackend]

_LOCK = threading.RLock()
_DEFAULT_BACKEND = "beets"
_BACKENDS: dict[str, LibraryBackend | BackendFactory] = {
    "beets": BeetsLibraryBackend(),
    "navidrome": NavidromeLibraryBackend(),
}
_OVERRIDE: LibraryBackend | None = None


def _normalize_name(name: str) -> str:
    cleaned = (name or "").strip().lower()
    if not cleaned:
        raise ValueError("library backend name cannot be empty")
    return cleaned


def _materialize(entry: LibraryBackend | BackendFactory) -> LibraryBackend:
    backend = entry() if callable(entry) else entry
    if not isinstance(backend, LibraryBackend):
        raise TypeError(
            f"library backend {backend!r} does not satisfy the LibraryBackend protocol"
        )
    return backend


def register_backend(
    name: str,
    backend: LibraryBackend | BackendFactory,
    *,
    overwrite: bool = False,
) -> None:
    """Register a ``LibraryBackend`` instance or zero-arg factory under *name*."""
    key = _normalize_name(name)
    if not callable(backend) and not isinstance(backend, LibraryBackend):
        raise TypeError(
            f"library backend {backend!r} does not satisfy the LibraryBackend protocol"
        )
    with _LOCK:
        if key in _BACKENDS and not overwrite:
            raise ValueError(f"library backend {key!r} is already registered")
        _BACKENDS[key] = backend


def unregister_backend(name: str) -> bool:
    """Remove a registered backend by *name*. Returns True if removed."""
    key = _normalize_name(name)
    with _LOCK:
        return _BACKENDS.pop(key, None) is not None


def available_backends() -> tuple[str, ...]:
    """Sorted names of all currently registered library backends."""
    with _LOCK:
        return tuple(sorted(_BACKENDS))


def resolve_backend_name(cfg_or_name: Any = None) -> str:
    """Extract the normalized library backend name from a config, string, or default."""
    if isinstance(cfg_or_name, str):
        cleaned = cfg_or_name.strip().lower()
        return cleaned or _DEFAULT_BACKEND
    if cfg_or_name is not None:
        raw = getattr(cfg_or_name, "library_backend", None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    return _DEFAULT_BACKEND


def get_backend(cfg_or_name: Any = None) -> LibraryBackend:
    """Resolve the active ``LibraryBackend`` for *cfg_or_name*."""
    with _LOCK:
        if _OVERRIDE is not None:
            return _OVERRIDE
        name = resolve_backend_name(cfg_or_name)
        entry = _BACKENDS.get(name)
        if entry is None:
            known = ", ".join(sorted(_BACKENDS)) or "(none)"
            raise UnknownLibraryBackendError(
                f"unknown library backend {name!r} (registered: {known})"
            )
        backend = _materialize(entry)
        if callable(entry):
            _BACKENDS[name] = backend
        return backend


@contextmanager
def override_backend(backend_or_name: LibraryBackend | str) -> Iterator[LibraryBackend]:
    """Temporarily route all data-layer calls to *backend_or_name* (useful in tests)."""
    global _OVERRIDE
    if isinstance(backend_or_name, str):
        resolved = get_backend(backend_or_name)
    else:
        resolved = _materialize(backend_or_name)
    with _LOCK:
        prev = _OVERRIDE
        _OVERRIDE = resolved
    try:
        yield resolved
    finally:
        with _LOCK:
            _OVERRIDE = prev


__all__ = [
    "BackendFactory",
    "BeetsLibraryBackend",
    "NavidromeLibraryBackend",
    "available_backends",
    "get_backend",
    "override_backend",
    "register_backend",
    "resolve_backend_name",
    "unregister_backend",
]
