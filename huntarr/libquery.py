"""Library reads data-layer facade — backend-agnostic catalog dispatch.

Layer 2 — routes all read-only library queries (browse, hygiene, stats,
operational reads) through the active ``LibraryBackend`` resolved via
``huntarr.library_backends.get_backend(cfg)``.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.libquery_albums import ALBUM_SORTS
from huntarr.libquery_common import connect, host_path, text
from huntarr.library_backends import available_backends, get_backend
from huntarr.ports import LibraryBackend, LibraryCapabilities


def backend(cfg: Any = None) -> LibraryBackend:
    """Return the active ``LibraryBackend`` for *cfg*."""
    return get_backend(cfg)


def capabilities(cfg: Any) -> LibraryCapabilities:
    """Return feature flags for the active ``LibraryBackend``."""
    return get_backend(cfg).capabilities(cfg)


def cache_key(cfg: Any) -> tuple[Any, ...]:
    """Return a backend-specific cache identity key for *cfg*."""
    return get_backend(cfg).cache_key(cfg)


def db_size_bytes(cfg: Any) -> int | None:
    """Return the underlying library database size in bytes, or None if N/A."""
    return get_backend(cfg).db_size_bytes(cfg)


# --- Browse & facets -------------------------------------------------------

def albums(
    cfg: HuntarrConfig,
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
    return get_backend(cfg).albums(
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


def album_ids(cfg: HuntarrConfig, cap: int = 5000, **kw: Any) -> dict[str, Any]:
    return get_backend(cfg).album_ids(cfg, cap=cap, **kw)


def album_groups(
    cfg: HuntarrConfig, by: str = "genre", limit: int = 400, **kw: Any
) -> dict[str, Any]:
    return get_backend(cfg).album_groups(cfg, by=by, limit=limit, **kw)


def album(cfg: HuntarrConfig, album_id: int) -> dict[str, Any] | None:
    return get_backend(cfg).album(cfg, album_id)


def album_art_path(cfg: HuntarrConfig, album_id: int) -> Path | None:
    return get_backend(cfg).album_art_path(cfg, album_id)


def artists(
    cfg: HuntarrConfig,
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
    return get_backend(cfg).artists(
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


def artist_names(cfg: HuntarrConfig, cap: int = 5000, **kw: Any) -> dict[str, Any]:
    return get_backend(cfg).artist_names(cfg, cap=cap, **kw)


def artist_groups(
    cfg: HuntarrConfig, by: str = "genre", limit: int = 400, **kw: Any
) -> dict[str, Any]:
    return get_backend(cfg).artist_groups(cfg, by=by, limit=limit, **kw)


def artist(cfg: HuntarrConfig, name: str) -> dict[str, Any] | None:
    return get_backend(cfg).artist(cfg, name)


def tracks(
    cfg: HuntarrConfig,
    *,
    q: str = "",
    fmt: str = "",
    sort: str = "added",
    offset: int = 0,
    limit: int = 100,
    genre: str = "",
    album_id: int | None = None,
    artist: str = "",
    year: int | None = None,
    decade: int | None = None,
    filt: str = "",
    added: str = "",
    min_kbps: int | None = None,
    max_kbps: int | None = None,
) -> dict[str, Any]:
    return get_backend(cfg).tracks(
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


def track_ids(cfg: HuntarrConfig, cap: int = 5000, **kw: Any) -> dict[str, Any]:
    return get_backend(cfg).track_ids(cfg, cap=cap, **kw)


def track_groups(
    cfg: HuntarrConfig, by: str = "genre", limit: int = 400, **kw: Any
) -> dict[str, Any]:
    return get_backend(cfg).track_groups(cfg, by=by, limit=limit, **kw)


def track(cfg: HuntarrConfig, item_id: int) -> dict[str, Any] | None:
    return get_backend(cfg).track(cfg, item_id)


def genres(cfg: HuntarrConfig, limit: int = 200) -> list[dict[str, Any]]:
    return get_backend(cfg).genres(cfg, limit=limit)


def albumtypes(cfg: HuntarrConfig) -> list[dict[str, Any]]:
    return get_backend(cfg).albumtypes(cfg)


# --- Hygiene ---------------------------------------------------------------

def duplicates(
    cfg: HuntarrConfig,
    *,
    q: str = "",
    scope: str = "all",
    offset: int = 0,
    limit: int = 60,
    sort: str = "waste",
) -> dict[str, Any]:
    return get_backend(cfg).duplicates(
        cfg,
        q=q,
        scope=scope,
        offset=offset,
        limit=limit,
        sort=sort,
    )


def junk(cfg: HuntarrConfig) -> dict[str, Any]:
    return get_backend(cfg).junk(cfg)


def studio_health(cfg: HuntarrConfig) -> dict[str, Any]:
    return get_backend(cfg).studio_health(cfg)


def duplicate_release_groups(
    cfg: HuntarrConfig,
    *,
    q: str = "",
    offset: int = 0,
    limit: int = 40,
) -> dict[str, Any]:
    return get_backend(cfg).duplicate_release_groups(cfg, q=q, offset=offset, limit=limit)


def artist_hygiene(
    cfg: HuntarrConfig,
    *,
    kind: str = "all",
    limit: int = 100,
) -> dict[str, Any]:
    return get_backend(cfg).artist_hygiene(cfg, kind=kind, limit=limit)


def genre_hygiene(
    cfg: HuntarrConfig,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    return get_backend(cfg).genre_hygiene(cfg, limit=limit)


# --- Stats & seeding -------------------------------------------------------

def overview(cfg: HuntarrConfig) -> dict[str, Any]:
    return get_backend(cfg).overview(cfg)


def pulse_counts(cfg: HuntarrConfig) -> dict[str, Any]:
    return get_backend(cfg).pulse_counts(cfg)


def gap_rows(
    cfg: HuntarrConfig,
    *,
    coverage: float | None = None,
    min_missing: int = 2,
    min_expected: int = 4,
    max_expected: int = 40,
) -> list[tuple[int, str, str, int, int, int]]:
    return get_backend(cfg).gap_rows(
        cfg,
        coverage=coverage,
        min_missing=min_missing,
        min_expected=min_expected,
        max_expected=max_expected,
    )


def lossy_rows(
    cfg: HuntarrConfig,
    *,
    min_tracks: int = 4,
) -> list[tuple[int, str, str, int, int]]:
    return get_backend(cfg).lossy_rows(cfg, min_tracks=min_tracks)


# --- Operational reads -----------------------------------------------------

def album_item_paths(cfg: HuntarrConfig, album_id: int) -> list[Any]:
    return get_backend(cfg).album_item_paths(cfg, album_id)


def removal_targets(
    cfg: HuntarrConfig,
    artists_list: list[str],
    album_ids_list: list[int],
    item_ids_list: list[int],
    *,
    item_columns: Sequence[str] = (),
    album_columns: Sequence[str] = (),
) -> Any:
    return get_backend(cfg).removal_targets(
        cfg,
        artists_list,
        album_ids_list,
        item_ids_list,
        item_columns=item_columns,
        album_columns=album_columns,
    )


def iter_recovery_items(
    cfg: HuntarrConfig,
    batch_size: int = 2000,
    *,
    connect_fn: Any = None,
) -> Iterator[list[Any]]:
    return get_backend(cfg).iter_recovery_items(
        cfg, batch_size=batch_size, connect_fn=connect_fn
    )


def recovery_items_by_ids(
    cfg: HuntarrConfig,
    item_ids: list[int],
    *,
    connect_fn: Any = None,
) -> tuple[list[Any], dict[int, int]]:
    return get_backend(cfg).recovery_items_by_ids(
        cfg, item_ids, connect_fn=connect_fn
    )


def download_selection_rows(
    cfg: HuntarrConfig,
    *,
    item_ids: Sequence[int] = (),
    album_ids: Sequence[int] = (),
    artists_list: Sequence[str] = (),
    max_files: int = 20_000,
) -> list[dict[str, Any]]:
    return get_backend(cfg).download_selection_rows(
        cfg,
        item_ids=item_ids,
        album_ids=album_ids,
        artists_list=artists_list,
        max_files=max_files,
    )


def track_file_row(cfg: HuntarrConfig, item_id: int) -> dict[str, Any] | None:
    return get_backend(cfg).track_file_row(cfg, item_id)


__all__ = [
    "ALBUM_SORTS",
    "album",
    "album_art_path",
    "album_groups",
    "album_ids",
    "album_item_paths",
    "albums",
    "albumtypes",
    "artist",
    "artist_groups",
    "artist_names",
    "artists",
    "available_backends",
    "backend",
    "cache_key",
    "capabilities",
    "connect",
    "db_size_bytes",
    "download_selection_rows",
    "duplicates",
    "gap_rows",
    "genres",
    "host_path",
    "iter_recovery_items",
    "junk",
    "lossy_rows",
    "overview",
    "pulse_counts",
    "recovery_items_by_ids",
    "removal_targets",
    "text",
    "track",
    "track_file_row",
    "track_groups",
    "track_ids",
    "tracks",
]
