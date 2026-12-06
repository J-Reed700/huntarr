"""Reusable base primitives for Huntarr library data backends.

Layer 2 — contains zero beets-specific SQL or storage assumptions. Any library
backend (beets, SongKong/Navidrome, OpenSubsonic, Lidarr, filesystem scanner)
can subclass ``IndexedLibraryOracle`` or ``BaseLibraryBackend`` to reuse
Huntarr's canonical ownership-matching rules and safe default stubs.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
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


def _evaluate_matches(
    matches: list[tuple[int, int, int]],
    expected_tracks: int | None,
    min_coverage: float,
) -> OwnedResult:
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


# Only split explicit collaboration joiners — NEVER split bare ',', '&', 'and', or
# unspaced '/' (which would corrupt band names like "Earth, Wind & Fire",
# "Tyler, The Creator", "Belle and Sebastian", "AC/DC", "Above & Beyond").
_CO_ARTIST_SPLIT_RE = re.compile(
    r"(?:\s+(?:/|×|\bvs\.?|\bfeat\.?|\bft\.?|\bfeaturing|\bwith)\s+)",
    re.IGNORECASE,
)
_LEADING_ARTICLE_RE = re.compile(r"^(?:a|an|the)\s+", re.IGNORECASE)
_SUBTITLE_SPLIT_RE = re.compile(r"\s*(?::|\s[-–—])\s+")
# Never strip subtitles that denote a distinct volume, part, sequel, or live/remix edition.
_DISTINCT_SUBTITLE_RE = re.compile(
    r"\b(?:live|remix(?:es)?|instrumental|acoustic|demos?|"
    r"vol(?:ume)?\.?\s*\w+|part\s+\w+|pt\.?\s*\w+|chapter\s+\w+|"
    r"act\s+\w+|season\s+\w+|episode\s+\w+|disc\s+\w+|book\s+\w+|"
    r"[ivxlcdm]+|\d+)\b",
    re.IGNORECASE,
)


def _artist_keys(artist: str) -> set[str]:
    """Return normalized full artist plus explicit collaboration co-artists."""
    out: set[str] = set()
    full = norm_artist(artist)
    if full:
        out.add(full)
    for part in _CO_ARTIST_SPLIT_RE.split(artist or ""):
        np = norm_artist(part)
        if np and np != "various artists" and len(np) >= 3:
            out.add(np)
    return out


def _album_keys(
    album: str,
    artist_keys: set[str] | None = None,
    *,
    allow_subtitle_strip: bool = True,
) -> set[str]:
    """Return normalized album plus conservative base-title variants.

    Subtitle stripping is applied ONE-WAY on library albums only
    (``allow_subtitle_strip=True`` when indexing, ``False`` in ``owned``) and
    never strips volume/part/sequel/live/remix suffixes so ``Dune: Part One``
    can never collide with ``Dune: Part Two`` or ``Rumours: Live`` with ``Rumours``.
    """
    out: set[str] = set()
    raw = (album or "").strip()
    base = norm_album(raw)
    if base:
        out.add(base)
        no_art = _LEADING_ARTICLE_RE.sub("", base).strip()
        if len(no_art) >= 4:
            out.add(no_art)
    if allow_subtitle_strip:
        parts = _SUBTITLE_SPLIT_RE.split(raw, maxsplit=1)
        if len(parts) == 2:
            head, tail = parts[0].strip(), parts[1].strip()
            if head and tail and not _DISTINCT_SUBTITLE_RE.search(tail):
                nh = norm_album(head)
                is_artist_prefix = bool(
                    artist_keys and any(nh == ak or ak.endswith(" " + nh) for ak in artist_keys)
                )
                if len(nh) >= 4 and not is_artist_prefix:
                    out.add(nh)
                    no_art_h = _LEADING_ARTICLE_RE.sub("", nh).strip()
                    if len(no_art_h) >= 4:
                        out.add(no_art_h)
    return out


class IndexedLibraryOracle:
    """In-memory ``LibraryOracle`` built from backend-agnostic ``AlbumSnapshotRecord`` rows.

    Provides exact + conservative fuzzy matching, split-album aggregation,
    MusicBrainz release-group matching, and lossless counts without holding any
    open DB/HTTP handle after construction.
    """

    def __init__(self, records: Iterable[AlbumSnapshotRecord] = ()) -> None:
        self._albums_by_id: dict[int, tuple[int, int]] = {}
        self._lossless_by_album_id: dict[int, int] = {}
        self._by_key: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
        self._by_fuzzy_key: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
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
            aks = _artist_keys(rec.artist or "")
            bks = _album_keys(rec.album or "", aks)
            for ak in aks:
                for bk in bks:
                    if (ak, bk) != (na, nb):
                        self._by_fuzzy_key.setdefault((ak, bk), []).append(entry)
            if rec.rgid:
                self._by_rgid.setdefault(rec.rgid, []).append(entry)

    def __enter__(self) -> "IndexedLibraryOracle":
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
        return _evaluate_matches(matches, expected_tracks, min_coverage)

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
        exact = _evaluate_matches(matches, expected_tracks, min_coverage)
        if exact.owned:
            return exact

        # Fallback: match explicit collaboration co-artists and one-way library
        # edition subtitles, evaluating each candidate album individually so two
        # unrelated partial albums never sum their track counts together.
        exact_ids: set[int] = {m[0] for m in matches}
        seen_fuzzy: set[int] = set(exact_ids)
        aks = _artist_keys(artist)
        bks = _album_keys(album, aks, allow_subtitle_strip=False)
        best = exact
        for ak in aks:
            for bk in bks:
                for bucket in (self._by_key.get((ak, bk), ()), self._by_fuzzy_key.get((ak, bk), ())):
                    for entry in bucket:
                        if entry[0] in seen_fuzzy:
                            continue
                        seen_fuzzy.add(entry[0])
                        cand = _evaluate_matches([*matches, entry], expected_tracks, min_coverage)
                        if cand.owned and (not best.owned or cand.coverage > best.coverage):
                            best = cand
                        elif not best.owned and cand.item_count > best.item_count:
                            best = cand
        return best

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
        return (self.name, str(getattr(cfg, "music_root", "")))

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
    ) -> tuple[
        dict[int, dict[str, Any]],
        dict[int, dict[str, Any]],
        set[int],
        set[int],
        dict[int, int],
    ]:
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
        item_ids: list[int] = (),
        album_ids: list[int] = (),
        artists_list: list[str] = (),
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
    "_album_keys",
    "_artist_keys",
    "_evaluate_matches",
    "effective_track_total",
]
