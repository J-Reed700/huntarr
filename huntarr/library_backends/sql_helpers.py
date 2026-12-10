"""Shared SQL query helpers for read-only beets and Navidrome backends.

Layer 2 — pure SQL string builders and batching helpers; depends only on
``huntarr.domain``.
"""
from __future__ import annotations

from typing import Any

from huntarr.domain import chunked, escape_like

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


__all__ = [
    "ADDED_WINDOWS",
    "chunked_in",
    "letter_clause",
    "like_pattern",
    "split_filters",
    "year_decade_clauses",
]
