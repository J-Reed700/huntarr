"""The audit trail: its rows and their retention, the tally of refusals that
get no row of their own, and the request-body summariser.

Layer 2 — delegates all SQL persistence to ``music_scout.repos.audit.AuditRepo``.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from music_scout.data.repos.audit import (
    _AUDIT_KEEP,
    _AUDIT_KEEP_ANONYMOUS,
    _DETAIL_MAX,
    AuditRepo,
)
from music_scout.infra.db import open_music_scout_db

log = logging.getLogger("music_scout.audit")

_REDACT_EXACT = frozenset({"new", "current", "code", "auth_code", "url", "sp_dc"})
_REDACT_SUBSTR = (
    "password", "passwd", "secret", "token", "api_key", "cookie", "authorization",
)


def _should_redact(key: str) -> bool:
    lk = key.lower()
    return lk in _REDACT_EXACT or any(s in lk for s in _REDACT_SUBSTR)


_REFUSAL_WINDOW_S = 300
_MAX_USER_REASONS = 20
_SHUTDOWN_WAIT_S = 3.0


class Actor(Protocol):
    """Who acted, as the trail records it (``music_scout.auth.Principal``)."""

    @property
    def username(self) -> str: ...

    @property
    def role(self) -> str: ...


class RefusalTally:
    """Counts, by who and why, refusals that cost the sender nothing to repeat."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._opened: float | None = None
        self._since = 0
        self._counts: dict[tuple[str, str], dict[str, int]] = {}

    def count(
        self, reason: str, now: float, user: Actor | None = None
    ) -> tuple[int, list[tuple[str, str, str]]] | None:
        with self._lock:
            closed = self._take_closed(now)
            if self._opened is None:
                self._opened, self._since = now, int(time.time())
            counts = self._counts.setdefault(
                (user.username, user.role) if user else ("system", ""), {}
            )
            if user and reason not in counts and len(counts) >= _MAX_USER_REASONS:
                reason = "other"
            counts[reason] = counts.get(reason, 0) + 1
            return closed

    def take_closed(self, now: float) -> tuple[int, list[tuple[str, str, str]]] | None:
        with self._lock:
            return self._take_closed(now)

    def _take_closed(self, now: float) -> tuple[int, list[tuple[str, str, str]]] | None:
        if self._opened is None or now - self._opened < _REFUSAL_WINDOW_S:
            return None
        rows = [
            (user, role, _summary(counts))
            for (user, role), counts in sorted(self._counts.items())
        ]
        since = self._since
        self._opened, self._counts = None, {}
        return since, rows


def _summary(counts: dict[str, int]) -> str:
    entries = [f"{r}={n}" for r, n in sorted(counts.items(), key=lambda rn: (-rn[1], rn[0]))]
    for shown in range(len(entries), 0, -1):
        dropped = len(entries) - shown
        text = ", ".join(entries[:shown] + ([f"…+{dropped} not shown"] if dropped else []))
        if len(text) <= _DETAIL_MAX:
            return text
    return f"…+{len(entries)} not shown"


class AuditLog:
    """The audit table on an open Music Scout DB connection, and the refusal tally."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        refusals: RefusalTally,
        *,
        repo: AuditRepo | None = None,
    ):
        self._conn = conn
        self._refusals = refusals
        self._repo = repo if repo is not None else AuditRepo(conn)

    def record(
        self,
        user: Actor | None,
        action: str,
        target: str = "",
        detail: str = "",
        ip: str = "",
        ok: bool = True,
    ) -> None:
        self._flush_refusals(time.monotonic())
        username, role = (user.username, user.role) if user else ("anonymous", "")
        self._append(int(time.time()), username, role, action, target, detail, ip, ok)

    def write_refusals(self, since: int, rows: list[tuple[str, str, str]]) -> None:
        for user, role, summary in rows:
            if not self._append(since, user, role, "audit.refusals", "", summary, "", ok=False):
                log.error("refusal summary not written: %s %s", user, summary)

    def _flush_refusals(self, now: float) -> None:
        closed = self._refusals.take_closed(now)
        if closed:
            self.write_refusals(*closed)

    def _append(
        self,
        ts: int,
        username: str,
        role: str,
        action: str,
        target: str,
        detail: str,
        ip: str,
        ok: bool,
    ) -> bool:
        return self._repo.append(
            ts,
            username,
            role,
            action,
            target,
            detail,
            ip,
            ok,
            keep_rows=_AUDIT_KEEP,
            keep_anonymous=_AUDIT_KEEP_ANONYMOUS,
        )

    def _prune(self) -> None:
        self._repo.prune(
            keep_rows=_AUDIT_KEEP,
            keep_anonymous=_AUDIT_KEEP_ANONYMOUS,
        )

    def rows(
        self,
        *,
        user: str = "",
        action: str = "",
        q: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        return self._repo.query_rows(
            user=user, action=action, q=q, limit=limit, offset=offset
        )


@contextmanager
def open_audit_log(
    db_path: Path, refusals: RefusalTally, *, timeout: float = 15.0
) -> Iterator[AuditLog]:
    conn = open_music_scout_db(db_path, timeout=timeout)
    try:
        yield AuditLog(conn, refusals)
    finally:
        conn.close()


def record_row(
    db_path: Path,
    refusals: RefusalTally,
    user: Actor | None,
    action: str,
    target: str = "",
    detail: str = "",
    ip: str = "",
    ok: bool = True,
) -> None:
    try:
        with open_audit_log(db_path, refusals) as trail:
            trail.record(user, action, target, detail, ip, ok)
    except (sqlite3.Error, OSError):
        log.exception("audit store unavailable: %s %s", action[:120], target[:200])


def write_refusal_tally(db_path: Path, refusals: RefusalTally) -> None:
    pending = refusals.take_closed(math.inf)
    if pending is not None:
        _write_window(db_path, refusals, pending, timeout=_SHUTDOWN_WAIT_S)


def note_refusal(
    db_path: Path, refusals: RefusalTally, reason: str, user: Actor | None = None
) -> None:
    closed = refusals.count(reason, time.monotonic(), user)
    if closed is not None:
        _write_window(db_path, refusals, closed)


def _write_window(
    db_path: Path,
    refusals: RefusalTally,
    window: tuple[int, list[tuple[str, str, str]]],
    *,
    timeout: float = 15.0,
) -> None:
    try:
        with open_audit_log(db_path, refusals, timeout=timeout) as trail:
            trail.write_refusals(*window)
    except (sqlite3.Error, OSError):
        log.exception(
            "refusal summary not written: %s",
            "; ".join(f"{u} {s}" for u, _r, s in window[1]),
        )


def _redact_value(val: Any, depth: int = 0) -> Any:
    if depth >= 4:
        return "…"
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            ks = str(k)
            out[ks] = "•••" if _should_redact(ks) else _redact_value(v, depth + 1)
        return out
    if isinstance(val, list):
        return [_redact_value(item, depth + 1) for item in val[:25]]
    return val


def summarize_body(body: dict, limit: int = 600) -> str:
    if not isinstance(body, dict) or not body:
        return ""
    clean: dict[str, Any] = {}
    for k, v in body.items():
        if _should_redact(str(k)):
            clean[k] = "•••"
        elif isinstance(v, (list, dict)):
            redacted = _redact_value(v)
            try:
                s = json.dumps(redacted, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                s = str(redacted)
            clean[k] = s if len(s) <= 160 else s[:157] + "…"
        else:
            s = str(v)
            clean[k] = s if len(s) <= 160 else s[:157] + "…"
    try:
        out = json.dumps(clean, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        out = str(clean)
    return out if len(out) <= limit else out[: limit - 1] + "…"


def target_of(body: dict) -> str:
    if not isinstance(body, dict):
        return ""
    parts = []
    for k in (
        "artist", "album", "name", "username", "id", "album_id", "item_id",
        "command", "action", "script", "program", "kind", "query",
    ):
        v = body.get(k)
        if v not in (None, "", [], {}):
            s = str(v)
            parts.append(f"{k}={s if len(s) <= 60 else s[:57] + '…'}")
        if len(parts) >= 3:
            break
    return " ".join(parts)


__all__ = [
    "_AUDIT_KEEP",
    "_AUDIT_KEEP_ANONYMOUS",
    "Actor",
    "AuditLog",
    "RefusalTally",
    "note_refusal",
    "open_audit_log",
    "record_row",
    "summarize_body",
    "target_of",
    "write_refusal_tally",
]
