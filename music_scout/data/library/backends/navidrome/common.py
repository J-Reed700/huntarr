"""Shared SQL clause builders and sort/group tables for Navidrome backend queries.

Layer 2 — reuses ``music_scout.library_backends.sql_helpers`` and
``music_scout.library_backends.navidrome_common``.
"""
from __future__ import annotations

from typing import Any

from music_scout.data.library.backends.navidrome_common import NavidromeSchema
from music_scout.data.library.backends.sql_helpers import (
    AlbumSqlDialect,
    ArtistSqlDialect,
    TrackSqlDialect,
    build_album_clauses,
    build_artist_clauses,
    build_track_clauses,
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
    yr = schema.album_year("a")
    gn = schema.album_genre("a")
    lb = schema.album_label("a")
    at = schema.album_type("a")
    mb = schema.album_mbid("a")
    has_art = schema.album_has_art("a")
    dialect = AlbumSqlDialect(
        select_sql=album_select(schema),
        group_by_col="a.rowid",
        album_col="a.name",
        artist_col="a.album_artist",
        genre_expr=gn,
        genre_empty=f"({gn} = '')",
        label_expr=lb,
        label_empty=f"({lb} = '')",
        year_expr=yr,
        year_empty=f"({yr} = 0)",
        albumtype_expr=at,
        albumtype_empty=f"({at} = '')",
        added_expr=schema.album_added_ts("a"),
        item_id_col="mf.rowid",
        lossless_expr=schema.mf_lossless("mf"),
        fmt_expr=schema.mf_format("mf"),
        noart_expr=f"({has_art}) = 0",
        art_expr=f"({has_art}) = 1",
        hires_expr=f"(MAX({schema.mf_bitdepth('mf')}) > 16 OR MAX({schema.mf_samplerate('mf')}) > 48000)",
        nombid_expr=f"({mb} = '')",
        mbid_expr=f"({mb} != '')",
        comp_expr="COALESCE(a.compilation, 0) = 1",
        disctotal_expr=schema.mf_disctotal_agg("mf"),
        base_where=(schema.album_live("a"),),
        added_as_int=True,
    )
    return build_album_clauses(
        dialect,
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
        names_in=names_in,
        names_not_in=names_not_in,
    )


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
    subq = schema.album_totals_subquery()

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
    select_sql = (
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
    )
    dialect = ArtistSqlDialect(
        select_sql=select_sql,
        artist_col="a.album_artist",
        album_id_col="a.rowid",
        item_id_col="mf.rowid",
        lossless_expr=ll,
        added_expr=mf_ad,
        year_expr=yr,
        nombid_having=f"COUNT(DISTINCT CASE WHEN {mb} = '' THEN a.rowid END) > 0",
        genre_none_target="where",
        genre_none_expr=f"({gn} = '')",
        genre_eq_expr=f"{gn} = ?",
        noartistid_target="having",
        noartistid_expr=f"COALESCE(MAX(NULLIF({amb}, '')), '') = ''",
        incomplete_where=(
            f"a.album_artist IN ("
            f"  SELECT a.album_artist FROM album a"
            f"  JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
            f"  {subq}"
            f"  WHERE {a_live}"
            f"  GROUP BY a.rowid"
            f"  HAVING COUNT(mf.rowid) < COALESCE(MAX(_at.expected_tracks), 0)"
            f")"
        ),
        base_where=(a_live, "a.album_artist != ''"),
        added_as_int=True,
    )
    return build_artist_clauses(
        dialect,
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
    gn = schema.mf_genre("mf")
    ll = schema.mf_lossless("mf")
    yr = schema.album_year("a")
    bd = schema.mf_bitdepth("mf")
    sr = schema.mf_samplerate("mf")
    mb_t = schema.mf_mb_trackid("mf")
    has_lyrics = schema.mf_has_lyrics("mf")
    dialect = TrackSqlDialect(
        search_expr=(
            "(mf.title LIKE ? ESCAPE '\\' OR mf.artist LIKE ? ESCAPE '\\'"
            " OR COALESCE(a.name, mf.album) LIKE ? ESCAPE '\\')"
        ),
        genre_expr=gn,
        genre_empty=f"({gn} = '')",
        album_id_col="a.rowid",
        album_id_truthy_only=False,
        artist_expr="(mf.album_artist = ? OR mf.artist = ?)",
        year_expr=f"COALESCE(NULLIF({yr}, 0), mf.year, 0)",
        added_expr=schema.mf_added_ts("mf"),
        added_as_int=True,
        fmt_expr=schema.mf_format("mf"),
        lossless_expr=ll,
        fmt_special_lossless=False,
        bitrate_col="COALESCE(mf.bit_rate, 0)",
        bitrate_scale=1,
        base_where=(schema.mf_live("mf"),),
        filter_tokens={
            "lossy": f"NOT ({ll})",
            "lossless": f"({ll})",
            "hires": f"({bd} > 16 OR {sr} > 48000)",
            "short": "mf.duration > 0 AND mf.duration < 45",
            "lowbit": f"NOT ({ll}) AND COALESCE(mf.bit_rate, 0) > 0 AND mf.bit_rate < 128",
            "untitled": (
                "(mf.title = '' OR mf.artist = ''"
                " OR LOWER(mf.title) IN ('unknown','untitled','track')"
                " OR LOWER(mf.artist) IN ('unknown','unknown artist','various artists','va'))"
            ),
            "nombid": f"({mb_t} = '')",
            "noalbum": "a.rowid IS NULL",
            "lone_va": "COALESCE(a.compilation, 0) = 1 AND COALESCE(a.song_count, 0) = 1",
            "lyrics": f"({has_lyrics}) = 1",
            "nolyrics": f"({has_lyrics}) = 0",
        },
    )
    return build_track_clauses(
        dialect,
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


def dup_key_expr(schema: NavidromeSchema) -> str:
    mb_t = schema.mf_mb_trackid("mf")
    return (
        f"CASE WHEN {mb_t} != ''"
        f" THEN 'mb:' || {mb_t}"
        f" ELSE 'tag:' || LOWER(TRIM(mf.artist)) || '|' || LOWER(TRIM(mf.title))"
        f" || '|' || CAST(ROUND(mf.duration / 4.0) AS INT) END"
    )
