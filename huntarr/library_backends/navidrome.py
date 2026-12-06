"""Concrete Navidrome SQLite implementation of Huntarr's ``LibraryBackend`` interface.

Layer 2 — implements ``huntarr.ports.LibraryBackend`` (owned-library oracle +
full read-only catalog queries: browse, hygiene, stats, seeding, recovery, and
downloads) against a read-only ``navidrome.db``.

Ideal for SongKong / MusicBrainz Picard / manual-tagging stacks that use
Navidrome as their library indexer instead of beets.
"""
from __future__ import annotations

import os
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, cast

from huntarr.domain import LOSSLESS_FORMATS, chunked, escape_like
from huntarr.helpers.library_remove import Targets
from huntarr.library_backends.navidrome_common import (
    NavidromeLibrary,
    NavidromeSchema,
    connect,
    find_album_art_file,
    host_path,
    library_path_map,
    parse_lyrics_text,
    resolve_media_path,
)
from huntarr.ports import LibraryCapabilities, LibraryOracle

_ADDED_WINDOWS = {
    "1d": 86_400,
    "7d": 7 * 86_400,
    "30d": 30 * 86_400,
    "90d": 90 * 86_400,
    "365d": 365 * 86_400,
}

_ALBUM_SORTS = {
    "artist": "artist COLLATE NOCASE, year, album COLLATE NOCASE",
    "album": "album COLLATE NOCASE",
    "year": "year DESC, artist COLLATE NOCASE",
    "year_asc": "year ASC, artist COLLATE NOCASE",
    "added": "album_added DESC",
    "tracks": "tracks DESC",
    "coverage": "coverage ASC, artist COLLATE NOCASE",
    "quality": "lossless_share ASC, artist COLLATE NOCASE",
    "genre": "genre COLLATE NOCASE, artist COLLATE NOCASE",
    "length": "length DESC",
    "bitrate": "max_bitrate DESC",
}

_ARTIST_SORTS = {
    "name": "name COLLATE NOCASE",
    "albums": "albums DESC, name COLLATE NOCASE",
    "tracks": "tracks DESC",
    "added": "last_added DESC",
    "quality": "lossless_share ASC, name COLLATE NOCASE",
    "year": "first_year ASC, name COLLATE NOCASE",
    "newest": "last_year DESC, name COLLATE NOCASE",
    "genre": "genre COLLATE NOCASE, name COLLATE NOCASE",
    "length": "length DESC",
}

_TRACK_SORTS = {
    "artist": "artist COLLATE NOCASE, album, disc, track",
    "album": "album COLLATE NOCASE, disc, track",
    "title": "title COLLATE NOCASE",
    "added": "added DESC",
    "year": "year DESC, album, track",
    "bitrate": "kbps DESC",
    "bitrate_asc": "kbps ASC",
    "length": "secs DESC",
    "length_asc": "secs ASC",
    "bpm": "bpm DESC",
    "genre": "genre COLLATE NOCASE, artist COLLATE NOCASE",
}

_ALBUM_GROUP_KEYS = {
    "genre": "COALESCE(NULLIF(genre,''), '(no genre)')",
    "decade": "CASE WHEN year > 0 THEN (year/10)*10 ELSE 0 END",
    "year": "COALESCE(year, 0)",
    "type": "COALESCE(NULLIF(albumtype,''), '(untyped)')",
    "artist": "artist",
    "letter": (
        "CASE WHEN UPPER(SUBSTR(artist,1,1)) BETWEEN 'A' AND 'Z'"
        " THEN UPPER(SUBSTR(artist,1,1)) ELSE '#' END"
    ),
    "quality": (
        "CASE WHEN tracks = 0 THEN 'empty'"
        " WHEN lossless_share >= 1 THEN 'lossless'"
        " WHEN lossless_share > 0 THEN 'mixed' ELSE 'lossy' END"
    ),
    "format": "COALESCE(formats, '')",
    "label": "COALESCE(NULLIF(label,''), '(no label)')",
    "country": "COALESCE(NULLIF(country,''), '(unknown)')",
}

_ARTIST_GROUP_KEYS = {
    "genre": "COALESCE(NULLIF(genre,''), '(no genre)')",
    "decade": "CASE WHEN first_year > 0 THEN (first_year/10)*10 ELSE 0 END",
    "quality": (
        "CASE WHEN lossless_share >= 1 THEN 'lossless'"
        " WHEN lossless_share > 0 THEN 'mixed' ELSE 'lossy' END"
    ),
    "letter": (
        "CASE WHEN UPPER(SUBSTR(name,1,1)) BETWEEN 'A' AND 'Z'"
        " THEN UPPER(SUBSTR(name,1,1)) ELSE '#' END"
    ),
    "size": (
        "CASE WHEN albums >= 10 THEN '10+ albums'"
        " WHEN albums >= 4 THEN '4-9 albums'"
        " WHEN albums >= 2 THEN '2-3 albums' ELSE '1 album' END"
    ),
}


def _split_filters(filt: str) -> list[str]:
    return [f.strip() for f in (filt or "").split(",") if f.strip()]


def _chunked_in(col: str, values: list[str], negate: bool = False) -> tuple[str, list[str]]:
    if not values:
        return ("1" if negate else "0"), []
    parts: list[str] = []
    args: list[str] = []
    op = "NOT IN" if negate else "IN"
    joiner = " AND " if negate else " OR "
    for batch in chunked(values, 400):
        ph = ",".join("?" * len(batch))
        parts.append(f"{col} {op} ({ph})")
        args.extend(batch)
    return "(" + joiner.join(parts) + ")", args


def _album_select(
    schema: NavidromeSchema,
    extra_cols: str = "",
    *,
    extra_mf_where: str = "",
) -> str:
    subq = schema.album_totals_subquery(extra_mf_where=extra_mf_where)
    ll = schema.mf_lossless("mf")
    fmt = schema.mf_format("mf")
    mf_live = schema.mf_live("mf")
    extra = f" {extra_cols.strip().rstrip(',')}," if extra_cols.strip() else ""
    return (
        f"SELECT a.rowid AS id, a.album_artist AS artist, a.name AS album,"
        f" {schema.album_year('a')} AS year,"
        f" {schema.album_genre('a')} AS genre,"
        f" {schema.album_type('a')} AS albumtype,"
        f" {schema.album_rgid('a')} AS rgid,"
        f" {schema.album_mbid('a')} AS mb_albumid,"
        f" COALESCE(a.compilation, 0) AS comp,"
        f" {schema.album_label('a')} AS label,"
        f" {schema.album_country('a')} AS country,"
        f" {schema.album_artist_mbid('a')} AS mb_albumartistid,"
        f" {schema.album_added_ts('a')} AS album_added,{extra}"
        f" {schema.album_has_art('a')} AS has_art,"
        f" COUNT(mf.rowid) AS tracks,"
        f" COALESCE(MAX(_at.expected_tracks), 0) AS tracktotal,"
        f" {schema.mf_disctotal_agg('mf')} AS disctotal,"
        f" SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) AS lossless,"
        f" CAST(SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) AS REAL) / MAX(COUNT(mf.rowid), 1) AS lossless_share,"
        f" CASE WHEN COALESCE(MAX(_at.expected_tracks), 0) > 0"
        f"      THEN CAST(COUNT(mf.rowid) AS REAL) / MAX(_at.expected_tracks) ELSE 1.0 END AS coverage,"
        f" GROUP_CONCAT(DISTINCT {fmt}) AS formats,"
        f" MAX(COALESCE(mf.bit_rate, 0) * 1000) AS max_bitrate,"
        f" MAX({schema.mf_bitdepth('mf')}) AS max_bitdepth,"
        f" MAX({schema.mf_samplerate('mf')}) AS max_samplerate,"
        f" COALESCE(SUM(mf.duration), 0) AS length,"
        f" MAX({schema.mf_added_ts('mf')}) AS added_ts"
        f" FROM album a"
        f" LEFT JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
        f" {subq}"
    )


def _album_clauses(
    schema: NavidromeSchema,
    *,
    q: str = "",
    artist: str = "",
    genre: str = "",
    label: str = "",
    year: int | None = None,
    decade: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    filt: str = "",
    fmt: str = "",
    albumtype: str = "",
    added: str = "",
    letter: str = "",
    min_tracks: int | None = None,
    max_tracks: int | None = None,
    names_in: list[str] | None = None,
    names_not_in: list[str] | None = None,
) -> tuple[str, list[Any]]:
    where: list[str] = [schema.album_live("a")]
    having: list[str] = []
    args: list[Any] = []
    hargs: list[Any] = []

    yr = schema.album_year("a")
    gn = schema.album_genre("a")
    lb = schema.album_label("a")
    at = schema.album_type("a")
    mb = schema.album_mbid("a")
    ad = schema.album_added_ts("a")
    ll = schema.mf_lossless("mf")
    mf_fmt = schema.mf_format("mf")
    has_art = schema.album_has_art("a")

    if q:
        pat = f"%{escape_like(q)}%"
        where.append("(a.name LIKE ? ESCAPE '\\' OR a.album_artist LIKE ? ESCAPE '\\')")
        args.extend([pat, pat])
    if artist:
        where.append("a.album_artist = ?")
        args.append(artist)
    if genre:
        if genre == "__none__":
            where.append(f"({gn} = '')")
        else:
            where.append(f"{gn} = ?")
            args.append(genre)
    if label:
        if label == "__none__":
            where.append(f"({lb} = '')")
        else:
            where.append(f"{lb} = ?")
            args.append(label)
    if year:
        where.append(f"{yr} = ?")
        args.append(year)
    if decade:
        where.append(f"{yr} >= ? AND {yr} < ?")
        args.extend([decade, decade + 10])
    if year_from:
        where.append(f"{yr} >= ?")
        args.append(year_from)
    if year_to:
        where.append(f"{yr} <= ?")
        args.append(year_to)
    if albumtype:
        if albumtype == "__none__":
            where.append(f"({at} = '')")
        else:
            where.append(f"{at} = ?")
            args.append(albumtype)
    if letter:
        if letter == "#":
            where.append("NOT (UPPER(SUBSTR(a.album_artist,1,1)) BETWEEN 'A' AND 'Z')")
        else:
            where.append("UPPER(SUBSTR(a.album_artist,1,1)) = ?")
            args.append(letter.upper()[:1])
    if added in _ADDED_WINDOWS:
        where.append(f"{ad} > ?")
        args.append(int(time.time() - _ADDED_WINDOWS[added]))
    if names_in is not None:
        clause, cargs = _chunked_in("a.album_artist", list(names_in), negate=False)
        where.append(clause)
        args.extend(cargs)
    if names_not_in:
        clause, cargs = _chunked_in("a.album_artist", list(names_not_in), negate=True)
        where.append(clause)
        args.extend(cargs)

    for f in _split_filters(filt):
        if f == "incomplete":
            having.append("COUNT(mf.rowid) < COALESCE(MAX(_at.expected_tracks), 0)")
        elif f == "complete":
            having.append(
                "COUNT(mf.rowid) > 0 AND COUNT(mf.rowid) >= COALESCE(MAX(_at.expected_tracks), 0)"
            )
        elif f == "noart":
            where.append(f"({has_art}) = 0")
        elif f == "art":
            where.append(f"({has_art}) = 1")
        elif f == "lossy":
            having.append(
                f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = 0 AND COUNT(mf.rowid) > 0"
            )
        elif f == "lossless":
            having.append(
                f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = COUNT(mf.rowid) AND COUNT(mf.rowid) > 0"
            )
        elif f == "mixed":
            having.append(
                f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) BETWEEN 1 AND COUNT(mf.rowid) - 1"
            )
        elif f == "hires":
            having.append(
                f"(MAX({schema.mf_bitdepth('mf')}) > 16 OR MAX({schema.mf_samplerate('mf')}) > 48000)"
            )
        elif f == "nombid":
            where.append(f"({mb} = '')")
        elif f == "mbid":
            where.append(f"({mb} != '')")
        elif f in ("singles", "onetrack"):
            having.append("COUNT(mf.rowid) = 1")
        elif f == "empty":
            having.append("COUNT(mf.rowid) = 0")
        elif f == "comp":
            where.append("COALESCE(a.compilation, 0) = 1")
        elif f == "nogenre":
            where.append(f"({gn} = '')")
        elif f == "noyear":
            where.append(f"({yr} = 0)")
        elif f == "recent":
            where.append(f"{ad} > ?")
            args.append(int(time.time() - 7 * 86_400))
        elif f == "multidisc":
            having.append(f"{schema.mf_disctotal_agg('mf')} > 1")

    if fmt:
        having.append(
            f"',' || COALESCE(GROUP_CONCAT(DISTINCT {mf_fmt}), '') || ','"
            " LIKE ? ESCAPE '\\'"
        )
        hargs.append(f"%,{escape_like(fmt.upper())},%")
    if min_tracks is not None:
        having.append("COUNT(mf.rowid) >= ?")
        hargs.append(int(min_tracks))
    if max_tracks is not None:
        having.append("COUNT(mf.rowid) <= ?")
        hargs.append(int(max_tracks))

    sql = _album_select(schema)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " GROUP BY a.rowid"
    if having:
        sql += " HAVING " + " AND ".join(having)
    return sql, args + hargs


def _artist_clauses(
    schema: NavidromeSchema,
    *,
    q: str = "",
    letter: str = "",
    genre: str = "",
    decade: int | None = None,
    filt: str = "",
    added: str = "",
    min_albums: int | None = None,
    max_albums: int | None = None,
    names_in: list[str] | None = None,
    names_not_in: list[str] | None = None,
) -> tuple[str, list[Any]]:
    a_live = schema.album_live("a")
    mf_live = schema.mf_live("mf")
    gn = schema.album_genre("a")
    yr = schema.album_year("a")
    mb = schema.album_mbid("a")
    amb = schema.album_artist_mbid("a")
    ll = schema.mf_lossless("mf")
    mf_ad = schema.mf_added_ts("mf")

    where: list[str] = [a_live, "a.album_artist != ''"]
    having: list[str] = []
    args: list[Any] = []
    hargs: list[Any] = []

    if q:
        where.append("a.album_artist LIKE ? ESCAPE '\\'")
        args.append(f"%{escape_like(q)}%")
    if letter:
        if letter == "#":
            where.append("NOT (UPPER(SUBSTR(a.album_artist,1,1)) BETWEEN 'A' AND 'Z')")
        else:
            where.append("UPPER(SUBSTR(a.album_artist,1,1)) = ?")
            args.append(letter.upper()[:1])
    if genre:
        if genre == "__none__":
            where.append(f"({gn} = '')")
        else:
            where.append(f"{gn} = ?")
            args.append(genre)
    if decade:
        where.append(f"{yr} >= ? AND {yr} < ?")
        args.extend([decade, decade + 10])
    if added in _ADDED_WINDOWS:
        having.append(f"MAX({mf_ad}) > ?")
        hargs.append(int(time.time() - _ADDED_WINDOWS[added]))
    if names_in is not None:
        clause, cargs = _chunked_in("a.album_artist", list(names_in), negate=False)
        where.append(clause)
        args.extend(cargs)
    if names_not_in:
        clause, cargs = _chunked_in("a.album_artist", list(names_not_in), negate=True)
        where.append(clause)
        args.extend(cargs)

    for f in _split_filters(filt):
        if f == "lossy":
            having.append(f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = 0 AND COUNT(mf.rowid) > 0")
        elif f == "lossless":
            having.append(
                f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = COUNT(mf.rowid) AND COUNT(mf.rowid) > 0"
            )
        elif f == "mixed":
            having.append(
                f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) BETWEEN 1 AND COUNT(mf.rowid) - 1"
            )
        elif f == "one_track":
            having.append("COUNT(mf.rowid) = 1")
        elif f == "one_album":
            having.append("COUNT(DISTINCT a.rowid) = 1")
        elif f == "multi_album":
            having.append("COUNT(DISTINCT a.rowid) > 1")
        elif f == "noartistid":
            having.append(f"COALESCE(MAX(NULLIF({amb}, '')), '') = ''")
        elif f == "nombid":
            having.append(f"COUNT(DISTINCT CASE WHEN {mb} = '' THEN a.rowid END) > 0")
        elif f == "incomplete":
            subq = schema.album_totals_subquery()
            where.append(
                f"a.album_artist IN ("
                f"  SELECT a.album_artist FROM album a"
                f"  JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
                f"  {subq}"
                f"  WHERE {a_live}"
                f"  GROUP BY a.rowid"
                f"  HAVING COUNT(mf.rowid) < COALESCE(MAX(_at.expected_tracks), 0)"
                f")"
            )

    if min_albums is not None:
        having.append("COUNT(DISTINCT a.rowid) >= ?")
        hargs.append(int(min_albums))
    if max_albums is not None:
        having.append("COUNT(DISTINCT a.rowid) <= ?")
        hargs.append(int(max_albums))

    top_genre_cte = (
        f"WITH top_genre AS ("
        f"  SELECT album_artist, genre FROM ("
        f"    SELECT a.album_artist, {gn} AS genre,"
        f"           ROW_NUMBER() OVER (PARTITION BY a.album_artist ORDER BY COUNT(*) DESC, {gn}) AS rn"
        f"    FROM album a WHERE {a_live} AND {gn} != ''"
        f"    GROUP BY a.album_artist, {gn}"
        f"  ) WHERE rn = 1"
        f")"
    )
    sql = (
        f"{top_genre_cte} "
        f"SELECT a.album_artist AS name,"
        f"       COUNT(DISTINCT a.rowid) AS albums,"
        f"       COUNT(mf.rowid) AS tracks,"
        f"       MAX({mf_ad}) AS last_added,"
        f"       CAST(SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) AS REAL) / MAX(COUNT(mf.rowid), 1) AS lossless_share,"
        f"       MIN(NULLIF({yr}, 0)) AS first_year,"
        f"       MAX({yr}) AS last_year,"
        f"       COALESCE(MAX(NULLIF({amb}, '')), '') AS mbid,"
        f"       MIN(tg.genre) AS genre,"
        f"       COUNT(DISTINCT CASE WHEN {mb} = '' THEN a.rowid END) AS albums_nombid,"
        f"       COALESCE(SUM(mf.duration), 0) AS length"
        f" FROM album a"
        f" LEFT JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
        f" LEFT JOIN top_genre tg ON tg.album_artist = a.album_artist"
        f" WHERE {' AND '.join(where)}"
        f" GROUP BY a.album_artist"
    )
    if having:
        sql += " HAVING " + " AND ".join(having)
    return sql, args + hargs


def _track_clauses(
    schema: NavidromeSchema,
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
) -> tuple[str, list[Any]]:
    where: list[str] = [schema.mf_live("mf")]
    args: list[Any] = []

    gn = schema.mf_genre("mf")
    mf_fmt = schema.mf_format("mf")
    ll = schema.mf_lossless("mf")
    yr = schema.album_year("a")
    mf_ad = schema.mf_added_ts("mf")
    mb_t = schema.mf_mb_trackid("mf")
    bd = schema.mf_bitdepth("mf")
    sr = schema.mf_samplerate("mf")

    if q:
        pat = f"%{escape_like(q)}%"
        where.append(
            "(mf.title LIKE ? ESCAPE '\\' OR mf.artist LIKE ? ESCAPE '\\'"
            " OR COALESCE(a.name, mf.album) LIKE ? ESCAPE '\\')"
        )
        args.extend([pat, pat, pat])
    if fmt:
        where.append(f"{mf_fmt} = ?")
        args.append(fmt.upper())
    if genre:
        if genre == "__none__":
            where.append(f"({gn} = '')")
        else:
            where.append(f"{gn} = ?")
            args.append(genre)
    if album_id is not None:
        where.append("a.rowid = ?")
        args.append(int(album_id))
    if artist:
        where.append("(mf.album_artist = ? OR mf.artist = ?)")
        args.extend([artist, artist])
    if year:
        where.append(f"COALESCE(NULLIF({yr}, 0), mf.year, 0) = ?")
        args.append(int(year))
    if decade:
        eff_y = f"COALESCE(NULLIF({yr}, 0), mf.year, 0)"
        where.append(f"{eff_y} >= ? AND {eff_y} < ?")
        args.extend([decade, decade + 10])
    if added in _ADDED_WINDOWS:
        where.append(f"{mf_ad} > ?")
        args.append(int(time.time() - _ADDED_WINDOWS[added]))
    if min_kbps is not None:
        where.append("COALESCE(mf.bit_rate, 0) >= ?")
        args.append(int(min_kbps))
    if max_kbps is not None:
        where.append("COALESCE(mf.bit_rate, 0) <= ?")
        args.append(int(max_kbps))

    for f in _split_filters(filt):
        if f == "lossy":
            where.append(f"NOT ({ll})")
        elif f == "lossless":
            where.append(f"({ll})")
        elif f == "hires":
            where.append(f"({bd} > 16 OR {sr} > 48000)")
        elif f == "short":
            where.append("mf.duration > 0 AND mf.duration < 45")
        elif f == "lowbit":
            where.append(f"NOT ({ll}) AND COALESCE(mf.bit_rate, 0) > 0 AND mf.bit_rate < 128")
        elif f == "untitled":
            where.append(
                "(mf.title = '' OR mf.artist = ''"
                " OR LOWER(mf.title) IN ('unknown','untitled','track')"
                " OR LOWER(mf.artist) IN ('unknown','unknown artist','various artists','va'))"
            )
        elif f == "nombid":
            where.append(f"({mb_t} = '')")
        elif f == "noalbum":
            where.append("a.rowid IS NULL")
        elif f == "lone_va":
            where.append(
                "COALESCE(a.compilation, 0) = 1 AND COALESCE(a.song_count, 0) = 1"
            )
        elif f == "lyrics":
            where.append(f"({schema.mf_has_lyrics('mf')}) = 1")
        elif f == "nolyrics":
            where.append(f"({schema.mf_has_lyrics('mf')}) = 0")

    return " WHERE " + " AND ".join(where), args


def _dup_key_expr(schema: NavidromeSchema) -> str:
    mb_t = schema.mf_mb_trackid("mf")
    return (
        f"CASE WHEN {mb_t} != ''"
        f" THEN 'mb:' || {mb_t}"
        f" ELSE 'tag:' || LOWER(TRIM(mf.artist)) || '|' || LOWER(TRIM(mf.title))"
        f" || '|' || CAST(ROUND(mf.duration / 4.0) AS INT) END"
    )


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
        order = _ALBUM_SORTS.get(sort, _ALBUM_SORTS["added"])
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            sql, args = _album_clauses(
                schema,
                q=q,
                artist=artist,
                genre=genre,
                label=label,
                year=year,
                decade=decade,
                year_from=year_from,
                year_to=year_to,
                filt=filt,
                fmt=fmt,
                albumtype=albumtype,
                added=added,
                letter=letter,
                min_tracks=min_tracks,
                max_tracks=max_tracks,
            )
            conn.execute("BEGIN")
            total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
            rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM ({sql}) ORDER BY {order} LIMIT ? OFFSET ?",
                    [*args, limit, offset],
                )
            ]
        finally:
            conn.close()
        for r in rows:
            r["coverage"] = round(r["coverage"] or 0, 3)
            r["lossless_share"] = round(r["lossless_share"] or 0, 3)
        return {"total": total, "albums": rows, "offset": offset, "limit": limit}

    def album_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            sql, args = _album_clauses(schema, **kw)
            total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
            rows = conn.execute(
                f"SELECT id, artist, album, tracks FROM ({sql}) LIMIT ?",
                [*args, cap],
            ).fetchall()
        finally:
            conn.close()
        return {
            "total": total,
            "capped": total > cap,
            "albums": [
                {"id": r[0], "artist": r[1], "album": r[2], "tracks": r[3]}
                for r in rows
            ],
        }

    def album_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        key = _ALBUM_GROUP_KEYS.get(by)
        if not key:
            return {"by": by, "groups": [], "error": "unknown group key"}
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            sql, args = _album_clauses(schema, **kw)
            rows = conn.execute(
                f"SELECT {key} AS k, COUNT(*) AS albums, SUM(tracks) AS tracks,"
                f" COUNT(DISTINCT artist) AS artists,"
                f" ROUND(AVG(lossless_share), 3), SUM(length) FROM ({sql})"
                f" GROUP BY k ORDER BY albums DESC, k LIMIT ?",
                [*args, limit],
            ).fetchall()
        finally:
            conn.close()
        return {
            "by": by,
            "groups": [
                {
                    "key": str(r[0]),
                    "albums": r[1],
                    "tracks": r[2] or 0,
                    "artists": r[3] or 0,
                    "lossless_share": r[4] or 0,
                    "hours": round((r[5] or 0) / 3600, 1),
                }
                for r in rows
            ],
        }

    def album(self, cfg: Any, album_id: int) -> dict[str, Any] | None:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            conn.execute("BEGIN")
            extra_parts = [
                f"{schema.album_sort_artist('a')} AS albumartist_sort",
                f"{schema.album_status('a')} AS albumstatus",
                f"{schema.album_disambig('a')} AS albumdisambig",
                f"{schema.album_catalognum('a')} AS catalognum",
                f"{schema.album_orig_year('a')} AS original_year",
                "a.id AS _nav_id",
                "COALESCE(a.embed_art_path, '') AS embed_art_path",
                f"{schema.album_library_id('a')} AS library_id",
            ]
            if "folder_ids" in schema.album_cols:
                extra_parts.append("a.folder_ids AS folder_ids")
            id_row = conn.execute(
                f"SELECT a.id FROM album a WHERE a.rowid = ? AND {schema.album_live('a')}",
                (int(album_id),),
            ).fetchone()
            if not id_row:
                return None
            nav_album_id = id_row[0]
            head = conn.execute(
                _album_select(
                    schema,
                    extra_cols=", ".join(extra_parts),
                    extra_mf_where="mf.album_id = ?",
                )
                + f" WHERE a.rowid = ? AND {schema.album_live('a')} GROUP BY a.rowid",
                (nav_album_id, int(album_id)),
            ).fetchone()
            if not head:
                return None

            art_file = find_album_art_file(cfg, conn, schema, head, lib_paths)
            out = dict(head)
            out.pop("_nav_id", None)
            out.pop("folder_ids", None)
            out.pop("embed_art_path", None)
            out.pop("library_id", None)

            items = [
                dict(r)
                for r in conn.execute(
                    f"SELECT mf.rowid AS id, mf.disc_number AS disc, mf.track_number AS track,"
                    f" mf.title, mf.artist, mf.duration AS length,"
                    f" COALESCE(mf.bit_rate, 0) * 1000 AS bitrate,"
                    f" {schema.mf_format('mf')} AS format,"
                    f" {schema.mf_samplerate('mf')} AS samplerate,"
                    f" {schema.mf_bitdepth('mf')} AS bitdepth,"
                    f" {schema.mf_channels('mf')} AS channels,"
                    f" {schema.mf_genre('mf')} AS genre,"
                    f" {schema.mf_bpm('mf')} AS bpm,"
                    f" {schema.mf_key('mf')} AS initial_key,"
                    f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
                    f" {schema.mf_mb_albumid('mf')} AS mb_albumid,"
                    f" '' AS acoustid_id,"
                    f" mf.path AS _raw_path,"
                    f" {schema.mf_library_id('mf')} AS _lib_id,"
                    f" {schema.mf_added_ts('mf')} AS added,"
                    f" {schema.mf_comment('mf')} AS comments,"
                    f" {schema.mf_has_lyrics('mf')} AS has_lyrics,"
                    f" {schema.mf_mtime_ts('mf')} AS mtime,"
                    f" {schema.mf_tracktotal('mf')} AS tracktotal"
                    f" FROM media_file mf"
                    f" WHERE mf.album_id = ? AND {schema.mf_live('mf')}"
                    f" ORDER BY mf.disc_number, mf.track_number, mf.title COLLATE NOCASE",
                    (nav_album_id,),
                )
            ]
        finally:
            conn.close()

        out["artpath"] = str(art_file) if art_file is not None else ""
        out["art_exists"] = bool(art_file and art_file.is_file())
        out["coverage"] = round(out.get("coverage") or 0, 3)
        out["lossless_share"] = round(out.get("lossless_share") or 0, 3)

        dirs: set[str] = set()
        missing_files = 0
        disc_totals: dict[int, int] = {}
        have: set[tuple[int, int]] = set()
        have_tracks_any_disc: set[int] = set()

        for it in items:
            raw_p = it.pop("_raw_path", "")
            lp = lib_paths.get(int(it.pop("_lib_id", 0) or 0), "")
            mapped = resolve_media_path(cfg, raw_p, lp)
            hp = host_path(cfg, raw_p, lp)
            it["exists"] = bool(hp and hp.is_file())
            if not it["exists"]:
                missing_files += 1
            it["path"] = mapped
            it["file"] = os.path.basename(mapped)
            if mapped:
                dirs.add(os.path.dirname(mapped))
            it["lossless"] = (it["format"] or "").upper() in LOSSLESS_FORMATS
            it["kbps"] = int((it["bitrate"] or 0) / 1000)

            disc_no = it["disc"] or 1
            if it["track"]:
                have.add((disc_no, it["track"]))
                have_tracks_any_disc.add(it["track"])
            tt = it.get("tracktotal") or 0
            if tt > disc_totals.get(disc_no, 0):
                disc_totals[disc_no] = tt

        out["items"] = items
        out["dirs"] = sorted(dirs)
        out["missing_files"] = missing_files

        disctotal = min(int(out.get("disctotal") or 1), 100)
        missing_tracks: list[str] = []
        if disctotal <= 1:
            total = min(int(out.get("tracktotal") or 0), 500)
            if total:
                for n in range(1, total + 1):
                    if n not in have_tracks_any_disc:
                        missing_tracks.append(str(n))
                        if len(missing_tracks) >= 60:
                            break
        else:
            all_discs = sorted(set(disc_totals) | set(range(1, disctotal + 1)))
            for d in all_discs:
                dt = min(int(disc_totals.get(d, 0)), 500)
                if dt <= 0:
                    missing_tracks.append(f"disc {d}")
                    if len(missing_tracks) >= 60:
                        break
                    continue
                for n in range(1, dt + 1):
                    if (d, n) not in have:
                        missing_tracks.append(f"{d}.{n}")
                        if len(missing_tracks) >= 60:
                            break
                if len(missing_tracks) >= 60:
                    break
        out["missing_tracks"] = missing_tracks[:60]
        return out

    def album_art_path(self, cfg: Any, album_id: int) -> Path | None:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            cols = [
                "COALESCE(embed_art_path, '') AS embed_art_path",
                f"{schema.album_library_id('a')} AS library_id",
            ]
            if "folder_ids" in schema.album_cols:
                cols.append("folder_ids")
            row = conn.execute(
                f"SELECT {', '.join(cols)} FROM album a"
                f" WHERE a.rowid = ? AND {schema.album_live('a')}",
                (int(album_id),),
            ).fetchone()
            if not row:
                return None
            return find_album_art_file(cfg, conn, schema, row, lib_paths)
        finally:
            conn.close()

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
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            sql, args = _artist_clauses(
                schema,
                q=q,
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
            total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
            order = _ARTIST_SORTS.get(sort, _ARTIST_SORTS["name"])
            rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM ({sql}) ORDER BY {order} LIMIT ? OFFSET ?",
                    [*args, limit, offset],
                )
            ]
        finally:
            conn.close()
        for r in rows:
            r["lossless_share"] = round(r["lossless_share"] or 0, 3)
            r["hours"] = round((r.pop("length", 0) or 0) / 3600, 1)
        return {"total": total, "artists": rows}

    def artist_names(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            sql, args = _artist_clauses(schema, **kw)
            total = conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
            rows = conn.execute(
                f"SELECT name, albums, tracks FROM ({sql}) ORDER BY name COLLATE NOCASE LIMIT ?",
                [*args, cap],
            ).fetchall()
        finally:
            conn.close()
        return {
            "total": total,
            "capped": total > cap,
            "artists": [
                {"name": r[0], "albums": r[1], "tracks": r[2]} for r in rows
            ],
        }

    def artist_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        key = _ARTIST_GROUP_KEYS.get(by)
        if not key:
            return {"by": by, "groups": [], "error": "unknown group key"}
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            sql, args = _artist_clauses(schema, **kw)
            rows = conn.execute(
                f"SELECT {key} AS k, COUNT(*) AS artists, SUM(albums) AS albums,"
                f" SUM(tracks) AS tracks, ROUND(AVG(lossless_share), 3), SUM(length)"
                f" FROM ({sql}) GROUP BY k ORDER BY artists DESC, k LIMIT ?",
                [*args, limit],
            ).fetchall()
        finally:
            conn.close()
        return {
            "by": by,
            "groups": [
                {
                    "key": str(r[0]),
                    "artists": r[1],
                    "albums": r[2] or 0,
                    "tracks": r[3] or 0,
                    "lossless_share": r[4] or 0,
                    "hours": round((r[5] or 0) / 3600, 1),
                }
                for r in rows
            ],
        }

    def artist(self, cfg: Any, name: str) -> dict[str, Any] | None:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            rows = [
                dict(r)
                for r in conn.execute(
                    _album_select(schema, extra_mf_where="mf.album_artist = ?")
                    + f" WHERE a.album_artist = ? AND {schema.album_live('a')}"
                    + " GROUP BY a.rowid ORDER BY year, album COLLATE NOCASE",
                    (name, name),
                )
            ]
            if not rows:
                return None
            gn = schema.mf_genre("mf")
            genres_list = [
                r[0]
                for r in conn.execute(
                    f"SELECT {gn} AS g FROM media_file mf"
                    f" WHERE mf.album_artist = ? AND {schema.mf_live('mf')} AND {gn} != ''"
                    f" GROUP BY g ORDER BY COUNT(*) DESC LIMIT 6",
                    (name,),
                )
            ]
            tracks_cnt, hours = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(mf.duration), 0) / 3600.0"
                f" FROM media_file mf"
                f" WHERE mf.album_artist = ? AND {schema.mf_live('mf')}",
                (name,),
            ).fetchone()
        finally:
            conn.close()
        for r in rows:
            r["coverage"] = round(r["coverage"] or 0, 3)
            r["lossless_share"] = round(r["lossless_share"] or 0, 3)
        return {
            "name": name,
            "albums": rows,
            "genres": genres_list,
            "tracks": tracks_cnt,
            "hours": round(hours, 1),
            "mbid": next(
                (r["mb_albumartistid"] for r in rows if r.get("mb_albumartistid")),
                "",
            ),
        }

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
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            wsql, args = _track_clauses(
                schema,
                q=q,
                fmt=fmt,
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
            join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
            ll = schema.mf_lossless("mf")
            order = _TRACK_SORTS.get(sort, _TRACK_SORTS["added"])
            conn.execute("BEGIN")
            total = conn.execute("SELECT COUNT(*)" + join + wsql, args).fetchone()[0]
            rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT mf.rowid AS id, mf.artist, mf.album_artist AS albumartist,"
                    f" mf.title, COALESCE(a.name, mf.album) AS album,"
                    f" a.rowid AS album_id,"
                    f" COALESCE(NULLIF({schema.album_year('a')}, 0), mf.year, 0) AS year,"
                    f" {schema.mf_genre('mf')} AS genre,"
                    f" {schema.mf_format('mf')} AS format,"
                    f" COALESCE(mf.bit_rate, 0) AS kbps,"
                    f" {schema.mf_bitdepth('mf')} AS bitdepth,"
                    f" {schema.mf_samplerate('mf')} AS samplerate,"
                    f" CAST(COALESCE(mf.duration, 0) AS INT) AS secs,"
                    f" {schema.mf_bpm('mf')} AS bpm,"
                    f" mf.track_number AS track, mf.disc_number AS disc,"
                    f" {schema.album_rgid('a')} AS rgid,"
                    f" {schema.mf_added_ts('mf')} AS added,"
                    f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
                    f" COALESCE(a.compilation, mf.compilation, 0) AS comp,"
                    f" CASE WHEN {ll} THEN 1 ELSE 0 END AS lossless"
                    + join
                    + wsql
                    + f" ORDER BY {order} LIMIT ? OFFSET ?",
                    [*args, limit, offset],
                )
            ]
        finally:
            conn.close()
        return {"total": total, "tracks": rows}

    def track_ids(self, cfg: Any, cap: int = 5000, **kw: Any) -> dict[str, Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            wsql, args = _track_clauses(schema, **kw)
            join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
            total = conn.execute("SELECT COUNT(*)" + join + wsql, args).fetchone()[0]
            rows = conn.execute(
                "SELECT mf.rowid, mf.artist, mf.title" + join + wsql + " LIMIT ?",
                [*args, cap],
            ).fetchall()
        finally:
            conn.close()
        return {
            "total": total,
            "capped": total > cap,
            "tracks": [{"id": r[0], "artist": r[1], "title": r[2]} for r in rows],
        }

    def track_groups(
        self, cfg: Any, by: str = "genre", limit: int = 400, **kw: Any
    ) -> dict[str, Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            ll = schema.mf_lossless("mf")
            yr = f"COALESCE(NULLIF({schema.album_year('a')}, 0), mf.year, 0)"
            group_keys = {
                "genre": f"COALESCE(NULLIF({schema.mf_genre('mf')}, ''), '(no genre)')",
                "format": f"COALESCE(NULLIF({schema.mf_format('mf')}, ''), '?')",
                "decade": f"CASE WHEN {yr} > 0 THEN ({yr}/10)*10 ELSE 0 END",
                "year": yr,
                "kbps": (
                    f"CASE WHEN {ll} THEN 'lossless'"
                    f" WHEN COALESCE(mf.bit_rate, 0) >= 320 THEN '320k'"
                    f" WHEN COALESCE(mf.bit_rate, 0) >= 256 THEN '256k'"
                    f" WHEN COALESCE(mf.bit_rate, 0) >= 192 THEN '192k'"
                    f" WHEN COALESCE(mf.bit_rate, 0) >= 128 THEN '128k' ELSE '<128k' END"
                ),
                "artist": "mf.album_artist",
                "album": "COALESCE(a.name, mf.album)",
            }
            key = group_keys.get(by)
            if not key:
                return {"by": by, "groups": [], "error": "unknown group key"}
            wsql, args = _track_clauses(schema, **kw)
            join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
            rows = conn.execute(
                f"SELECT {key} AS k, COUNT(*) AS tracks,"
                f" COUNT(DISTINCT a.rowid) AS albums,"
                f" COUNT(DISTINCT mf.album_artist) AS artists, SUM(mf.duration) AS length,"
                f" ROUND(AVG(CASE WHEN {ll} THEN 1.0 ELSE 0.0 END), 3)"
                + join
                + wsql
                + " GROUP BY k ORDER BY tracks DESC, k LIMIT ?",
                [*args, limit],
            ).fetchall()
        finally:
            conn.close()
        return {
            "by": by,
            "groups": [
                {
                    "key": str(r[0]),
                    "tracks": r[1],
                    "albums": r[2],
                    "artists": r[3],
                    "hours": round((r[4] or 0) / 3600, 1),
                    "lossless_share": r[5] or 0,
                }
                for r in rows
            ],
        }

    def track(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            row = conn.execute(
                f"SELECT mf.rowid AS id, a.rowid AS album_id,"
                f" mf.artist, mf.album_artist AS albumartist,"
                f" COALESCE(a.name, mf.album) AS album, mf.title,"
                f" mf.disc_number AS disc, mf.track_number AS track,"
                f" {schema.mf_tracktotal('mf')} AS tracktotal,"
                f" {schema.mf_disctotal('mf')} AS disctotal,"
                f" COALESCE(mf.year, 0) AS year,"
                f" {schema.mf_genre('mf')} AS genre,"
                f" {schema.mf_format('mf')} AS format,"
                f" COALESCE(mf.bit_rate, 0) * 1000 AS bitrate,"
                f" {schema.mf_bitdepth('mf')} AS bitdepth,"
                f" {schema.mf_samplerate('mf')} AS samplerate,"
                f" {schema.mf_channels('mf')} AS channels,"
                f" mf.duration AS length,"
                f" {schema.mf_bpm('mf')} AS bpm,"
                f" {schema.mf_key('mf')} AS initial_key,"
                f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
                f" {schema.mf_mb_albumid('mf')} AS mb_albumid,"
                f" '' AS acoustid_id,"
                f" {schema.mf_comment('mf')} AS comments,"
                f" {schema.mf_added_ts('mf')} AS added,"
                f" {schema.mf_mtime_ts('mf')} AS mtime,"
                f" mf.path AS _raw_path,"
                f" {schema.mf_library_id('mf')} AS _lib_id,"
                + ("mf.lyrics AS _raw_lyrics" if "lyrics" in schema.mf_cols else "'' AS _raw_lyrics")
                + " FROM media_file mf"
                + f" LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
                + f" WHERE mf.rowid = ? AND {schema.mf_live('mf')}",
                (int(item_id),),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        d = dict(row)
        raw_p = d.pop("_raw_path", "")
        lp = lib_paths.get(int(d.pop("_lib_id", 0) or 0), "")
        raw_lyrics = d.pop("_raw_lyrics", "")
        d["path"] = resolve_media_path(cfg, raw_p, lp)
        hp = host_path(cfg, raw_p, lp)
        d["exists"] = bool(hp and hp.is_file())
        d["lyrics"] = parse_lyrics_text(raw_lyrics)[:4000]
        return d

    def genres(self, cfg: Any, limit: int = 200) -> list[dict[str, Any]]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            gn = schema.mf_genre("mf")
            return [
                {"genre": r[0], "items": r[1], "albums": r[2]}
                for r in conn.execute(
                    f"SELECT {gn} AS g, COUNT(*), COUNT(DISTINCT mf.album_id)"
                    f" FROM media_file mf"
                    f" WHERE {schema.mf_live('mf')} AND {gn} != ''"
                    f" GROUP BY g ORDER BY COUNT(*) DESC LIMIT ?",
                    (limit,),
                )
            ]
        finally:
            conn.close()

    def albumtypes(self, cfg: Any) -> list[dict[str, Any]]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            at = schema.album_type("a")
            return [
                {"type": r[0] or "", "count": r[1]}
                for r in conn.execute(
                    f"SELECT {at} AS t, COUNT(*) FROM album a"
                    f" WHERE {schema.album_live('a')}"
                    f" GROUP BY t ORDER BY COUNT(*) DESC"
                )
            ]
        finally:
            conn.close()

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
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            dup_key = _dup_key_expr(schema)
            ll = schema.mf_lossless("mf")
            join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
            where: list[str] = [schema.mf_live("mf")]
            args: list[Any] = []
            if q:
                pat = f"%{escape_like(q)}%"
                where.append(
                    "(mf.artist LIKE ? ESCAPE '\\' OR mf.title LIKE ? ESCAPE '\\'"
                    " OR COALESCE(a.name, mf.album) LIKE ? ESCAPE '\\')"
                )
                args.extend([pat, pat, pat])
            wsql = " WHERE " + " AND ".join(where)
            hav = {
                "cross_album": " AND COUNT(DISTINCT mf.album_id) > 1",
                "same_album": " AND COUNT(DISTINCT mf.album_id) = 1",
            }.get(scope, "")
            order = {
                "waste": "waste DESC",
                "count": "n DESC, artist",
                "artist": "artist COLLATE NOCASE, title",
            }.get(sort, "waste DESC")
            size_expr = "COALESCE(NULLIF(mf.size, 0), mf.duration * COALESCE(mf.bit_rate, 0) * 125)"
            grp = (
                f"SELECT {dup_key} AS k, COUNT(*) AS n, MIN(mf.artist) AS artist,"
                f" MIN(mf.title) AS title,"
                f" SUM({size_expr}) - MAX({size_expr}) AS waste,"
                f" COUNT(DISTINCT mf.album_id) AS albums"
                + join
                + wsql
                + f" GROUP BY k HAVING COUNT(*) > 1{hav}"
            )
            conn.execute("BEGIN")
            total, extra_tracks = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(n - 1), 0) FROM ({grp})", args
            ).fetchone()
            keys = conn.execute(
                f"SELECT k, n, waste FROM ({grp}) ORDER BY {order} LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
            by_key: dict[str, list[dict[str, Any]]] = {k: [] for k, _, _ in keys}
            if keys:
                key_list = [k for k, _, _ in keys]
                k_clause, k_args = _chunked_in(dup_key, key_list, negate=False)
                for r in conn.execute(
                    f"SELECT {dup_key} AS k, mf.rowid AS id, mf.artist,"
                    f" mf.album_artist AS albumartist, mf.title,"
                    f" COALESCE(a.name, mf.album) AS album, a.rowid AS album_id,"
                    f" COALESCE(NULLIF({schema.album_year('a')}, 0), mf.year, 0) AS year,"
                    f" {schema.album_type('a')} AS albumtype,"
                    f" COALESCE(a.compilation, mf.compilation, 0) AS comp,"
                    f" {schema.mf_format('mf')} AS format,"
                    f" COALESCE(mf.bit_rate, 0) AS kbps,"
                    f" {schema.mf_bitdepth('mf')} AS bitdepth,"
                    f" {schema.mf_samplerate('mf')} AS samplerate,"
                    f" CAST(COALESCE(mf.duration, 0) AS INT) AS secs,"
                    f" mf.track_number AS track, mf.disc_number AS disc,"
                    f" {schema.mf_added_ts('mf')} AS added,"
                    f" mf.path AS _raw_path, {schema.mf_library_id('mf')} AS _lib_id,"
                    f" {schema.mf_mb_trackid('mf')} AS mb_trackid,"
                    f" CASE WHEN {ll} THEN 1 ELSE 0 END AS lossless"
                    + join
                    + f" WHERE {k_clause} AND {' AND '.join(where)}",
                    k_args + args,
                ):
                    d = dict(r)
                    raw_p = d.pop("_raw_path", "")
                    lp = lib_paths.get(int(d.pop("_lib_id", 0) or 0), "")
                    d["path"] = resolve_media_path(cfg, raw_p, lp)
                    by_key[d.pop("k")].append(d)
            groups = []
            for k, _n, waste in keys:
                rows = sorted(
                    by_key.get(k, []),
                    key=lambda r: (
                        -r["lossless"],
                        -(r["bitdepth"] or 0),
                        -(r["samplerate"] or 0),
                        -(r["kbps"] or 0),
                        r["added"] or 0,
                    ),
                )
                groups.append(
                    {
                        "key": k,
                        "count": len(rows),
                        "waste_bytes": int(waste or 0),
                        "by": "mbid" if k.startswith("mb:") else "tags",
                        "suggest_keep": rows[0]["id"] if rows else None,
                        "tracks": rows,
                    }
                )
        finally:
            conn.close()
        return {
            "total": total,
            "extra_tracks": int(extra_tracks or 0),
            "groups": groups,
            "offset": offset,
            "limit": limit,
        }

    def junk(self, cfg: Any) -> dict[str, Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            subq = schema.album_totals_subquery()
            ll = schema.mf_lossless("mf")
            a_live = schema.album_live("a")
            mf_live = schema.mf_live("mf")
            mb_t = schema.mf_mb_trackid("mf")
            mb_a = schema.album_mbid("a")
            has_art = schema.album_has_art("a")
            yr = schema.album_year("a")
            gn = schema.album_genre("a")
            amb = schema.album_artist_mbid("a")

            t_row = conn.execute(
                f"WITH album_counts AS ("
                f"  SELECT album_id, COUNT(*) AS cnt FROM media_file mf"
                f"  WHERE album_id IS NOT NULL AND album_id != '' AND {mf_live}"
                f"  GROUP BY album_id"
                f")"
                f" SELECT"
                f"  COALESCE(SUM(CASE WHEN mf.duration > 0 AND mf.duration < 45 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN NOT ({ll}) AND COALESCE(mf.bit_rate, 0) > 0 AND mf.bit_rate < 128 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN mf.title = '' OR mf.artist = ''"
                f"    OR LOWER(mf.title) IN ('unknown','untitled','track')"
                f"    OR LOWER(mf.artist) IN ('unknown','unknown artist','various artists','va') THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN {mb_t} = '' THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN COALESCE(a.compilation, 0) = 1 AND ac.cnt = 1 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN a.rowid IS NULL THEN 1 ELSE 0 END), 0)"
                f" FROM media_file mf"
                f" LEFT JOIN album a ON mf.album_id = a.id AND {a_live}"
                f" LEFT JOIN album_counts ac ON ac.album_id = a.id"
                f" WHERE {mf_live}"
            ).fetchone()
            t = {
                "short": t_row[0],
                "lowbit": t_row[1],
                "untitled": t_row[2],
                "nombid": t_row[3],
                "lone_va": t_row[4],
                "noalbum": t_row[5],
                "nofingerprint": 0,
            }

            al_row = conn.execute(
                f"SELECT"
                f"  COALESCE(SUM(CASE WHEN tracks = 1 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN tracks = 0 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN nombid = 1 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN noart = 1 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN tracks < expected_tracks THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN noyear = 1 THEN 1 ELSE 0 END), 0),"
                f"  COALESCE(SUM(CASE WHEN nogenre = 1 THEN 1 ELSE 0 END), 0)"
                f" FROM ("
                f"  SELECT a.rowid,"
                f"         COUNT(mf.rowid) AS tracks,"
                f"         COALESCE(MAX(_at.expected_tracks), 0) AS expected_tracks,"
                f"         CASE WHEN {mb_a} = '' THEN 1 ELSE 0 END AS nombid,"
                f"         CASE WHEN ({has_art}) = 0 THEN 1 ELSE 0 END AS noart,"
                f"         CASE WHEN {yr} = 0 THEN 1 ELSE 0 END AS noyear,"
                f"         CASE WHEN {gn} = '' THEN 1 ELSE 0 END AS nogenre"
                f"  FROM album a"
                f"  LEFT JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
                f"  {subq}"
                f"  WHERE {a_live}"
                f"  GROUP BY a.rowid"
                f" )"
            ).fetchone()
            al = {
                "onetrack": al_row[0],
                "empty": al_row[1],
                "nombid": al_row[2],
                "noart": al_row[3],
                "incomplete": al_row[4],
                "noyear": al_row[5],
                "nogenre": al_row[6],
            }

            dup_key = _dup_key_expr(schema)
            dup_groups, dup_extra = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(n - 1), 0) FROM"
                f" (SELECT {dup_key} AS k, COUNT(*) AS n"
                f"  FROM media_file mf WHERE {mf_live}"
                f"  GROUP BY k HAVING COUNT(*) > 1)"
            ).fetchone()

            one_track_artists = conn.execute(
                f"SELECT COUNT(*) FROM ("
                f"  SELECT a.album_artist FROM album a"
                f"  JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
                f"  WHERE {a_live} AND a.album_artist != ''"
                f"  GROUP BY a.album_artist HAVING COUNT(mf.rowid) = 1"
                f")"
            ).fetchone()[0]
            no_artist_id = conn.execute(
                f"SELECT COUNT(DISTINCT a.album_artist) FROM album a"
                f" WHERE {a_live} AND a.album_artist != '' AND {amb} = ''"
            ).fetchone()[0]
            ar = {"one_track": one_track_artists, "noartistid": no_artist_id}
        finally:
            conn.close()

        return {
            "tracks": t,
            "albums": al,
            "artists": ar,
            "duplicates": {"groups": dup_groups, "extra_tracks": int(dup_extra or 0)},
        }

    # --- Stats & seeding ---------------------------------------------------
    def overview(self, cfg: Any) -> dict[str, Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            subq = schema.album_totals_subquery()
            ll = schema.mf_lossless("mf")
            a_live = schema.album_live("a")
            mf_live = schema.mf_live("mf")
            mf_ad = schema.mf_added_ts("mf")
            has_art = schema.album_has_art("a")
            mb_a = schema.album_mbid("a")
            yr = schema.album_year("a")
            mf_fmt = schema.mf_format("mf")
            mf_gn = schema.mf_genre("mf")

            now = int(time.time())
            c24, c7, c30 = now - 86_400, now - 604_800, now - 2_592_000

            size_expr = "COALESCE(NULLIF(mf.size, 0), mf.duration * COALESCE(mf.bit_rate, 0) * 125, 0)"
            items, lossless, hours, est_bytes, a24, a7, a30 = conn.execute(
                f"SELECT COUNT(*),"
                f" COALESCE(SUM(CASE WHEN {ll} THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(mf.duration), 0) / 3600.0,"
                f" COALESCE(SUM({size_expr}), 0),"
                f" COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0)"
                f" FROM media_file mf WHERE {mf_live}",
                (c24, c7, c30),
            ).fetchone()

            albums_n, artists_n, noart, no_mbid = conn.execute(
                f"SELECT COUNT(*),"
                f" COUNT(DISTINCT a.album_artist),"
                f" COALESCE(SUM(CASE WHEN ({has_art}) = 0 THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(CASE WHEN {mb_a} = '' THEN 1 ELSE 0 END), 0)"
                f" FROM album a WHERE {a_live}"
            ).fetchone()

            incomplete, lossy_albums = conn.execute(
                f"SELECT"
                f" COALESCE(SUM(CASE WHEN cnt < expected_tracks THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(CASE WHEN ll = 0 THEN 1 ELSE 0 END), 0)"
                f" FROM ("
                f"   SELECT a.rowid,"
                f"          COUNT(mf.rowid) AS cnt,"
                f"          COALESCE(MAX(_at.expected_tracks), 0) AS expected_tracks,"
                f"          SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) AS ll"
                f"   FROM album a"
                f"   JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
                f"   {subq}"
                f"   WHERE {a_live}"
                f"   GROUP BY a.rowid"
                f" )"
            ).fetchone()

            formats = [
                {"format": (r[0] or "?").upper(), "count": r[1]}
                for r in conn.execute(
                    f"SELECT {mf_fmt} AS f, COUNT(*) FROM media_file mf"
                    f" WHERE {mf_live} GROUP BY f ORDER BY COUNT(*) DESC LIMIT 12"
                )
            ]
            added = {"24h": a24, "7d": a7, "30d": a30}
            timeline = [
                {"day": r[0], "count": r[1]}
                for r in conn.execute(
                    f"SELECT date({mf_ad}, 'unixepoch', 'localtime') AS d, COUNT(*)"
                    f" FROM media_file mf WHERE {mf_live} AND {mf_ad} > ?"
                    f" GROUP BY d ORDER BY d",
                    (c30,),
                )
            ]
            genres_list = [
                {"genre": r[0], "count": r[1]}
                for r in conn.execute(
                    f"SELECT {mf_gn} AS g, COUNT(*) FROM media_file mf"
                    f" WHERE {mf_live} AND {mf_gn} != ''"
                    f" GROUP BY g ORDER BY COUNT(*) DESC LIMIT 15"
                )
            ]
            decades = [
                {"decade": r[0], "count": r[1]}
                for r in conn.execute(
                    f"SELECT ({yr} / 10) * 10 AS dec, COUNT(*) FROM album a"
                    f" WHERE {a_live} AND {yr} > 1900 GROUP BY dec ORDER BY dec"
                )
            ]
            recent = [
                dict(r)
                for r in conn.execute(
                    f"SELECT a.rowid AS id, a.album_artist AS artist, a.name AS album,"
                    f" {yr} AS year, COUNT(mf.rowid) AS tracks,"
                    f" MAX({mf_ad}) AS added_ts"
                    f" FROM album a"
                    f" JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
                    f" WHERE {a_live}"
                    f" GROUP BY a.rowid ORDER BY added_ts DESC LIMIT 12"
                )
            ]
        finally:
            conn.close()

        return {
            "items": items,
            "albums": albums_n,
            "artists": artists_n,
            "lossless": lossless,
            "lossless_pct": round(100.0 * lossless / items, 1) if items else 0,
            "hours": round(hours, 1),
            "est_bytes": int(est_bytes),
            "formats": formats,
            "added": added,
            "timeline": timeline,
            "incomplete_albums": incomplete,
            "no_art_albums": noart,
            "lossy_albums": lossy_albums,
            "no_mbid_albums": no_mbid,
            "genres": genres_list,
            "decades": decades,
            "recent": recent,
        }

    def pulse_counts(self, cfg: Any) -> dict[str, Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            ll = schema.mf_lossless("mf")
            mf_ad = schema.mf_added_ts("mf")
            conn.execute("BEGIN")
            now = int(time.time())
            albums_n = conn.execute(
                f"SELECT COUNT(*) FROM album a WHERE {schema.album_live('a')}"
            ).fetchone()[0]
            items_n, lossless_n, a24, a7 = conn.execute(
                f"SELECT COUNT(*),"
                f"       COALESCE(SUM(CASE WHEN {ll} THEN 1 ELSE 0 END), 0),"
                f"       COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0),"
                f"       COALESCE(SUM(CASE WHEN {mf_ad} > ? THEN 1 ELSE 0 END), 0)"
                f" FROM media_file mf WHERE {schema.mf_live('mf')}",
                (now - 86_400, now - 604_800),
            ).fetchone()
            return {
                "albums": int(albums_n or 0),
                "items": int(items_n or 0),
                "lossless_pct": round(100.0 * (lossless_n or 0) / items_n, 1) if items_n else 0.0,
                "added_24h": int(a24 or 0),
                "added_7d": int(a7 or 0),
            }
        finally:
            conn.close()

    def gap_rows(
        self,
        cfg: Any,
        *,
        coverage: float | None = None,
        min_missing: int = 2,
        min_expected: int = 4,
        max_expected: int = 40,
    ) -> list[tuple[int, str, str, int, int, int]]:
        cov = cfg.owned_coverage if coverage is None else float(coverage)
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            subq = schema.album_totals_subquery()
            yr = schema.album_year("a")
            rows = conn.execute(
                f"SELECT a.rowid AS id, a.album_artist, a.name, {yr} AS year,"
                f"       COUNT(mf.rowid) AS have,"
                f"       COALESCE(MAX(_at.expected_tracks), 0) AS expected"
                f" FROM album a"
                f" JOIN media_file mf ON mf.album_id = a.id AND {schema.mf_live('mf')}"
                f" {subq}"
                f" WHERE {schema.album_live('a')}"
                f"   AND a.album_artist NOT IN ('', 'Various Artists')"
                f"   AND LOWER(a.album_artist) != 'various artists'"
                f"   AND a.name != ''"
                f" GROUP BY a.rowid"
                f" HAVING expected BETWEEN ? AND ?"
                f"    AND have * 1.0 / expected < ?"
                f"    AND expected - have >= ?"
                f" ORDER BY have * 1.0 / expected, a.rowid",
                (min_expected, max_expected, cov, min_missing),
            ).fetchall()
            return [
                (
                    int(r["id"]),
                    str(r["album_artist"]),
                    str(r["name"]),
                    int(r["year"] or 0),
                    int(r["have"]),
                    int(r["expected"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def lossy_rows(
        self,
        cfg: Any,
        *,
        min_tracks: int = 4,
    ) -> list[tuple[int, str, str, int, int]]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            ll = schema.mf_lossless("mf")
            yr = schema.album_year("a")
            rows = conn.execute(
                f"SELECT a.rowid AS id, a.album_artist, a.name, {yr} AS year,"
                f"       COUNT(mf.rowid) AS n"
                f" FROM album a"
                f" JOIN media_file mf ON mf.album_id = a.id AND {schema.mf_live('mf')}"
                f" WHERE {schema.album_live('a')}"
                f"   AND a.album_artist NOT IN ('', 'Various Artists')"
                f"   AND LOWER(a.album_artist) != 'various artists'"
                f"   AND a.name != ''"
                f" GROUP BY a.rowid"
                f" HAVING n >= ?"
                f"    AND SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = 0"
                f" ORDER BY n DESC, a.rowid",
                (min_tracks,),
            ).fetchall()
            return [
                (
                    int(r["id"]),
                    str(r["album_artist"]),
                    str(r["name"]),
                    int(r["year"] or 0),
                    int(r["n"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    # --- Operational reads -------------------------------------------------
    def album_item_paths(self, cfg: Any, album_id: int) -> list[Any]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            rows = conn.execute(
                f"SELECT mf.path, {schema.mf_library_id('mf')}"
                f" FROM media_file mf"
                f" JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
                f" WHERE a.rowid = ? AND {schema.mf_live('mf')}",
                (int(album_id),),
            ).fetchall()
            return [
                resolve_media_path(cfg, r[0], lib_paths.get(int(r[1] or 0), ""))
                for r in rows
            ]
        finally:
            conn.close()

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
        del item_columns, album_columns
        conn = connect(cfg)
        counts_by_aid: dict[int, int] = {}
        items: dict[int, dict[str, Any]] = {}
        albums_map: dict[int, dict[str, Any]] = {}
        try:
            schema = NavidromeSchema.detect(conn)
            a_live = schema.album_live("a")
            mf_live = schema.mf_live("mf")
            album_cols = (
                f"a.rowid AS id, a.album_artist AS albumartist, a.name AS album,"
                f" {schema.album_year('a')} AS year,"
                f" {schema.album_rgid('a')} AS rgid,"
                f" {schema.album_has_art('a')} AS has_art"
            )
            item_cols = (
                f"mf.rowid AS id, a.rowid AS album_id, mf.album_artist AS albumartist,"
                f" mf.artist, COALESCE(a.name, mf.album) AS album, mf.title,"
                f" mf.duration AS length, COALESCE(mf.bit_rate, 0) * 1000 AS bitrate,"
                f" {schema.mf_format('mf')} AS format"
            )
            item_join = f" FROM media_file mf LEFT JOIN album a ON mf.album_id = a.id AND {a_live}"

            for artist_chunk in chunked(artists_list, 400):
                qm = ",".join("?" * len(artist_chunk))
                for r in conn.execute(
                    f"SELECT {album_cols} FROM album a WHERE {a_live} AND a.album_artist IN ({qm})",
                    artist_chunk,
                ):
                    albums_map[r["id"]] = dict(r)
                for r in conn.execute(
                    f"SELECT {item_cols}{item_join} WHERE {mf_live} AND mf.album_artist IN ({qm})",
                    artist_chunk,
                ):
                    items[r["id"]] = dict(r)
            for aid_chunk in chunked(album_ids_list, 400):
                qm = ",".join("?" * len(aid_chunk))
                for r in conn.execute(
                    f"SELECT {album_cols} FROM album a WHERE {a_live} AND a.rowid IN ({qm})",
                    aid_chunk,
                ):
                    albums_map[r["id"]] = dict(r)
                for r in conn.execute(
                    f"SELECT {item_cols}{item_join} WHERE {mf_live} AND a.rowid IN ({qm})",
                    aid_chunk,
                ):
                    items[r["id"]] = dict(r)
            for iid_chunk in chunked(item_ids_list, 400):
                qm = ",".join("?" * len(iid_chunk))
                for r in conn.execute(
                    f"SELECT {item_cols}{item_join} WHERE {mf_live} AND mf.rowid IN ({qm})",
                    iid_chunk,
                ):
                    items[r["id"]] = dict(r)

            touched = {r["album_id"] for r in items.values() if r["album_id"]}
            full = set(albums_map)
            partial: set[int] = set()
            need_counts = sorted(touched - full)
            for need_chunk in chunked(need_counts, 400):
                qm = ",".join("?" * len(need_chunk))
                for r in conn.execute(
                    f"SELECT a.rowid AS album_id, COUNT(mf.rowid) AS n"
                    f" FROM media_file mf"
                    f" JOIN album a ON mf.album_id = a.id AND {a_live}"
                    f" WHERE {mf_live} AND a.rowid IN ({qm})"
                    f" GROUP BY a.rowid",
                    need_chunk,
                ):
                    counts_by_aid[r["album_id"]] = int(r["n"])
            mine_by_aid = Counter(r["album_id"] for r in items.values() if r["album_id"])
            for aid in need_counts:
                total = counts_by_aid.get(aid, 0)
                mine = mine_by_aid.get(aid, 0)
                if total > 0 and mine >= total:
                    full.add(aid)
                else:
                    partial.add(aid)
            missing_album_meta = sorted((full | partial) - set(albums_map))
            for meta_chunk in chunked(missing_album_meta, 400):
                qm = ",".join("?" * len(meta_chunk))
                for r in conn.execute(
                    f"SELECT {album_cols} FROM album a WHERE {a_live} AND a.rowid IN ({qm})",
                    meta_chunk,
                ):
                    albums_map[r["id"]] = dict(r)
        finally:
            conn.close()
        return Targets(cast(Any, items), cast(Any, albums_map), full, partial, counts_by_aid)

    def iter_recovery_items(
        self,
        cfg: Any,
        batch_size: int = 2000,
        *,
        connect_fn: Any = None,
    ) -> Iterator[list[Any]]:
        del connect_fn  # Navidrome opens cfg.navidrome_db directly
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            cur = conn.execute(
                f"SELECT mf.rowid, mf.path, a.rowid, mf.artist, mf.album_artist,"
                f"       COALESCE(a.name, mf.album), mf.title,"
                f"       mf.track_number, mf.disc_number, COALESCE(mf.year, 0),"
                f"       {schema.mf_format('mf')}, COALESCE(mf.bit_rate, 0) * 1000,"
                f"       mf.duration, {schema.mf_added_ts('mf')},"
                f"       {schema.mf_mb_albumid('mf')}, {schema.mf_mb_trackid('mf')},"
                f"       {schema.mf_library_id('mf')}"
                f" FROM media_file mf"
                f" LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
                f" WHERE {schema.mf_live('mf')}"
            )
            while True:
                raw_batch = cur.fetchmany(batch_size)
                if not raw_batch:
                    break
                mapped_batch = [
                    (
                        r[0],
                        resolve_media_path(cfg, r[1], lib_paths.get(int(r[16] or 0), "")),
                        r[2],
                        r[3],
                        r[4],
                        r[5],
                        r[6],
                        r[7],
                        r[8],
                        r[9],
                        r[10],
                        r[11],
                        r[12],
                        r[13],
                        r[14],
                        r[15],
                    )
                    for r in raw_batch
                ]
                yield mapped_batch
        finally:
            conn.close()

    def recovery_items_by_ids(
        self,
        cfg: Any,
        item_ids: list[int],
        *,
        connect_fn: Any = None,
    ) -> tuple[list[Any], dict[int, int]]:
        del connect_fn
        wanted = sorted({int(i) for i in item_ids})
        if not wanted:
            return [], {}
        rows: list[Any] = []
        album_totals: dict[int, int] = {}
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            for chunk in chunked(wanted, 400):
                qm = ",".join("?" * len(chunk))
                for r in conn.execute(
                    f"SELECT mf.rowid, mf.path, a.rowid, mf.album_artist, mf.artist,"
                    f"       COALESCE(a.name, mf.album), mf.title, COALESCE(mf.year, 0),"
                    f"       mf.track_number, {schema.mf_library_id('mf')}"
                    f" FROM media_file mf"
                    f" LEFT JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
                    f" WHERE {schema.mf_live('mf')} AND mf.rowid IN ({qm})",
                    chunk,
                ).fetchall():
                    rows.append(
                        (
                            r[0],
                            resolve_media_path(cfg, r[1], lib_paths.get(int(r[9] or 0), "")),
                            r[2],
                            r[3],
                            r[4],
                            r[5],
                            r[6],
                            r[7],
                            r[8],
                        )
                    )
            aids = sorted({int(r[2]) for r in rows if r[2]})
            for chunk in chunked(aids, 400):
                qm = ",".join("?" * len(chunk))
                for ar in conn.execute(
                    f"SELECT a.rowid, COUNT(mf.rowid)"
                    f" FROM media_file mf"
                    f" JOIN album a ON mf.album_id = a.id AND {schema.album_live('a')}"
                    f" WHERE {schema.mf_live('mf')} AND a.rowid IN ({qm})"
                    f" GROUP BY a.rowid",
                    chunk,
                ).fetchall():
                    album_totals[int(ar[0])] = int(ar[1])
        finally:
            conn.close()
        return rows, album_totals

    def download_selection_rows(
        self,
        cfg: Any,
        *,
        item_ids: Sequence[int] = (),
        album_ids: Sequence[int] = (),
        artists_list: Sequence[str] = (),
        max_files: int = 20_000,
    ) -> list[dict[str, Any]]:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            a_live = schema.album_live("a")
            mf_live = schema.mf_live("mf")
            sql = (
                f"SELECT mf.rowid AS id, mf.path AS _raw_path, mf.title, mf.artist,"
                f" mf.album_artist AS albumartist, COALESCE(a.name, mf.album) AS album,"
                f" {schema.album_year('a')} AS year, mf.track_number AS track,"
                f" mf.disc_number AS disc, {schema.mf_disctotal('mf')} AS disctotal,"
                f" {schema.mf_format('mf')} AS format, a.rowid AS album_id,"
                f" {schema.mf_library_id('mf')} AS _lib_id"
                f" FROM media_file mf"
                f" LEFT JOIN album a ON a.id = mf.album_id AND {a_live}"
                f" WHERE {mf_live} AND %s"
            )
            art_cache: dict[int, str] = {}

            def _art_for(aid: int | None) -> str:
                if not aid:
                    return ""
                if aid not in art_cache:
                    cols = [
                        "COALESCE(embed_art_path, '') AS embed_art_path",
                        f"{schema.album_library_id('a')} AS library_id",
                    ]
                    if "folder_ids" in schema.album_cols:
                        cols.append("folder_ids")
                    arow = conn.execute(
                        f"SELECT {', '.join(cols)} FROM album a WHERE a.rowid = ? AND {a_live}",
                        (aid,),
                    ).fetchone()
                    p = find_album_art_file(cfg, conn, schema, arow, lib_paths) if arow else None
                    art_cache[aid] = str(p) if p is not None else ""
                return art_cache[aid]

            def _convert(rows: list[Any]) -> list[dict[str, Any]]:
                out_rows: list[dict[str, Any]] = []
                for r in rows:
                    d = dict(r)
                    raw_p = d.pop("_raw_path", "")
                    lp = lib_paths.get(int(d.pop("_lib_id", 0) or 0), "")
                    d["path"] = resolve_media_path(cfg, raw_p, lp)
                    d["artpath"] = _art_for(d.get("album_id"))
                    out_rows.append(d)
                return out_rows

            chunks: list[dict[str, Any]] = []
            ids = [int(x) for x in item_ids][:max_files]
            for part in chunked(ids, 400):
                chunks.extend(
                    _convert(
                        conn.execute(
                            sql % f"mf.rowid IN ({','.join('?' * len(part))})", part
                        ).fetchall()
                    )
                )
            aids = [int(x) for x in album_ids][:5000]
            for part in chunked(aids, 400):
                if len(chunks) > max_files + 1:
                    break
                chunks.extend(
                    _convert(
                        conn.execute(
                            sql % f"a.rowid IN ({','.join('?' * len(part))})", part
                        ).fetchall()
                    )
                )
            artist_names_clean = [a for a in dict.fromkeys(artists_list) if a][:500]
            for artist_part in chunked(artist_names_clean, 400):
                if len(chunks) > max_files + 1:
                    break
                chunks.extend(
                    _convert(
                        conn.execute(
                            sql % f"mf.album_artist IN ({','.join('?' * len(artist_part))})",
                            artist_part,
                        ).fetchall()
                    )
                )
            return chunks
        finally:
            conn.close()

    def track_file_row(self, cfg: Any, item_id: int) -> dict[str, Any] | None:
        conn = connect(cfg)
        try:
            schema = NavidromeSchema.detect(conn)
            lib_paths = library_path_map(conn, schema)
            r = conn.execute(
                f"SELECT mf.path, mf.title, mf.artist, mf.track_number AS track,"
                f" {schema.mf_library_id('mf')} AS _lib_id"
                f" FROM media_file mf"
                f" WHERE mf.rowid = ? AND {schema.mf_live('mf')}",
                (int(item_id),),
            ).fetchone()
            if not r:
                return None
            lp = lib_paths.get(int(r["_lib_id"] or 0), "")
            return {
                "path": resolve_media_path(cfg, r["path"], lp),
                "title": r["title"],
                "artist": r["artist"],
                "track": r["track"],
            }
        finally:
            conn.close()


__all__ = ["NavidromeLibraryBackend"]
