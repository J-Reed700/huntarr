"""Core structural Protocol ports and contracts for Huntarr dependencies.

Layer 0 — imports stdlib only so every layer can type-annotate and program
against these contracts without introducing concrete client or DB coupling.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


class LibraryBackendError(RuntimeError):
    """Base error raised when a library backend is unavailable or misconfigured."""


class UnknownLibraryBackendError(LibraryBackendError, ValueError):
    """Raised when ``HUNTARR_LIBRARY_BACKEND`` names an unregistered backend."""


@dataclass(frozen=True)
class OwnedResult:
    """Result of checking whether an album is already owned in the library."""

    owned: bool
    album_id: int | None
    item_count: int
    coverage: float
    expected: int          # best-known track total (caller's, else album's; 0 = unknown)


@dataclass(frozen=True)
class AlbumSnapshotRecord:
    """Backend-agnostic album summary row used to build an owned-library index.

    Any library backend (beets, SongKong/Navidrome, Subsonic, filesystem tag
    scanner, etc.) can yield ``AlbumSnapshotRecord`` rows into
    ``IndexedLibraryOracle`` to inherit Huntarr's full ownership matching logic.
    """

    album_id: int
    artist: str
    album: str
    rgid: str = ""
    item_count: int = 0
    tracktotal: int = 0
    lossless_count: int = 0


@dataclass(frozen=True)
class LibraryCapabilities:
    """Feature flags advertised by a ``LibraryBackend`` implementation."""

    name: str
    label: str
    supports_browse: bool = True
    supports_hygiene: bool = True
    supports_stats: bool = True
    supports_recovery: bool = True
    supports_downloads: bool = True
    supports_mutations: bool = False
    supports_rematch: bool = False
    supports_console: bool = False
    supports_quarantine: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    ) -> OwnedResult | None: ...

    def owned(
        self,
        artist: str,
        album: str,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> OwnedResult: ...

    def lookup_owned(
        self,
        artist: str,
        album: str,
        *,
        rgid: str | None = None,
        expected_tracks: int | None = None,
        min_coverage: float = 0.8,
    ) -> OwnedResult: ...

    def already_have(
        self,
        artist: str,
        album: str,
        *,
        rgid: str | None = None,
        expected_tracks: int | None = None,
        min_coverage: float = 0.8,
    ) -> OwnedResult | None: ...

    def has_album_key(self, artist: str, album: str) -> bool: ...
    def artist_album_counts(self) -> dict[str, int]: ...

    def album_coverage(
        self,
        album_id: int,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> OwnedResult | None: ...

    def lossless_count(self, album_id: int) -> int: ...
    def close(self) -> None: ...


@runtime_checkable
class LibraryCatalog(Protocol):
    """Read-only music library catalog query contract implemented by backends."""

    # --- Browse & facets ---------------------------------------------------
    def albums(
        self,
        cfg: Any,
        *,
        q: str = "",
        sort: str = "added",
        offset: int = 0,
        limit: int = 60,
        artist: str = "",
        genre: str = "",
        label: str = "",
        year: int | None = None,
        decade: int | None = None,
        filt: str = "",
        fmt: str = "",
        albumtype: str = "",
        added: str = "",
        letter: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        min_tracks: int | None = None,
        max_tracks: int | None = None,
    ) -> dict[str, Any]: ...

    def album_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]: ...

    def album_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]: ...

    def album(self, cfg: Any, album_id: int) -> dict[str, Any] | None: ...

    def album_art_path(self, cfg: Any, album_id: int) -> Path | None: ...

    def artists(
        self,
        cfg: Any,
        *,
        q: str = "",
        offset: int = 0,
        limit: int = 100,
        sort: str = "name",
        letter: str = "",
        genre: str = "",
        decade: int | None = None,
        filt: str = "",
        added: str = "",
        min_albums: int | None = None,
        max_albums: int | None = None,
        names_in: list[str] | None = None,
        names_not_in: list[str] | None = None,
    ) -> dict[str, Any]: ...

    def artist_names(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]: ...

    def artist_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]: ...

    def artist(self, cfg: Any, name: str) -> dict[str, Any] | None: ...

    def tracks(
        self,
        cfg: Any,
        *,
        q: str = "",
        fmt: str = "",
        genre: str = "",
        album_id: int | None = None,
        artist: str = "",
        year: int | None = None,
        decade: int | None = None,
        filt: str = "",
        added: str = "",
        min_kbps: int | None = None,
        max_kbps: int | None = None,
        sort: str = "added",
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]: ...

    def track_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]: ...

    def track_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]: ...

    def track(self, cfg: Any, item_id: int) -> dict[str, Any] | None: ...

    def genres(self, cfg: Any, limit: int = 200) -> list[dict[str, Any]]: ...

    def albumtypes(self, cfg: Any) -> list[dict[str, Any]]: ...

    # --- Hygiene -----------------------------------------------------------
    def duplicates(
        self,
        cfg: Any,
        *,
        q: str = "",
        scope: str = "all",
        offset: int = 0,
        limit: int = 60,
        sort: str = "waste",
    ) -> dict[str, Any]: ...

    def junk(self, cfg: Any) -> dict[str, Any]: ...

    # --- Stats & seeding ---------------------------------------------------
    def overview(self, cfg: Any) -> dict[str, Any]: ...

    def pulse_counts(self, cfg: Any) -> dict[str, Any]: ...

    def gap_rows(
        self,
        cfg: Any,
        *,
        coverage: float | None = None,
        min_missing: int = 2,
        min_expected: int = 4,
        max_expected: int = 40,
    ) -> list[tuple[int, str, str, int, int, int]]: ...

    def lossy_rows(
        self,
        cfg: Any,
        *,
        min_tracks: int = 4,
    ) -> list[tuple[int, str, str, int, int]]: ...

    # --- Operational reads (reconcile, removal planning, recovery, downloads)
    def album_item_paths(self, cfg: Any, album_id: int) -> list[Any]: ...

    def removal_targets(
        self,
        cfg: Any,
        artists_list: list[str],
        album_ids_list: list[int],
        item_ids_list: list[int],
    ) -> tuple[
        dict[int, dict[str, Any]],
        dict[int, dict[str, Any]],
        set[int],
        set[int],
        dict[int, int],
    ]: ...

    def iter_recovery_items(
        self,
        cfg: Any,
        batch_size: int = 2000,
        *,
        connect_fn: Any = None,
    ) -> Iterator[list[Any]]: ...

    def recovery_items_by_ids(
        self,
        cfg: Any,
        item_ids: list[int],
        *,
        connect_fn: Any = None,
    ) -> tuple[list[Any], dict[int, int]]: ...

    def download_selection_rows(
        self,
        cfg: Any,
        *,
        item_ids: list[int] = (),
        album_ids: list[int] = (),
        artists_list: list[str] = (),
        max_files: int = 20_000,
    ) -> list[dict[str, Any]]: ...

    def track_file_row(self, cfg: Any, item_id: int) -> dict[str, Any] | None: ...


@runtime_checkable
class LibraryBackend(LibraryCatalog, Protocol):
    """Pluggable music-library data backend contract.

    Concrete backends (e.g. ``BeetsLibraryBackend``, or future SongKong /
    Navidrome / Subsonic / filesystem backends) implement this interface.
    Huntarr's Layer 2 data facades (``huntarr.library`` and ``huntarr.libquery``)
    reference only this contract via ``huntarr.library_backends.get_backend``.
    """

    name: str

    def capabilities(self, cfg: Any) -> LibraryCapabilities: ...
    def cache_key(self, cfg: Any) -> tuple[Any, ...]: ...
    def open_oracle(self, cfg: Any) -> LibraryOracle: ...
    def db_size_bytes(self, cfg: Any) -> int | None: ...


__all__ = [
    "AlbumSnapshotRecord",
    "IndexerClient",
    "LibraryBackend",
    "LibraryBackendError",
    "LibraryCapabilities",
    "LibraryCatalog",
    "LibraryOracle",
    "OwnedResult",
    "TransferClient",
    "UnknownLibraryBackendError",
]
