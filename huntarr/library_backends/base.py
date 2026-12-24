"""Reusable base primitives for Huntarr library data backends.

Layer 2 — contains zero beets-specific SQL or storage assumptions. Any library
backend (beets, SongKong/Navidrome, OpenSubsonic, Lidarr, filesystem scanner)
can subclass ``IndexedLibraryOracle`` or ``BaseLibraryBackend`` to reuse
Huntarr's canonical ownership-matching rules and safe default stubs.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from huntarr.domain import norm_album, norm_artist
from huntarr.ports import (
    AlbumSnapshotRecord,
    LibraryCapabilities,
    LibraryOracle,
    OwnedResult,
)


def effective_track_total(
    known_total: int,
    item_count: int,
    present_discs: int,
    disctotal: int,
) -> int:
    """Disc-aware expected track total accounting for missing whole discs."""
    if disctotal > 1 and 0 < present_discs < disctotal:
        missing_discs = disctotal - present_discs
        base = known_total if known_total > 0 else item_count
        per_disc = max(1, round(base / present_discs))
        return max(known_total, base + missing_discs * per_disc)
    return known_total


def evaluate_matches(
    matches: list[tuple[int, int, int]],
    expected_tracks: int | None,
    min_coverage: float,
) -> OwnedResult:
    """Evaluate split-album snapshot matches against *expected_tracks* and *min_coverage*."""
    if not matches:
        return OwnedResult(False, None, 0, 0.0, expected_tracks or 0)
    total_items = sum(m[1] for m in matches)
    primary_id = max(matches, key=lambda m: (m[1], m[0]))[0]
    inferred_total = max((m[2] for m in matches), default=0)
    expected = expected_tracks or inferred_total
    if not expected:
        return OwnedResult(
            total_items > 0,
            primary_id,
            total_items,
            1.0 if total_items else 0.0,
            0,
        )
    coverage = total_items / expected
    return OwnedResult(
        coverage >= min_coverage,
        primary_id,
        total_items,
        coverage,
        expected,
    )


class IndexedLibraryOracle:
    """In-memory ``LibraryOracle`` built from backend-agnostic ``AlbumSnapshotRecord`` rows.

    Provides exact normalized ``(artist, album)`` matching, split-album
    aggregation, MusicBrainz release-group matching, and lossless counts
    without holding any open DB/HTTP handle after construction.
    """

    def __init__(self, records: Iterable[AlbumSnapshotRecord] = ()) -> None:
        self._albums_by_id: dict[int, tuple[int, int]] = {}
        self._lossless_by_album_id: dict[int, int] = {}
        self._by_key: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
        self._by_rgid: dict[str, list[tuple[int, int, int]]] = {}
        self._index_records(records)

    def _index_records(self, records: Iterable[AlbumSnapshotRecord]) -> None:
        for rec in records:
            ic = int(rec.item_count or 0)
            tt = int(rec.tracktotal or 0)
            self._albums_by_id[rec.album_id] = (ic, tt)
            self._lossless_by_album_id[rec.album_id] = int(rec.lossless_count or 0)

            na = norm_artist(rec.artist or "")
            nb = norm_album(rec.album or "")
            entry = (rec.album_id, ic, tt)
            if na and nb:
                self._by_key.setdefault((na, nb), []).append(entry)
            if rec.rgid:
                self._by_rgid.setdefault(rec.rgid, []).append(entry)

    def __enter__(self) -> IndexedLibraryOracle:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def rg_owned(
        self,
        rgid: str,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> OwnedResult | None:
        """Ownership by MusicBrainz release-group id; None when absent."""
        if not rgid:
            return None
        matches = self._by_rgid.get(rgid)
        if not matches:
            return None
        return evaluate_matches(matches, expected_tracks, min_coverage)

    def owned(
        self,
        artist: str,
        album: str,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> OwnedResult:
        """Partial-aware ownership across all matching split album rows."""
        key = (norm_artist(artist), norm_album(album))
        if not key[0] or not key[1]:
            return OwnedResult(False, None, 0, 0.0, expected_tracks or 0)
        matches = self._by_key.get(key, [])
        return evaluate_matches(matches, expected_tracks, min_coverage)

    def lookup_owned(
        self,
        artist: str,
        album: str,
        *,
        rgid: str | None = None,
        expected_tracks: int | None = None,
        min_coverage: float = 0.8,
    ) -> OwnedResult:
        """Canonical ownership lookup: rgid first, falling back to normalized
        (artist, album) whenever rgid is absent OR only a partial match."""
        rg_hit = (
            self.rg_owned(rgid, expected_tracks, min_coverage)
            if rgid
            else None
        )
        if rg_hit and rg_hit.owned:
            return rg_hit
        name_hit = self.owned(artist, album, expected_tracks, min_coverage)
        if name_hit.owned:
            return name_hit
        if rg_hit is not None and (
            rg_hit.item_count > name_hit.item_count
            or (rg_hit.item_count == name_hit.item_count and rg_hit.album_id is not None)
        ):
            return rg_hit
        return name_hit

    def already_have(
        self,
        artist: str,
        album: str,
        *,
        rgid: str | None = None,
        expected_tracks: int | None = None,
        min_coverage: float = 0.8,
    ) -> OwnedResult | None:
        """Add-time ownership gate: rgid identity first, then normalized name."""
        hit = self.lookup_owned(
            artist,
            album,
            rgid=rgid,
            expected_tracks=expected_tracks,
            min_coverage=min_coverage,
        )
        return hit if hit.owned else None

    def has_album_key(self, artist: str, album: str) -> bool:
        """Return True if any album row matches normalized ``(artist, album)``."""
        key = (norm_artist(artist), norm_album(album))
        return bool(key[0] and key[1] and key in self._by_key)

    def artist_album_counts(self) -> dict[str, int]:
        """Map normalized artist name -> total album row count in the library."""
        counts: dict[str, int] = {}
        for (a, _b), rows_ in self._by_key.items():
            counts[a] = counts.get(a, 0) + len(rows_)
        return counts

    def album_coverage(
        self,
        album_id: int,
        expected_tracks: int | None,
        min_coverage: float,
    ) -> OwnedResult | None:
        """Coverage of one specific library album row from the loaded snapshot."""
        entry = self._albums_by_id.get(album_id)
        if entry is None or entry[0] == 0:
            return None
        items, tracktotal = entry
        expected = expected_tracks or tracktotal
        if not expected:
            return OwnedResult(
                items > 0, album_id, items, 1.0 if items else 0.0, 0
            )
        coverage = items / expected
        return OwnedResult(
            coverage >= min_coverage, album_id, items, coverage, expected
        )

    def lossless_count(self, album_id: int) -> int:
        """Lossless track count for *album_id* from the loaded snapshot."""
        return self._lossless_by_album_id.get(album_id, 0)

    def close(self) -> None:
        """Release any backend resources (no-op for in-memory snapshot)."""
        return None


class BaseLibraryBackend:
    """Convenience base class for implementing new ``LibraryBackend`` plugins.

    Subclasses (e.g. SongKong/Navidrome, OpenSubsonic, Lidarr, filesystem tag
    index) override ``open_oracle`` and the catalog query methods they support.
    Unimplemented optional catalog operations raise ``NotImplementedError``
    rather than failing silently.
    """

    name: str = "custom"
    label: str = "Custom Library"

    def capabilities(self, cfg: Any) -> LibraryCapabilities:
        del cfg
        return LibraryCapabilities(name=self.name, label=self.label)

    def cache_key(self, cfg: Any) -> tuple[Any, ...]:
        return (self.name, str(cfg.music_root))

    def open_oracle(self, cfg: Any) -> LibraryOracle:
        raise NotImplementedError(f"{self.name} backend must implement open_oracle()")

    def db_size_bytes(self, cfg: Any) -> int | None:
        del cfg
        return None

    # --- Browse & facets ---------------------------------------------------
    def albums(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement albums()")

    def album_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement album_ids()")

    def album_groups(self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement album_groups()")

    def album(self, cfg: Any, album_id: int) -> dict[str, Any] | None:
        raise NotImplementedError(f"{self.name} backend does not implement album()")

    def album_art_path(self, cfg: Any, album_id: int) -> Path | None:
        return None

    def artists(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement artists()")

    def artist_names(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement artist_names()")

    def artist_groups(self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement artist_groups()")

    def artist(self, cfg: Any, name: str) -> dict[str, Any] | None:
        raise NotImplementedError(f"{self.name} backend does not implement artist()")

    def tracks(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement tracks()")

    def track_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement track_ids()")

    def track_groups(self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement track_groups()")

    def track(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        raise NotImplementedError(f"{self.name} backend does not implement track()")

    def genres(self, cfg: Any, limit: int = 200) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.name} backend does not implement genres()")

    def albumtypes(self, cfg: Any) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.name} backend does not implement albumtypes()")

    # --- Hygiene -----------------------------------------------------------
    def duplicates(self, cfg: Any, **kw: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement duplicates()")

    def junk(self, cfg: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement junk()")

    def studio_health(self, cfg: Any) -> dict[str, Any]:
        del cfg
        return {
            "supported": False,
            "score": 0,
            "pillars": {"identity": 0, "dedup": 0, "taxonomy": 0, "enrichment": 0},
            "totals": {"albums": 0, "tracks": 0, "artists": 0},
            "identity": {},
            "metadata": {},
            "dedup": {},
            "taxonomy": {},
            "organize": {},
            "enrichment": {},
        }

    def duplicate_release_groups(
        self,
        cfg: Any,
        *,
        q: str = "",
        offset: int = 0,
        limit: int = 40,
    ) -> dict[str, Any]:
        del cfg, q
        return {"total": 0, "offset": offset, "limit": limit, "groups": []}

    def artist_hygiene(
        self,
        cfg: Any,
        *,
        kind: str = "all",
        limit: int = 100,
    ) -> dict[str, Any]:
        del cfg, kind, limit
        return {
            "case_dupes_total": 0,
            "case_dupes": [],
            "collab_ghosts_total": 0,
            "collab_ghosts": [],
        }

    def genre_hygiene(
        self,
        cfg: Any,
        *,
        limit: int = 100,
    ) -> dict[str, Any]:
        del cfg, limit
        return {
            "distinct_genres": 0,
            "blank_albums": 0,
            "blank_tracks": 0,
            "propagatable_tracks": 0,
            "junk_total": 0,
            "junk": [],
            "case_dupes_total": 0,
            "case_dupes": [],
        }

    # --- Stats & seeding ---------------------------------------------------
    def overview(self, cfg: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement overview()")

    def pulse_counts(self, cfg: Any) -> dict[str, Any]:
        raise NotImplementedError(f"{self.name} backend does not implement pulse_counts()")

    def gap_rows(self, cfg: Any, **kw: Any) -> list[tuple[int, str, str, int, int, int]]:
        raise NotImplementedError(f"{self.name} backend does not implement gap_rows()")

    def lossy_rows(self, cfg: Any, **kw: Any) -> list[tuple[int, str, str, int, int]]:
        raise NotImplementedError(f"{self.name} backend does not implement lossy_rows()")

    # --- Operational reads -------------------------------------------------
    def album_item_paths(self, cfg: Any, album_id: int) -> list[Any]:
        raise NotImplementedError(f"{self.name} backend does not implement album_item_paths()")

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
        del cfg, artists_list, album_ids_list, item_ids_list, item_columns, album_columns
        raise NotImplementedError(f"{self.name} backend does not implement removal_targets()")

    def iter_recovery_items(
        self,
        cfg: Any,
        batch_size: int = 2000,
        *,
        connect_fn: Any = None,
    ) -> Iterator[list[Any]]:
        raise NotImplementedError(f"{self.name} backend does not implement iter_recovery_items()")

    def recovery_items_by_ids(
        self,
        cfg: Any,
        item_ids: list[int],
        *,
        connect_fn: Any = None,
    ) -> tuple[list[Any], dict[int, int]]:
        raise NotImplementedError(f"{self.name} backend does not implement recovery_items_by_ids()")

    def download_selection_rows(
        self,
        cfg: Any,
        *,
        item_ids: Sequence[int] = (),
        album_ids: Sequence[int] = (),
        artists_list: Sequence[str] = (),
        max_files: int = 20_000,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError(
            f"{self.name} backend does not implement download_selection_rows()"
        )

    def track_file_row(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        raise NotImplementedError(f"{self.name} backend does not implement track_file_row()")


__all__ = [
    "BaseLibraryBackend",
    "IndexedLibraryOracle",
    "effective_track_total",
    "evaluate_matches",
]
