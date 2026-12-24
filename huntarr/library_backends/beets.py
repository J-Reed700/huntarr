"""Concrete beets implementation of Huntarr's ``LibraryBackend`` interface.

Layer 2 — implements ``huntarr.ports.LibraryBackend`` (both ``LibraryOracle``
creation and all ``LibraryCatalog`` read/query operations) against a read-only
beets SQLite ``musiclibrary.db``.
"""
from __future__ import annotations

import importlib
from collections.abc import Iterator, Sequence
from functools import cache
from pathlib import Path
from typing import Any

from huntarr.ports import LibraryCapabilities, LibraryOracle


@cache
def _lq(name: str) -> Any:
    return importlib.import_module(f"huntarr.{name}")


class BeetsLibraryBackend:
    """``LibraryBackend`` implementation backed by beets ``musiclibrary.db``."""

    name: str = "beets"

    def capabilities(self, cfg: Any) -> LibraryCapabilities:
        return LibraryCapabilities(
            name=self.name,
            label="beets",
            supports_browse=True,
            supports_hygiene=True,
            supports_stats=True,
            supports_recovery=True,
            supports_downloads=True,
            supports_mutations=True,
            supports_rematch=bool(cfg.beets_console_available),
            supports_console=bool(cfg.beets_console_available),
            supports_quarantine=bool(cfg.quarantine_enabled),
        )

    def cache_key(self, cfg: Any) -> tuple[Any, ...]:
        return (self.name, str(Path(cfg.beets_db)))

    def open_oracle(self, cfg: Any) -> LibraryOracle:
        from huntarr.library_backends.beets_oracle import BeetsLibrary

        return BeetsLibrary(Path(cfg.beets_db))

    def db_size_bytes(self, cfg: Any) -> int | None:
        try:
            return Path(cfg.beets_db).stat().st_size
        except (OSError, AttributeError, TypeError):
            return None

    def can_mutate(self, cfg: Any) -> bool:
        return bool(cfg.beets_console_available)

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
    ) -> dict[str, Any]:
        return _lq("libquery_albums").albums(
            cfg,
            q=q,
            sort=sort,
            offset=offset,
            limit=limit,
            artist=artist,
            genre=genre,
            label=label,
            year=year,
            decade=decade,
            filt=filt,
            fmt=fmt,
            albumtype=albumtype,
            added=added,
            letter=letter,
            year_from=year_from,
            year_to=year_to,
            min_tracks=min_tracks,
            max_tracks=max_tracks,
        )

    def album_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        return _lq("libquery_albums").album_ids(cfg, cap=cap, **kw)

    def album_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        return _lq("libquery_albums").album_groups(cfg, by=by, limit=limit, **kw)

    def album(self, cfg: Any, album_id: int) -> dict[str, Any] | None:
        return _lq("libquery_albums").album(cfg, album_id)

    def album_art_path(self, cfg: Any, album_id: int) -> Path | None:
        return _lq("libquery_albums").album_art_path(cfg, album_id)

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
    ) -> dict[str, Any]:
        return _lq("libquery_artists").artists(
            cfg,
            q=q,
            offset=offset,
            limit=limit,
            sort=sort,
            letter=letter,
            genre=genre,
            decade=decade,
            filt=filt,
            added=added,
            min_albums=min_albums,
            max_albums=max_albums,
            names_in=names_in,
            names_not_in=names_not_in,
        )

    def artist_names(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        return _lq("libquery_artists").artist_names(cfg, cap=cap, **kw)

    def artist_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        return _lq("libquery_artists").artist_groups(cfg, by=by, limit=limit, **kw)

    def artist(self, cfg: Any, name: str) -> dict[str, Any] | None:
        return _lq("libquery_artists").artist(cfg, name)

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
    ) -> dict[str, Any]:
        return _lq("libquery_tracks").tracks(
            cfg,
            q=q,
            fmt=fmt,
            sort=sort,
            offset=offset,
            limit=limit,
            genre=genre,
            album_id=album_id,
            artist=artist,
            year=year,
            decade=decade,
            filt=filt,
            added=added,
            min_kbps=min_kbps,
            max_kbps=max_kbps,
        )

    def track_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        return _lq("libquery_tracks").track_ids(cfg, cap=cap, **kw)

    def track_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        return _lq("libquery_tracks").track_groups(cfg, by=by, limit=limit, **kw)

    def track(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        return _lq("libquery_tracks").track(cfg, item_id)

    def genres(self, cfg: Any, limit: int = 200) -> list[dict[str, Any]]:
        return _lq("libquery_facets").genres(cfg, limit=limit)

    def albumtypes(self, cfg: Any) -> list[dict[str, Any]]:
        return _lq("libquery_facets").albumtypes(cfg)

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
    ) -> dict[str, Any]:
        return _lq("libquery_hygiene").duplicates(
            cfg,
            q=q,
            scope=scope,
            offset=offset,
            limit=limit,
            sort=sort,
        )

    def junk(self, cfg: Any) -> dict[str, Any]:
        return _lq("libquery_hygiene").junk(cfg)

    def studio_health(self, cfg: Any) -> dict[str, Any]:
        res = _lq("libquery_studio").health_summary(cfg)
        res["supported"] = True
        return res

    def duplicate_release_groups(
        self,
        cfg: Any,
        *,
        q: str = "",
        offset: int = 0,
        limit: int = 40,
    ) -> dict[str, Any]:
        return _lq("libquery_studio").duplicate_release_groups(
            cfg, q=q, offset=offset, limit=limit
        )

    def artist_hygiene(
        self,
        cfg: Any,
        *,
        kind: str = "all",
        limit: int = 100,
    ) -> dict[str, Any]:
        return _lq("libquery_studio").artist_hygiene(cfg, kind=kind, limit=limit)

    def genre_hygiene(
        self,
        cfg: Any,
        *,
        limit: int = 100,
    ) -> dict[str, Any]:
        return _lq("libquery_studio").genre_hygiene(cfg, limit=limit)

    # --- Stats & seeding ---------------------------------------------------
    def overview(self, cfg: Any) -> dict[str, Any]:
        return _lq("libquery_stats").overview(cfg)

    def pulse_counts(self, cfg: Any) -> dict[str, Any]:
        return _lq("libquery_stats").pulse_counts(cfg)

    def gap_rows(
        self,
        cfg: Any,
        *,
        coverage: float | None = None,
        min_missing: int = 2,
        min_expected: int = 4,
        max_expected: int = 40,
    ) -> list[tuple[int, str, str, int, int, int]]:
        return _lq("libquery_stats").gap_rows(
            cfg,
            coverage=coverage,
            min_missing=min_missing,
            min_expected=min_expected,
            max_expected=max_expected,
        )

    def lossy_rows(
        self,
        cfg: Any,
        *,
        min_tracks: int = 4,
    ) -> list[tuple[int, str, str, int, int]]:
        return _lq("libquery_stats").lossy_rows(cfg, min_tracks=min_tracks)

    # --- Operational reads -------------------------------------------------
    def album_item_paths(self, cfg: Any, album_id: int) -> list[Any]:
        return _lq("libquery_ops").album_item_paths(cfg, album_id)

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
        return _lq("libquery_ops").removal_targets(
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
        return _lq("libquery_ops").iter_recovery_items(
            cfg, batch_size=batch_size, connect_fn=connect_fn
        )

    def recovery_items_by_ids(
        self,
        cfg: Any,
        item_ids: list[int],
        *,
        connect_fn: Any = None,
    ) -> tuple[list[Any], dict[int, int]]:
        return _lq("libquery_ops").recovery_items_by_ids(
            cfg, item_ids, connect_fn=connect_fn
        )

    def download_selection_rows(
        self,
        cfg: Any,
        *,
        item_ids: Sequence[int] = (),
        album_ids: Sequence[int] = (),
        artists_list: Sequence[str] = (),
        max_files: int = 20_000,
    ) -> list[dict[str, Any]]:
        return _lq("libquery_ops").download_selection_rows(
            cfg,
            item_ids=item_ids,
            album_ids=album_ids,
            artists_list=artists_list,
            max_files=max_files,
        )

    def track_file_row(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        return _lq("libquery_ops").track_file_row(cfg, item_id)


__all__ = ["BeetsLibraryBackend"]
