"""beets DB matching — the "do we already own this?" oracle.

Read-only snapshot against musiclibrary.db (WAL: safe while beets runs).
Loads the full album/track-total/lossless index in __init__ and closes the
SQLite handle immediately in try/finally so callers never hold or touch a
closed DB handle.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from huntarr.db import open_readonly_db
from huntarr.domain import LOSSLESS_SQL, norm_album, norm_artist

log = logging.getLogger("huntarr.library")


def has_items_column(conn: sqlite3.Connection, col: str) -> bool:
    """Return True when *col* exists on the beets ``items`` table."""
    return col in {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}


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


def album_totals_cte(has_disctotal: bool) -> str:
    """SQLite CTE computing per-album ``tracktotal`` across all discs, including
    an estimate for entirely absent discs when ``disctotal > present_discs``."""
    if not has_disctotal:
        return (
            "WITH disc_totals AS ("
            "  SELECT album_id, COALESCE(NULLIF(disc, 0), 1) AS d,"
            "         COALESCE(MAX(tracktotal), 0) AS disc_total"
            "  FROM items WHERE album_id IS NOT NULL"
            "  GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
            "), album_totals AS ("
            "  SELECT album_id, SUM(disc_total) AS tracktotal"
            "  FROM disc_totals GROUP BY album_id"
            ")"
        )
    return (
        "WITH disc_totals AS ("
        "  SELECT album_id, COALESCE(NULLIF(disc, 0), 1) AS d,"
        "         COUNT(id) AS disc_items,"
        "         COALESCE(MAX(tracktotal), 0) AS disc_total,"
        "         COALESCE(MAX(disctotal), 0) AS max_dt"
        "  FROM items WHERE album_id IS NOT NULL"
        "  GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
        "), album_disc_agg AS ("
        "  SELECT album_id,"
        "         SUM(disc_total) AS known_total,"
        "         SUM(disc_items) AS item_count,"
        "         COUNT(*) AS present_discs,"
        "         MAX(max_dt) AS disctotal"
        "  FROM disc_totals GROUP BY album_id"
        "), album_totals AS ("
        "  SELECT album_id,"
        "         CASE WHEN disctotal > 1 AND present_discs > 0 AND present_discs < disctotal THEN"
        "           MAX(known_total,"
        "               (CASE WHEN known_total > 0 THEN known_total ELSE item_count END)"
        "               + (disctotal - present_discs)"
        "                 * MAX(1, CAST(ROUND(1.0 * (CASE WHEN known_total > 0 THEN known_total ELSE item_count END) / present_discs) AS INTEGER)))"
        "         ELSE known_total END AS tracktotal"
        "  FROM album_disc_agg"
        ")"
    )


def album_total_subquery(conn_or_has_dt: sqlite3.Connection | bool) -> str:
    """Schema-safe ``LEFT JOIN (...) _at ON _at.album_id = a.id`` subquery
    exposing ``_at.expected_tracks`` for each album.

    Checks ``has_items_column(conn, "disctotal")`` when passed a SQLite
    connection so older beets DBs without ``items.disctotal`` never crash.
    """
    has_dt = (
        conn_or_has_dt
        if isinstance(conn_or_has_dt, bool)
        else has_items_column(conn_or_has_dt, "disctotal")
    )
    if not has_dt:
        return (
            "LEFT JOIN ("
            "  SELECT album_id, SUM(disc_total) AS expected_tracks"
            "  FROM ("
            "    SELECT album_id,"
            "           COALESCE(NULLIF(disc, 0), 1) AS d,"
            "           COALESCE(MAX(tracktotal), 0) AS disc_total"
            "    FROM items"
            "    WHERE album_id IS NOT NULL"
            "    GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
            "  )"
            "  GROUP BY album_id"
            ") _at ON _at.album_id = a.id"
        )
    return (
        "LEFT JOIN ("
        "  SELECT album_id,"
        "         CASE WHEN disctotal > 1 AND present_discs > 0 AND present_discs < disctotal THEN"
        "           MAX(known_total,"
        "               (CASE WHEN known_total > 0 THEN known_total ELSE item_count END)"
        "               + (disctotal - present_discs)"
        "                 * MAX(1, CAST(ROUND(1.0 * (CASE WHEN known_total > 0 THEN known_total ELSE item_count END) / present_discs) AS INTEGER)))"
        "         ELSE known_total END AS expected_tracks"
        "  FROM ("
        "    SELECT album_id,"
        "           SUM(disc_total) AS known_total,"
        "           SUM(disc_items) AS item_count,"
        "           COUNT(*) AS present_discs,"
        "           MAX(max_dt) AS disctotal"
        "    FROM ("
        "      SELECT album_id,"
        "             COALESCE(NULLIF(disc, 0), 1) AS d,"
        "             COUNT(id) AS disc_items,"
        "             COALESCE(MAX(tracktotal), 0) AS disc_total,"
        "             COALESCE(MAX(disctotal), 0) AS max_dt"
        "      FROM items"
        "      WHERE album_id IS NOT NULL"
        "      GROUP BY album_id, COALESCE(NULLIF(disc, 0), 1)"
        "    )"
        "    GROUP BY album_id"
        "  )"
        ") _at ON _at.album_id = a.id"
    )


@dataclass(frozen=True)
class OwnedResult:
    owned: bool
    album_id: int | None
    item_count: int
    coverage: float
    expected: int          # best-known track total (caller's, else album's; 0 = unknown)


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
    (``allow_subtitle_strip=True`` in ``_load``, ``False`` in ``owned``) and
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


class BeetsLibrary:
    def __init__(self, db_path: Path):
        self._albums_by_id: dict[int, tuple[int, int]] = {}
        self._lossless_by_album_id: dict[int, int] = {}
        self._by_key: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
        self._by_fuzzy_key: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
        self._by_rgid: dict[str, list[tuple[int, int, int]]] = {}

        conn = open_readonly_db(db_path, timeout=15.0)
        try:
            self._load(conn)
        finally:
            conn.close()

    def _load(self, conn: sqlite3.Connection) -> None:
        has_dt = has_items_column(conn, "disctotal")
        cte = album_totals_cte(has_dt)
        rows = conn.execute(
            f"{cte} "
            f"SELECT a.id, a.albumartist, a.album, a.mb_releasegroupid,"
            f"       COUNT(i.id) AS item_count,"
            f"       COALESCE(MAX(at.tracktotal), 0) AS tracktotal,"
            f"       SUM(CASE WHEN UPPER(COALESCE(i.format, '')) IN {LOSSLESS_SQL}"
            f"           THEN 1 ELSE 0 END) AS lossless_count"
            f" FROM albums a"
            f" LEFT JOIN items i ON i.album_id = a.id"
            f" LEFT JOIN album_totals at ON at.album_id = a.id"
            f" GROUP BY a.id"
        ).fetchall()

        for album_id, artist, album, rgid, items, tracktotal, lossless in rows:
            ic = int(items or 0)
            tt = int(tracktotal or 0)
            self._albums_by_id[album_id] = (ic, tt)
            self._lossless_by_album_id[album_id] = int(lossless or 0)

            na = norm_artist(artist or "")
            nb = norm_album(album or "")
            entry = (album_id, ic, tt)
            if na and nb:
                self._by_key.setdefault((na, nb), []).append(entry)
            aks = _artist_keys(artist or "")
            bks = _album_keys(album or "", aks)
            for ak in aks:
                for bk in bks:
                    if (ak, bk) != (na, nb):
                        self._by_fuzzy_key.setdefault((ak, bk), []).append(entry)
            if rgid:
                self._by_rgid.setdefault(rgid, []).append(entry)

    def __enter__(self) -> "BeetsLibrary":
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
        """Map normalized artist name -> total album row count in beets."""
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
        """Coverage of one specific beets album row from the loaded snapshot."""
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
        """No-op (SQLite connection is closed immediately after loading snapshot)."""
        return None


class LibraryCache:
    """Thread-safe TTL cache for ``BeetsLibrary`` snapshots."""

    def __init__(self, default_ttl_s: float = 120.0):
        self._lock = threading.Lock()
        self._default_ttl_s = default_ttl_s
        self._entry: tuple[Path, float, BeetsLibrary] | None = None

    def get(self, cfg: Any, ttl_s: float | None = None) -> BeetsLibrary | None:
        db_path = Path(cfg.beets_db)
        ttl = self._default_ttl_s if ttl_s is None else float(ttl_s)
        now = time.monotonic()
        with self._lock:
            if self._entry is not None:
                cached_path, cached_ts, lib = self._entry
                if cached_path == db_path and (now - cached_ts) < ttl:
                    return lib
            try:
                lib = BeetsLibrary(db_path)
            except (sqlite3.Error, OSError) as exc:
                log.warning("failed to load beets library %s: %s", db_path, exc)
                return None
            self._entry = (db_path, time.monotonic(), lib)
            return lib

    def invalidate(self) -> None:
        with self._lock:
            self._entry = None


library_cache = LibraryCache()


def get_cached_library(cfg: Any, ttl_s: float = 120.0) -> BeetsLibrary | None:
    return library_cache.get(cfg, ttl_s=ttl_s)


def invalidate_library_cache() -> None:
    library_cache.invalidate()


__all__ = [
    "BeetsLibrary",
    "LibraryCache",
    "OwnedResult",
    "album_total_subquery",
    "album_totals_cte",
    "effective_track_total",
    "get_cached_library",
    "has_items_column",
    "invalidate_library_cache",
    "library_cache",
]
