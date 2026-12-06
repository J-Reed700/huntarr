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
_REFUSAL_WINDOW_S = 300         # refusals are summed into one audit row per window
_MAX_REFUSAL_REASONS = 100      # distinct reasons per window; the rest count as "other"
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


class _RefusalTally:
    """Counts, by reason, refusals that cost the sender nothing to repeat:
    sign-ins refused for anything but a wrong password (malformed, throttled
    or busy), cross-origin POSTs, locked-out UI tokens, and a signed-in
    user's requests refused for their role. A signed-in user's are counted
    under who, what and why ("<user> <method> <path> <reason>"); a prefix
    route leaves the path open, so past _MAX_REFUSAL_REASONS distinct
    reasons the rest count as "other".

    A row each would let a flood push the real trail out of the audit table,
    so they are counted here and written as one summary row per window
    (``AuditLog.note_refusal``), and what is left at shutdown as one more
    (``write_refusal_tally``). Process-wide, because each request opens its
    own AuditLog, so no instance could own it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.clear()

    def clear(self) -> None:
        with self._lock:
            self._opened: float | None = None  # monotonic start of the open window
            self._since = 0  # its wall-clock start, for the summary row
            self._counts: dict[str, int] = {}

    def add(self, reason: str, now: float) -> None:
        with self._lock:
            if self._opened is None:
                self._opened, self._since = now, int(time.time())
            if reason not in self._counts and len(self._counts) >= _MAX_REFUSAL_REASONS:
                reason = "other"
            self._counts[reason] = self._counts.get(reason, 0) + 1

    def take_closed(self, now: float) -> tuple[int, str] | None:
        """``(window start, "reason=count, …")`` of a window that has run its
        course, which is then forgotten; None while it is still open."""
        with self._lock:
            if self._opened is None or now - self._opened < _REFUSAL_WINDOW_S:
                return None
            summary = ", ".join(f"{r}={n}" for r, n in sorted(self._counts.items()))
            since = self._since
            self._opened, self._counts = None, {}
            return since, summary


_refusals = _RefusalTally()


# --------------------------------------------------------------------------
# the trail
# --------------------------------------------------------------------------


class AuditLog:
    """The audit table on an open huntarr DB connection (owned by the caller)."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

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

    def note_refusal(self, reason: str) -> None:
        """Count a refusal that gets no row of its own (see ``_RefusalTally``)."""
        now = time.monotonic()
        self._flush_refusals(now)
        _refusals.add(reason, now)

    def write_refusals(self, since: int, summary: str) -> None:
        """A refusal window's ``audit.refusals`` row, by ``system`` (a reserved
        username); if it cannot be written, its counts are logged instead."""
        if not self._append(since, "system", "", "audit.refusals", "", summary, "", ok=False):
            log.error("refusal summary not written: %s", summary)

    def _flush_refusals(self, now: float) -> None:
        """Write a refusal window that has run its course by *now*."""
        closed = _refusals.take_closed(now)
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
                (ts, username, role, action[:120], target[:200], detail[:600], ip[:64], int(ok)),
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


def write_refusal_tally(db_path: Path) -> None:
    """Write the refusals counted so far as their summary row, whether or not
    their window has run its course: at server shutdown, so they are not lost
    with the process (one a handler still running counts after this is).
    The store is opened only when there is something to write, and a locked
    one is waited on for _SHUTDOWN_WAIT_S only, so the stop is not killed
    mid-write; a failure is logged with the counts."""
    pending = _refusals.take_closed(math.inf)  # by then every window has closed
    if pending is None:
        return
    try:
        conn = open_huntarr_db(db_path, timeout=_SHUTDOWN_WAIT_S)
        try:
            AuditLog(conn).write_refusals(*pending)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        log.exception("refusal summary not written: %s", pending[1])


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
    "summarize_body",
    "target_of",
    "write_refusal_tally",
]
