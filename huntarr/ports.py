"""Core structural Protocol ports for orchestration dependencies.

Layer 0 — imports stdlib typing only so every layer can type-annotate against
these contracts without introducing concrete client or DB coupling.
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class TransferClient(Protocol):
    """Peer-to-peer transfer client contract (e.g. ``SlskdClient``)."""

    def search(self, text: str, timeout: int) -> list[dict[str, Any]]: ...
    def enqueue(self, username: str, files: list[dict[str, Any]]) -> None: ...
    def cancel_dir(self, username: str, dir_: str) -> int: ...
    def download_states(self) -> dict[tuple[str, str], dict[str, Any]]: ...
    def downloads(self) -> list[dict[str, Any]]: ...
    def close(self) -> None: ...


@runtime_checkable
class IndexerClient(Protocol):
    """Usenet/torrent indexer client contract (e.g. ``ProwlarrClient``)."""

    def search(self, query: str, timeout: int) -> list[Any]: ...
    def grab(self, release: Any) -> None: ...
    def close(self) -> None: ...


@runtime_checkable
class LibraryOracle(Protocol):
    """Read-only owned-library oracle contract (e.g. ``BeetsLibrary``)."""

    def rg_owned(
        self,
        rgid: str,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> Any: ...

    def owned(
        self,
        artist: str,
        album: str,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> Any: ...

    def lookup_owned(
        self,
        artist: str,
        album: str,
        *,
        rgid: str | None = None,
        expected_tracks: int | None = None,
        min_coverage: float = 0.8,
    ) -> Any: ...

    def already_have(
        self,
        artist: str,
        album: str,
        *,
        rgid: str | None = None,
        expected_tracks: int | None = None,
        min_coverage: float = 0.8,
    ) -> Any: ...

    def has_album_key(self, artist: str, album: str) -> bool: ...
    def artist_album_counts(self) -> dict[str, int]: ...

    def album_coverage(
        self,
        album_id: int,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> Any: ...

    def lossless_count(self, album_id: int) -> int: ...
    def close(self) -> None: ...


__all__ = ["IndexerClient", "LibraryOracle", "TransferClient"]
