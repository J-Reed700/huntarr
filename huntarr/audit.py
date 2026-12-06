"""The audit trail: its rows and their retention, the tally of refusals that
get no row of their own, and the request-body summariser.

Layer 2 — uses ``huntarr.db.open_huntarr_db`` and ``huntarr.domain``.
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

from huntarr import domain
from huntarr.db import open_huntarr_db

log = logging.getLogger("huntarr.audit")

_REDACT_EXACT = frozenset({"new", "current", "code", "auth_code", "url", "sp_dc"})
_REDACT_SUBSTR = (
    "password", "passwd", "secret", "token", "api_key", "cookie", "authorization",
)


def _should_redact(key: str) -> bool:
    lk = key.lower()
    return lk in _REDACT_EXACT or any(s in lk for s in _REDACT_SUBSTR)


_AUDIT_KEEP = 20_000            # rows kept, anonymous failures aside
_AUDIT_KEEP_ANONYMOUS = 5_000   # anonymous failed rows (failed sign-ins) kept
_ANONYMOUS_FAILURE = "user='anonymous' AND ok=0"
_REFUSAL_WINDOW_S = 300         # refusals are summed into audit rows per window
_MAX_USER_REASONS = 20          # distinct reasons per user per window; the rest count as "other"
_DETAIL_MAX = 600               # characters of a row's detail
_SHUTDOWN_WAIT_S = 3.0          # for a locked store at shutdown: inside Docker's 10 s stop grace


class Actor(Protocol):
    """Who acted, as the trail records it (``huntarr.auth.Principal``)."""

    @property
    def username(self) -> str: ...

    @property
    def role(self) -> str: ...


# --------------------------------------------------------------------------
# refusal tally: counted, not written row by row
# --------------------------------------------------------------------------


class RefusalTally:
    """Counts, by who and why, refusals that cost the sender nothing to
    repeat. A signed-in user's (refused for their role, or a cross-origin
    POST) are counted under their name and role, by "<method> <path>
    <reason>", at most _MAX_USER_REASONS distinct reasons each and the rest
    as "other", so a user can hide only their own. Everyone else's (sign-ins
    refused for anything but a wrong password, cross-origin POSTs, locked-out
    UI tokens) are counted under ``system``, from a fixed set of reasons.

    A row each would let a flood push the real trail out of the audit table,
    so they are counted here and written as one summary row per user per
    window (``note_refusal``), and what is left at shutdown the same
    way (``write_refusal_tally``). The UI server owns one and hands it to
    ``note_refusal`` and every AuditLog it opens.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._opened: float | None = None  # monotonic start of the open window
        self._since = 0  # its wall-clock start, for the summary rows
        self._counts: dict[tuple[str, str], dict[str, int]] = {}  # (user, role) → reason → n

    def count(
        self, reason: str, now: float, user: Actor | None = None
    ) -> tuple[int, list[tuple[str, str, str]]] | None:
        """Count a refusal at *now* and, in the same step, close the window it
        ends: that window (as ``take_closed``) if it had run its course, the
        refusal then opening the next; else None."""
        with self._lock:
            closed = self._take_closed(now)
            if self._opened is None:
                self._opened, self._since = now, int(time.time())
            counts = self._counts.setdefault((user.username, user.role) if user else ("system", ""), {})
            if user and reason not in counts and len(counts) >= _MAX_USER_REASONS:
                reason = "other"
            counts[reason] = counts.get(reason, 0) + 1
            return closed

    def take_closed(self, now: float) -> tuple[int, list[tuple[str, str, str]]] | None:
        """``(window start, [(user, role, "reason=count, …"), …])`` of a
        window that has run its course, which is then forgotten; None while
        it is still open."""
        with self._lock:
            return self._take_closed(now)

    def _take_closed(self, now: float) -> tuple[int, list[tuple[str, str, str]]] | None:
        """``take_closed``, with the lock held."""
        if self._opened is None or now - self._opened < _REFUSAL_WINDOW_S:
            return None
        rows = [(user, role, _summary(counts)) for (user, role), counts in sorted(self._counts.items())]
        since = self._since
        self._opened, self._counts = None, {}
        return since, rows


def _summary(counts: dict[str, int]) -> str:
    """"reason=count, …", most frequent first, of whole entries within
    _DETAIL_MAX; those that do not fit are counted at the end."""
    entries = [f"{r}={n}" for r, n in sorted(counts.items(), key=lambda rn: (-rn[1], rn[0]))]
    for shown in range(len(entries), 0, -1):
        dropped = len(entries) - shown
        text = ", ".join(entries[:shown] + ([f"…+{dropped} not shown"] if dropped else []))
        if len(text) <= _DETAIL_MAX:
            return text
    return f"…+{len(entries)} not shown"



# --------------------------------------------------------------------------
# the trail
# --------------------------------------------------------------------------


class AuditLog:
    """The audit table on an open huntarr DB connection (owned by the caller),
    and the refusal tally whose closed windows it writes."""

    def __init__(self, conn: sqlite3.Connection, refusals: RefusalTally):
        self._conn = conn
        self._refusals = refusals

    def record(
        self,
        user: Actor | None,
        action: str,
        target: str = "",
        detail: str = "",
        ip: str = "",
        ok: bool = True,
    ) -> None:
        """Append an audit row. Best-effort: the action it records has already
        happened, so a failed write is logged, never raised to the caller."""
        self._flush_refusals(time.monotonic())
        username, role = (user.username, user.role) if user else ("anonymous", "")
        self._append(int(time.time()), username, role, action, target, detail, ip, ok)

    def write_refusals(self, since: int, rows: list[tuple[str, str, str]]) -> None:
        """A refusal window's ``audit.refusals`` rows, one per user and one by
        ``system`` (a reserved username); a row that cannot be written has
        its counts logged instead."""
        for user, role, summary in rows:
            if not self._append(since, user, role, "audit.refusals", "", summary, "", ok=False):
                log.error("refusal summary not written: %s %s", user, summary)

    def _flush_refusals(self, now: float) -> None:
        """Write a refusal window that has run its course by *now*."""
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
        """Insert one row; False (logged) if the store refused it."""
        try:
            cur = self._conn.execute(
                "INSERT INTO audit (ts, user, role, action, target, detail, ip, ok)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (ts, username, role, action[:120], target[:200], detail[:_DETAIL_MAX], ip[:64], int(ok)),
            )
            if (cur.lastrowid or 0) % 200 == 0:
                self._prune()
            self._conn.commit()
        except sqlite3.Error:
            log.exception("audit write failed: %s %s", action[:120], target[:200])
            if self._conn.in_transaction:
                self._conn.rollback()
            return False
        return True

    def _prune(self) -> None:
        """Keep the newest rows of each partition: anonymous failures (failed
        sign-ins, which anyone can cause) have their own cap, so a flood of
        them cannot push the rest of the trail out."""
        for where, keep in (
            (_ANONYMOUS_FAILURE, _AUDIT_KEEP_ANONYMOUS),
            (f"NOT ({_ANONYMOUS_FAILURE})", _AUDIT_KEEP),
        ):
            self._conn.execute(
                f"DELETE FROM audit WHERE {where} AND id NOT IN"
                f" (SELECT id FROM audit WHERE {where} ORDER BY id DESC LIMIT ?)",
                (keep,),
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
        where: list[str] = []
        args: list[Any] = []
        if user:
            where.append("user=?")
            args.append(user)
        if action:
            where.append("action LIKE ? ESCAPE '\\'")
            args.append(f"%{domain.escape_like(action)}%")
        if q:
            pat = f"%{domain.escape_like(q)}%"
            where.append(
                "(target LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\'"
                " OR action LIKE ? ESCAPE '\\')"
            )
            args.extend([pat, pat, pat])
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        total = self._conn.execute(
            f"SELECT COUNT(*) FROM audit{wsql}", args
        ).fetchone()[0]
        rows = [
            dict(r)
            for r in self._conn.execute(
                f"SELECT id, ts, user, role, action, target, detail, ip, ok,"
                f" datetime(ts,'unixepoch','localtime') AS at FROM audit{wsql}"
                f" ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            )
        ]
        users = [
            r[0]
            for r in self._conn.execute(
                "SELECT user FROM audit GROUP BY user ORDER BY COUNT(*) DESC LIMIT 30"
            )
        ]
        return {"total": total, "rows": rows, "users": users}


@contextmanager
def open_audit_log(
    db_path: Path, refusals: RefusalTally, *, timeout: float = 15.0
) -> Iterator[AuditLog]:
    """The audit trail of the huntarr DB at *db_path*, on a connection of its
    own that is closed on exit; *timeout* is how long a locked store is
    waited on."""
    conn = open_huntarr_db(db_path, timeout=timeout)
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
    """Write one audit row (``AuditLog.record``) on a connection opened for it
    and closed at once, so the caller holds no other connection to the store
    meanwhile. Best-effort like the row itself: a store that will not open is
    logged, never raised, as the action it records has already happened."""
    try:
        with open_audit_log(db_path, refusals) as trail:
            trail.record(user, action, target, detail, ip, ok)
    except (sqlite3.Error, OSError):
        log.exception("audit store unavailable: %s %s", action[:120], target[:200])


def write_refusal_tally(db_path: Path, refusals: RefusalTally) -> None:
    """Write the refusals counted in *refusals* so far as their summary row, whether or not
    their window has run its course: at server shutdown, so they are not lost
    with the process (one a handler still running counts after this is).
    The store is opened only when there is something to write, and a locked
    one is waited on for _SHUTDOWN_WAIT_S only, so the stop is not killed
    mid-write; a failure is logged with the counts."""
    pending = refusals.take_closed(math.inf)  # by then every window has closed
    if pending is not None:
        _write_window(db_path, refusals, pending, timeout=_SHUTDOWN_WAIT_S)


def note_refusal(
    db_path: Path, refusals: RefusalTally, reason: str, user: Actor | None = None
) -> None:
    """Count a refusal that gets no row of its own (see ``RefusalTally``), under
    *user* if signed in. It is counted in memory: the store is opened only to
    write a window that has run its course, so a flood costs no database work."""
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
    """Write a closed refusal window's summary rows; a store that will not open
    is logged with the counts, never raised, like any audit row."""
    try:
        with open_audit_log(db_path, refusals, timeout=timeout) as trail:
            trail.write_refusals(*window)
    except (sqlite3.Error, OSError):
        log.exception(
            "refusal summary not written: %s", "; ".join(f"{u} {s}" for u, _r, s in window[1])
        )


# --------------------------------------------------------------------------
# request-body summarizer for the audit trail
# --------------------------------------------------------------------------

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
