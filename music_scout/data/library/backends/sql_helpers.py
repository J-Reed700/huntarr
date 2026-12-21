"""Shared SQL query helpers for read-only beets and Navidrome backends.

Layer 2 — pure SQL string builders, dialect-parameterized clause builders,
and hygiene result-shaping helpers; depends only on ``music_scout.domain``.
"""
from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from music_scout.core.domain import chunked, escape_like

ADDED_WINDOWS: dict[str, int] = {
    "1d": 86_400,
    "7d": 7 * 86_400,
    "30d": 30 * 86_400,
    "90d": 90 * 86_400,
    "365d": 365 * 86_400,
}


def split_filters(filt: str) -> list[str]:
    """Split a comma-separated filter token string into stripped non-empty tokens."""
    return [f.strip() for f in (filt or "").split(",") if f.strip()]


def chunked_in(col: str, values: list[str], negate: bool = False) -> tuple[str, list[str]]:
    """Build a parameterized SQLite ``IN``/``NOT IN`` clause chunked under 999 params."""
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


def like_pattern(q: str) -> str:
    """Escape LIKE metacharacters and wrap *q* in ``%...%``."""
    return f"%{escape_like(q)}%"


def letter_clause(col: str, letter: str) -> tuple[str, list[Any]]:
    """Build an initial-letter WHERE clause supporting ``#`` for non-ASCII A-Z."""
    if letter == "#":
        return f"NOT (UPPER(SUBSTR({col},1,1)) BETWEEN 'A' AND 'Z')", []
    return f"UPPER(SUBSTR({col},1,1)) = ?", [letter.upper()[:1]]


def year_decade_clauses(
    yr_expr: str,
    *,
    year: int | None = None,
    decade: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
) -> tuple[list[str], list[Any]]:
    """Build common year/decade range predicates against *yr_expr*."""
    where: list[str] = []
    args: list[Any] = []
    if year:
        where.append(f"{yr_expr} = ?")
        args.append(int(year))
    if decade:
        where.append(f"{yr_expr} >= ? AND {yr_expr} < ?")
        args.extend([int(decade), int(decade) + 10])
    if year_from:
        where.append(f"{yr_expr} >= ?")
        args.append(int(year_from))
    if year_to:
        where.append(f"{yr_expr} <= ?")
        args.append(int(year_to))
    return where, args


def _append_nullable_eq(
    where: list[str],
    args: list[Any],
    value: str,
    col_expr: str,
    empty_expr: str,
) -> None:
    if not value:
        return
    if value == "__none__":
        where.append(empty_expr)
    else:
        where.append(f"{col_expr} = ?")
        args.append(value)


def _append_names_filter(
    where: list[str],
    args: list[Any],
    artist_col: str,
    names_in: list[str] | None,
    names_not_in: list[str] | None,
) -> None:
    if names_in is not None:
        clause, cargs = chunked_in(artist_col, list(names_in), negate=False)
        where.append(clause)
        args.extend(cargs)
    if names_not_in:
        clause, cargs = chunked_in(artist_col, list(names_not_in), negate=True)
        where.append(clause)
        args.extend(cargs)


def _cutoff(window_seconds: int, *, as_int: bool) -> int | float:
    ts = time.time() - window_seconds
    return int(ts) if as_int else ts


@dataclass(frozen=True)
class AlbumSqlDialect:
    """Backend-specific SQL expressions for ``build_album_clauses``."""

    select_sql: str
    group_by_col: str
    album_col: str
    artist_col: str
    genre_expr: str
    genre_empty: str
    label_expr: str
    label_empty: str
    year_expr: str
    year_empty: str
    albumtype_expr: str
    albumtype_empty: str
    added_expr: str
    item_id_col: str
    lossless_expr: str
    fmt_expr: str
    noart_expr: str
    art_expr: str
    hires_expr: str
    nombid_expr: str
    mbid_expr: str
    comp_expr: str
    disctotal_expr: str
    base_where: tuple[str, ...] = ()
    added_as_int: bool = False


def build_album_clauses(
    dialect: AlbumSqlDialect,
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
    """Build a parameterized album browse SQL query for *dialect*."""
    where: list[str] = list(dialect.base_where)
    having: list[str] = []
    args: list[Any] = []
    hargs: list[Any] = []

    if q:
        pat = like_pattern(q)
        where.append(f"({dialect.album_col} LIKE ? ESCAPE '\\' OR {dialect.artist_col} LIKE ? ESCAPE '\\')")
        args.extend([pat, pat])
    if artist:
        where.append(f"{dialect.artist_col} = ?")
        args.append(artist)
    _append_nullable_eq(where, args, genre, dialect.genre_expr, dialect.genre_empty)
    _append_nullable_eq(where, args, label, dialect.label_expr, dialect.label_empty)
    yr_where, yr_args = year_decade_clauses(
        dialect.year_expr, year=year, decade=decade, year_from=year_from, year_to=year_to
    )
    where.extend(yr_where)
    args.extend(yr_args)
    _append_nullable_eq(where, args, albumtype, dialect.albumtype_expr, dialect.albumtype_empty)
    if letter:
        lc, largs = letter_clause(dialect.artist_col, letter)
        where.append(lc)
        args.extend(largs)
    if added in ADDED_WINDOWS:
        where.append(f"{dialect.added_expr} > ?")
        args.append(_cutoff(ADDED_WINDOWS[added], as_int=dialect.added_as_int))
    _append_names_filter(where, args, dialect.artist_col, names_in, names_not_in)

    ic = dialect.item_id_col
    ll = dialect.lossless_expr
    where_tokens: dict[str, str] = {
        "noart": dialect.noart_expr,
        "art": dialect.art_expr,
        "nombid": dialect.nombid_expr,
        "mbid": dialect.mbid_expr,
        "comp": dialect.comp_expr,
        "nogenre": dialect.genre_empty,
        "noyear": dialect.year_empty,
    }
    having_tokens: dict[str, str] = {
        "incomplete": f"COUNT({ic}) < COALESCE(MAX(_at.expected_tracks), 0)",
        "complete": f"COUNT({ic}) > 0 AND COUNT({ic}) >= COALESCE(MAX(_at.expected_tracks), 0)",
        "lossy": f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = 0 AND COUNT({ic}) > 0",
        "lossless": f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = COUNT({ic}) AND COUNT({ic}) > 0",
        "mixed": f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) BETWEEN 1 AND COUNT({ic}) - 1",
        "hires": dialect.hires_expr,
        "singles": f"COUNT({ic}) = 1",
        "onetrack": f"COUNT({ic}) = 1",
        "empty": f"COUNT({ic}) = 0",
        "multidisc": f"{dialect.disctotal_expr} > 1",
    }

    for token in split_filters(filt):
        if token in where_tokens:
            where.append(where_tokens[token])
        elif token in having_tokens:
            having.append(having_tokens[token])
        elif token == "recent":
            where.append(f"{dialect.added_expr} > ?")
            args.append(_cutoff(7 * 86_400, as_int=dialect.added_as_int))

    if fmt:
        having.append(
            f"',' || COALESCE(GROUP_CONCAT(DISTINCT {dialect.fmt_expr}), '') || ','"
            " LIKE ? ESCAPE '\\'"
        )
        hargs.append(f"%,{escape_like(fmt.upper())},%")
    if min_tracks is not None:
        having.append(f"COUNT({ic}) >= ?")
        hargs.append(int(min_tracks))
    if max_tracks is not None:
        having.append(f"COUNT({ic}) <= ?")
        hargs.append(int(max_tracks))

    sql = dialect.select_sql
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" GROUP BY {dialect.group_by_col}"
    if having:
        sql += " HAVING " + " AND ".join(having)
    return sql, args + hargs


@dataclass(frozen=True)
class ArtistSqlDialect:
    """Backend-specific SQL expressions for ``build_artist_clauses``.

    Placeholder / format contracts:
    - ``genre_eq_expr``: must contain exactly 1 ``?`` placeholder bound to *genre*.
    - ``decade_in_subquery``: optional format string containing ``{cond}``,
      interpolated with the ``AND``-joined decade year predicates.
    """

    select_sql: str
    artist_col: str
    album_id_col: str
    item_id_col: str
    lossless_expr: str
    added_expr: str
    year_expr: str
    nombid_having: str
    genre_none_target: Literal["where", "having"]
    genre_none_expr: str
    genre_eq_expr: str  # 1 `?` placeholder bound to genre
    noartistid_target: Literal["where", "having"]
    noartistid_expr: str
    incomplete_where: str
    base_where: tuple[str, ...] = ()
    decade_in_subquery: str | None = None  # format template containing `{cond}`
    extra_having_tokens: Mapping[str, str] | None = None
    added_as_int: bool = False


def build_artist_clauses(
    dialect: ArtistSqlDialect,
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
    """Build a parameterized artist browse SQL query for *dialect*."""
    where: list[str] = list(dialect.base_where)
    having: list[str] = []
    args: list[Any] = []
    hargs: list[Any] = []

    if q:
        where.append(f"{dialect.artist_col} LIKE ? ESCAPE '\\'")
        args.append(like_pattern(q))
    if letter:
        lc, largs = letter_clause(dialect.artist_col, letter)
        where.append(lc)
        args.extend(largs)
    if genre:
        if genre == "__none__":
            (having if dialect.genre_none_target == "having" else where).append(
                dialect.genre_none_expr
            )
        else:
            where.append(dialect.genre_eq_expr)
            args.append(genre)
    if decade:
        yr_where, yr_args = year_decade_clauses(dialect.year_expr, decade=decade)
        if dialect.decade_in_subquery:
            where.append(dialect.decade_in_subquery.format(cond=" AND ".join(yr_where)))
        else:
            where.extend(yr_where)
        args.extend(yr_args)
    if added in ADDED_WINDOWS:
        having.append(f"MAX({dialect.added_expr}) > ?")
        hargs.append(_cutoff(ADDED_WINDOWS[added], as_int=dialect.added_as_int))
    _append_names_filter(where, args, dialect.artist_col, names_in, names_not_in)

    ic = dialect.item_id_col
    ac = dialect.album_id_col
    ll = dialect.lossless_expr
    having_tokens: dict[str, str] = {
        "lossy": f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = 0 AND COUNT({ic}) > 0",
        "lossless": f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) = COUNT({ic}) AND COUNT({ic}) > 0",
        "mixed": f"SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) BETWEEN 1 AND COUNT({ic}) - 1",
        "one_track": f"COUNT({ic}) = 1",
        "one_album": f"COUNT(DISTINCT {ac}) = 1",
        "multi_album": f"COUNT(DISTINCT {ac}) > 1",
        "nombid": dialect.nombid_having,
        **(dict(dialect.extra_having_tokens) if dialect.extra_having_tokens else {}),
    }

    for token in split_filters(filt):
        if token in having_tokens:
            having.append(having_tokens[token])
        elif token == "noartistid":
            (having if dialect.noartistid_target == "having" else where).append(
                dialect.noartistid_expr
            )
        elif token == "incomplete":
            where.append(dialect.incomplete_where)

    if min_albums is not None:
        having.append(f"COUNT(DISTINCT {ac}) >= ?")
        hargs.append(int(min_albums))
    if max_albums is not None:
        having.append(f"COUNT(DISTINCT {ac}) <= ?")
        hargs.append(int(max_albums))

    sql = dialect.select_sql
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" GROUP BY {dialect.artist_col}"
    if having:
        sql += " HAVING " + " AND ".join(having)
    return sql, args + hargs


@dataclass(frozen=True)
class TrackSqlDialect:
    """Backend-specific SQL expressions for ``build_track_clauses``.

    Placeholder contracts:
    - ``search_expr``: must contain exactly 3 ``?`` placeholders bound to the
      escaped LIKE pattern (e.g. title / artist / album).
    - ``artist_expr``: must contain exactly 2 ``?`` placeholders bound to *artist*
      (e.g. track artist / album artist).
    """

    search_expr: str  # 3 `?` placeholders bound to escaped LIKE pattern
    genre_expr: str
    genre_empty: str
    album_id_col: str
    album_id_truthy_only: bool
    artist_expr: str  # 2 `?` placeholders bound to artist
    year_expr: str
    added_expr: str
    added_as_int: bool
    fmt_expr: str
    lossless_expr: str
    fmt_special_lossless: bool
    bitrate_col: str
    bitrate_scale: int
    filter_tokens: Mapping[str, str]
    base_where: tuple[str, ...] = ()


def build_track_clauses(
    dialect: TrackSqlDialect,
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
    """Build a parameterized track browse WHERE clause for *dialect*."""
    where: list[str] = list(dialect.base_where)
    args: list[Any] = []

    if q:
        pat = like_pattern(q)
        where.append(dialect.search_expr)
        args.extend([pat, pat, pat])
    _append_nullable_eq(where, args, genre, dialect.genre_expr, dialect.genre_empty)
    if (album_id is not None) and (not dialect.album_id_truthy_only or bool(album_id)):
        where.append(f"{dialect.album_id_col} = ?")
        args.append(int(album_id))
    if artist:
        where.append(dialect.artist_expr)
        args.extend([artist, artist])
    yr_where, yr_args = year_decade_clauses(dialect.year_expr, year=year, decade=decade)
    where.extend(yr_where)
    args.extend(yr_args)
    if added in ADDED_WINDOWS:
        where.append(f"{dialect.added_expr} > ?")
        args.append(_cutoff(ADDED_WINDOWS[added], as_int=dialect.added_as_int))

    fmt_up = (fmt or "").upper()
    if dialect.fmt_special_lossless and fmt_up == "LOSSLESS":
        where.append(dialect.lossless_expr)
    elif dialect.fmt_special_lossless and fmt_up == "LOSSY":
        where.append(f"NOT ({dialect.lossless_expr})")
    elif fmt_up:
        where.append(f"{dialect.fmt_expr} = ?")
        args.append(fmt_up)

    if min_kbps is not None:
        where.append(f"{dialect.bitrate_col} >= ?")
        args.append(int(min_kbps) * dialect.bitrate_scale)
    if max_kbps is not None:
        where.append(f"{dialect.bitrate_col} <= ?")
        args.append(int(max_kbps) * dialect.bitrate_scale)

    for token in split_filters(filt):
        clause = dialect.filter_tokens.get(token)
        if clause:
            where.append(clause)

    return (" WHERE " + " AND ".join(where)) if where else "", args


def build_duplicate_groups(
    keys: Iterable[Sequence[Any]],
    by_key: Mapping[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Sort each duplicate group best-quality-first and format the hygiene payload."""
    groups: list[dict[str, Any]] = []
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
    return groups


__all__ = [
    "ADDED_WINDOWS",
    "AlbumSqlDialect",
    "ArtistSqlDialect",
    "TrackSqlDialect",
    "build_album_clauses",
    "build_artist_clauses",
    "build_duplicate_groups",
    "build_track_clauses",
    "chunked_in",
    "letter_clause",
    "like_pattern",
    "split_filters",
    "year_decade_clauses",
]
