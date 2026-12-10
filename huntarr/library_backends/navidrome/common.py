"""Shared SQL clause builders and sort/group tables for Navidrome backend queries.

Layer 2 — reuses ``huntarr.library_backends.sql_helpers`` and
``huntarr.library_backends.navidrome_common``.
"""
from __future__ import annotations

import time
from typing import Any

from huntarr.library_backends.navidrome_common import NavidromeSchema
from huntarr.library_backends.sql_helpers import (
    ADDED_WINDOWS,
    chunked_in,
    letter_clause,
    like_pattern,
    split_filters,
    year_decade_clauses,
)

ALBUM_SORTS: dict[str, str] = {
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

ARTIST_SORTS: dict[str, str] = {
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

TRACK_SORTS: dict[str, str] = {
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

ALBUM_GROUP_KEYS: dict[str, str] = {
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

ARTIST_GROUP_KEYS: dict[str, str] = {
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


def album_select(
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


def album_clauses(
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
        pat = like_pattern(q)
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
    yr_where, yr_args = year_decade_clauses(
        yr, year=year, decade=decade, year_from=year_from, year_to=year_to
    )
    where.extend(yr_where)
    args.extend(yr_args)
    if albumtype:
        if albumtype == "__none__":
            where.append(f"({at} = '')")
        else:
            where.append(f"{at} = ?")
            args.append(albumtype)
    if letter:
        lc, largs = letter_clause("a.album_artist", letter)
        where.append(lc)
        args.extend(largs)
    if added in ADDED_WINDOWS:
        where.append(f"{ad} > ?")
        args.append(int(time.time() - ADDED_WINDOWS[added]))
    if names_in is not None:
        clause, cargs = chunked_in("a.album_artist", list(names_in), negate=False)
        where.append(clause)
        args.extend(cargs)
    if names_not_in:
        clause, cargs = chunked_in("a.album_artist", list(names_not_in), negate=True)
        where.append(clause)
        args.extend(cargs)

    for f in split_filters(filt):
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
        hargs.append(f",{like_pattern(fmt.upper())[1:-1]},".join(("%", "%")))
    if min_tracks is not None:
        having.append("COUNT(mf.rowid) >= ?")
        hargs.append(int(min_tracks))
    if max_tracks is not None:
        having.append("COUNT(mf.rowid) <= ?")
        hargs.append(int(max_tracks))

    sql = album_select(schema)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " GROUP BY a.rowid"
    if having:
        sql += " HAVING " + " AND ".join(having)
    return sql, args + hargs


def artist_clauses(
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
        args.append(like_pattern(q))
    if letter:
        lc, largs = letter_clause("a.album_artist", letter)
        where.append(lc)
        args.extend(largs)
    if genre:
        if genre == "__none__":
            where.append(f"({gn} = '')")
        else:
            where.append(f"{gn} = ?")
            args.append(genre)
    yr_where, yr_args = year_decade_clauses(yr, decade=decade)
    where.extend(yr_where)
    args.extend(yr_args)
    if added in ADDED_WINDOWS:
        having.append(f"MAX({mf_ad}) > ?")
        hargs.append(int(time.time() - ADDED_WINDOWS[added]))
    if names_in is not None:
        clause, cargs = chunked_in("a.album_artist", list(names_in), negate=False)
        where.append(clause)
        args.extend(cargs)
    if names_not_in:
        clause, cargs = chunked_in("a.album_artist", list(names_not_in), negate=True)
        where.append(clause)
        args.extend(cargs)

    for f in split_filters(filt):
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


def track_clauses(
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
        pat = like_pattern(q)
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
    eff_y = f"COALESCE(NULLIF({yr}, 0), mf.year, 0)"
    yr_where, yr_args = year_decade_clauses(eff_y, year=year, decade=decade)
    where.extend(yr_where)
    args.extend(yr_args)
    if added in ADDED_WINDOWS:
        where.append(f"{mf_ad} > ?")
        args.append(int(time.time() - ADDED_WINDOWS[added]))
    if min_kbps is not None:
        where.append("COALESCE(mf.bit_rate, 0) >= ?")
        args.append(int(min_kbps))
    if max_kbps is not None:
        where.append("COALESCE(mf.bit_rate, 0) <= ?")
        args.append(int(max_kbps))

    for f in split_filters(filt):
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


def dup_key_expr(schema: NavidromeSchema) -> str:
    mb_t = schema.mf_mb_trackid("mf")
    return (
        f"CASE WHEN {mb_t} != ''"
        f" THEN 'mb:' || {mb_t}"
        f" ELSE 'tag:' || LOWER(TRIM(mf.artist)) || '|' || LOWER(TRIM(mf.title))"
        f" || '|' || CAST(ROUND(mf.duration / 4.0) AS INT) END"
    )
