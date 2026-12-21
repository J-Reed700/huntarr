"""SQLite repository for the ``audit`` table and partitioned retention (Layer 2)."""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from music_scout.core import domain

log = logging.getLogger("music_scout.audit")

_AUDIT_KEEP = 20_000
_AUDIT_KEEP_ANONYMOUS = 5_000
_ANONYMOUS_FAILURE = "user='anonymous' AND ok=0"
_DETAIL_MAX = 600


class AuditRepo:
    """All ``audit`` table SQL operations on an open connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def append(
        self,
        ts: int,
        username: str,
        role: str,
        action: str,
        target: str,
        detail: str,
        ip: str,
        ok: bool,
        *,
        keep_rows: int = _AUDIT_KEEP,
        keep_anonymous: int = _AUDIT_KEEP_ANONYMOUS,
    ) -> bool:
        """Insert one audit row and periodically prune partitions."""
        try:
            cur = self._conn.execute(
                "INSERT INTO audit (ts, user, role, action, target, detail, ip, ok)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    ts,
                    username,
                    role,
                    action[:120],
                    target[:200],
                    detail[:_DETAIL_MAX],
                    ip[:64],
                    int(ok),
                ),
            )
            if (cur.lastrowid or 0) % 200 == 0:
                self.prune(keep_rows=keep_rows, keep_anonymous=keep_anonymous)
            self._conn.commit()
        except sqlite3.Error:
            log.exception("audit write failed: %s %s", action[:120], target[:200])
            if self._conn.in_transaction:
                self._conn.rollback()
            return False
        return True

    def prune(
        self,
        *,
        keep_rows: int = _AUDIT_KEEP,
        keep_anonymous: int = _AUDIT_KEEP_ANONYMOUS,
    ) -> None:
        for where, keep in (
            (_ANONYMOUS_FAILURE, keep_anonymous),
            (f"NOT ({_ANONYMOUS_FAILURE})", keep_rows),
        ):
            self._conn.execute(
                f"DELETE FROM audit WHERE {where} AND id NOT IN"
                f" (SELECT id FROM audit WHERE {where} ORDER BY id DESC LIMIT ?)",
                (keep,),
            )

    def query_rows(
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


__all__ = ["AuditRepo"]
