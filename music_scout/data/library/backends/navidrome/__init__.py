"""Concrete Navidrome SQLite implementation of Music Scout's ``LibraryBackend`` interface.

Layer 2 — thin facade delegating to ``music_scout.library_backends.navidrome.*``
submodules while preserving 100% compatibility with ``LibraryBackend`` and
``PlayCountReader``.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from music_scout.core.ports import LibraryCapabilities, LibraryOracle
from music_scout.data.library.backends.navidrome import (
    albums,
    artists,
    facets,
    hygiene,
    ops,
    play_counts,
    stats,
    tracks,
)
from music_scout.data.library.backends.navidrome.play_counts import (
    NavidromePlayCountReader,
    album_play_counts,
)
from music_scout.data.library.backends.navidrome_common import NavidromeLibrary


class NavidromeLibraryBackend:
    """``LibraryBackend`` implementation backed by read-only ``navidrome.db``."""

    name: str = "navidrome"

    def capabilities(self, cfg: Any) -> LibraryCapabilities:
        del cfg
        return LibraryCapabilities(
            name=self.name,
            label="Navidrome",
            supports_browse=True,
            supports_hygiene=True,
            supports_stats=True,
            supports_recovery=True,
            supports_downloads=True,
            supports_mutations=False,
            supports_rematch=False,
            supports_console=False,
            supports_quarantine=False,
        )

    def cache_key(self, cfg: Any) -> tuple[Any, ...]:
        return (self.name, str(Path(cfg.navidrome_db)))

    def open_oracle(self, cfg: Any) -> LibraryOracle:
        return NavidromeLibrary(Path(cfg.navidrome_db))

    def db_size_bytes(self, cfg: Any) -> int | None:
        try:
            return Path(cfg.navidrome_db).stat().st_size
        except (OSError, AttributeError, TypeError):
            return None

    # --- Browse & facets ---------------------------------------------------
    def albums(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        return albums.albums(cfg, **kw)

    def album_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        return albums.album_ids(cfg, cap=cap, **kw)

    def album_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        return albums.album_groups(cfg, by=by, limit=limit, **kw)

    def album(self, cfg: Any, album_id: int) -> dict[str, Any] | None:
        return albums.album(cfg, album_id)

    def album_art_path(self, cfg: Any, album_id: int) -> Path | None:
        return albums.album_art_path(cfg, album_id)

    def artists(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        return artists.artists(cfg, **kw)

    def artist_names(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        return artists.artist_names(cfg, cap=cap, **kw)

    def artist_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        return artists.artist_groups(cfg, by=by, limit=limit, **kw)

    def artist(self, cfg: Any, name: str) -> dict[str, Any] | None:
        return artists.artist(cfg, name)

    def tracks(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        return tracks.tracks(cfg, **kw)

    def track_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        return tracks.track_ids(cfg, cap=cap, **kw)

    def track_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        return tracks.track_groups(cfg, by=by, limit=limit, **kw)

    def track(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        return tracks.track(cfg, item_id)

    def genres(self, cfg: Any, limit: int = 200) -> list[dict[str, Any]]:
        return facets.genres(cfg, limit=limit)

    def albumtypes(self, cfg: Any) -> list[dict[str, Any]]:
        return facets.albumtypes(cfg)

    # --- Hygiene -----------------------------------------------------------
    def duplicates(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        return hygiene.duplicates(cfg, **kw)

    def junk(self, cfg: Any) -> dict[str, Any]:
        return hygiene.junk(cfg)

    # --- Stats & seeding ---------------------------------------------------
    def overview(self, cfg: Any) -> dict[str, Any]:
        return stats.overview(cfg)

    def pulse_counts(self, cfg: Any) -> dict[str, Any]:
        return stats.pulse_counts(cfg)

    def gap_rows(self, cfg: Any, **kw: Any) -> list[tuple[int, str, str, int, int, int]]:
        return stats.gap_rows(cfg, **kw)

    def lossy_rows(self, cfg: Any, **kw: Any) -> list[tuple[int, str, str, int, int]]:
        return stats.lossy_rows(cfg, **kw)

    def album_play_counts(self, cfg: Any) -> dict[tuple[str, str], int]:
        return play_counts.album_play_counts(cfg)

    # --- Operational reads -------------------------------------------------
    def album_item_paths(self, cfg: Any, album_id: int) -> list[Any]:
        return ops.album_item_paths(cfg, album_id)

    def removal_targets(
        self,
        cfg: Any,
        artists_list: list[str],
        album_ids_list: list[int],
        item_ids_list: list[int],
        *,
        item_columns: Sequence[str] = (),
        album_columns: Sequence[str] = (),
    ) -> Any:
        return ops.removal_targets(
            cfg,
            artists_list,
            album_ids_list,
            item_ids_list,
            item_columns=item_columns,
            album_columns=album_columns,
        )

    def iter_recovery_items(
        self,
        cfg: Any,
        batch_size: int = 2000,
        *,
        connect_fn: Any = None,
    ) -> Iterator[list[Any]]:
        return ops.iter_recovery_items(cfg, batch_size=batch_size, connect_fn=connect_fn)

    def recovery_items_by_ids(
        self,
        cfg: Any,
        item_ids: list[int],
        *,
        connect_fn: Any = None,
    ) -> tuple[list[Any], dict[int, int]]:
        return ops.recovery_items_by_ids(cfg, item_ids, connect_fn=connect_fn)

    def download_selection_rows(
        self,
        cfg: Any,
        *,
        item_ids: Sequence[int] = (),
        album_ids: Sequence[int] = (),
        artists_list: Sequence[str] = (),
        max_files: int = 20_000,
    ) -> list[dict[str, Any]]:
        return ops.download_selection_rows(
            cfg,
            item_ids=item_ids,
            album_ids=album_ids,
            artists_list=artists_list,
            max_files=max_files,
        )

    def track_file_row(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        return ops.track_file_row(cfg, item_id)

__all__ = ["NavidromeLibraryBackend", "NavidromePlayCountReader", "album_play_counts"]
