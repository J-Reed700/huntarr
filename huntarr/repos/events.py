"""Events, pass history, and key-value metadata repository.

Layer 2 — operates on ``StateDB``.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from huntarr.repos.base import StateDB

_PASS_STATS_MAX_BYTES = 8192
_OPERATOR_EVENT_KINDS = "('automation','request','reseed','release','follow')"


def _compact_pass_stats(stats_json: str) -> str:
    """Keep pass stats strictly valid JSON and <= 8 KB."""
    if len(stats_json.encode("utf-8", errors="replace")) <= _PASS_STATS_MAX_BYTES:
        try:
            json.loads(stats_json)
            return stats_json
        except ValueError:
            return json.dumps({"raw": stats_json[:2000]}, separators=(",", ":"))
    try:
        parsed = json.loads(stats_json)
    except ValueError:
        return json.dumps({"raw": stats_json[:2000]}, separators=(",", ":"))
    if not isinstance(parsed, dict):
        return json.dumps({"_truncated": True}, separators=(",", ":"))

    trimmed = dict(parsed)
    trimmed["_truncated"] = True
    compact = json.dumps(trimmed, separators=(",", ":"))
    if len(compact.encode("utf-8")) <= _PASS_STATS_MAX_BYTES:
        return compact

    for k, _v in sorted(
        list(trimmed.items()),
        key=lambda kv: len(json.dumps(kv[1], default=str)),
        reverse=True,
    ):
        if k == "_truncated":
            continue
        trimmed.pop(k, None)
        compact = json.dumps(trimmed, separators=(",", ":"))
        if len(compact.encode("utf-8")) <= _PASS_STATS_MAX_BYTES:
            return compact
    return json.dumps({"_truncated": True}, separators=(",", ":"))


class EventsRepo:
    """Audit events, pass runs, and meta key-value storage."""

    def __init__(self, db: StateDB) -> None:
        self._db = db

    def log_event(
        self,
        kind: str,
        artist: str = "",
        album: str = "",
        detail: str = "",
    ) -> None:
        cur = self._db.execute(
            "INSERT INTO events (ts, kind, artist, album, detail)"
            " VALUES (?,?,?,?,?)",
            (int(time.time()), kind, artist, album, detail[:300]),
        )
        if (cur.lastrowid or 0) % 50 == 0:
            self._db.execute(
                f"DELETE FROM events WHERE kind NOT IN {_OPERATOR_EVENT_KINDS}"
                f" AND id NOT IN (SELECT id FROM events WHERE kind NOT IN"
                f" {_OPERATOR_EVENT_KINDS} ORDER BY id DESC LIMIT 2000)"
            )
        self._db.commit()

    def events(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        kind: str = "",
    ) -> list[sqlite3.Row]:
        if kind:
            return self._db.execute(
                "SELECT kind, artist, album, detail,"
                " datetime(ts,'unixepoch','localtime') AS at"
                " FROM events WHERE kind=? ORDER BY ts DESC, id DESC"
                " LIMIT ? OFFSET ?",
                (kind, limit, offset),
            ).fetchall()
        return self._db.execute(
            "SELECT kind, artist, album, detail,"
            " datetime(ts,'unixepoch','localtime') AS at"
            " FROM events ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()

    def event_kinds(self) -> list[str]:
        return [
            r[0]
            for r in self._db.execute(
                "SELECT kind FROM events GROUP BY kind ORDER BY COUNT(*) DESC"
            )
        ]

    def want_events(
        self, artist: str, album: str, limit: int = 30
    ) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM events WHERE artist=? AND album=?"
            " ORDER BY ts DESC, id DESC LIMIT ?",
            (artist, album, limit),
        ).fetchall()

    # --- meta kv ------------------------------------------------------------

    def get_meta(self, key: str, default: str = "") -> str:
        row = self._db.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self._db.commit()

    # --- pass history -------------------------------------------------------

    def record_pass(
        self,
        started_ts: int,
        duration: float,
        apply: bool,
        ok: bool,
        stats_json: str,
    ) -> None:
        safe_stats = _compact_pass_stats(stats_json)
        with self._db.transaction():
            self._db.execute(
                "INSERT INTO passes (started_ts, duration, apply, ok, stats)"
                " VALUES (?,?,?,?,?)",
                (started_ts, round(duration, 1), int(apply), int(ok), safe_stats),
            )
            self._db.execute(
                "DELETE FROM passes WHERE id NOT IN"
                " (SELECT id FROM passes ORDER BY started_ts DESC, id DESC LIMIT 500)"
            )

    def pass_history(self, limit: int = 30) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT started_ts, duration, apply, ok, stats,"
            " datetime(started_ts,'unixepoch','localtime') AS at"
            " FROM passes ORDER BY started_ts DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def recent_passes_parsed(self, limit: int = 30) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in self.pass_history(limit):
            d = dict(r)
            try:
                d["stats"] = json.loads(d.get("stats") or "{}")
            except (TypeError, ValueError):
                d["stats"] = {}
            out.append(d)
        return out


__all__ = ["EventsRepo"]
