"""Soulseek peer reputation & banlist repository.

Layer 2 — strictly ignores external grab providers (Prowlarr / YouTube Music)
via ``domain.is_external_grab`` so non-Soulseek grabs never pollute ``peer_stats``
and are never auto-banned.
"""
from __future__ import annotations

import sqlite3
import time

from huntarr import domain
from huntarr.repos.base import StateDB


class PeersRepo:
    """Peer reliability tracking and Soulseek banlist persistence."""

    def __init__(self, db: StateDB) -> None:
        self._db = db

    def record_peer_grab(self, username: str) -> None:
        if not username or domain.is_external_grab(username):
            return
        now = int(time.time())
        self._db.execute(
            "INSERT INTO peer_stats (username, grabs, last_ts) VALUES (?,1,?)"
            " ON CONFLICT(username) DO UPDATE SET grabs=grabs+1, last_ts=?",
            (username, now, now),
        )
        self._db.commit()

    def record_peer_outcome(self, username: str, ok: bool) -> None:
        if not username or domain.is_external_grab(username):
            return
        col = "completed" if ok else "failed"
        now = int(time.time())
        self._db.execute(
            f"INSERT INTO peer_stats (username, {col}, last_ts) VALUES (?,1,?)"
            f" ON CONFLICT(username) DO UPDATE SET {col}={col}+1, last_ts=?",
            (username, now, now),
        )
        self._db.commit()

    def peer_reputation(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for r in self._db.execute(
            "SELECT username, completed, failed FROM peer_stats"
            " WHERE completed+failed > 0"
        ):
            if domain.is_external_grab(r[0]):
                continue
            c, f = r[1], r[2]
            out[r[0]] = (c - f) / (c + f + 2.0)
        return out

    def peers_to_autoban(self, strikes: int) -> list[str]:
        return [
            r[0]
            for r in self._db.execute(
                "SELECT username FROM peer_stats"
                " WHERE failed >= ? AND completed = 0",
                (strikes,),
            )
            if not domain.is_external_grab(r[0])
        ]

    def peer_stat_rows(self) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT username, grabs, completed, failed,"
            " datetime(last_ts,'unixepoch','localtime') AS at"
            " FROM peer_stats WHERE grabs > 0 OR failed > 0"
            " ORDER BY completed DESC, failed ASC LIMIT 100"
        ).fetchall()

    def ban_peer(self, username: str, reason: str = "") -> bool:
        cur = self._db.execute(
            "INSERT INTO banned_peers (username, reason, ts) VALUES (?,?,?)"
            " ON CONFLICT(username) DO NOTHING",
            (username, reason[:200], int(time.time())),
        )
        self._db.commit()
        return cur.rowcount > 0

    def unban_peer(self, username: str) -> bool:
        cur = self._db.execute(
            "DELETE FROM banned_peers WHERE username=?", (username,)
        )
        self._db.commit()
        return cur.rowcount > 0

    def banned_peers(self) -> set[str]:
        return {
            r[0]
            for r in self._db.execute("SELECT username FROM banned_peers")
        }

    def banned_peer_rows(self) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT username, reason,"
            " datetime(ts,'unixepoch','localtime') AS at"
            " FROM banned_peers ORDER BY ts DESC"
        ).fetchall()


__all__ = ["PeersRepo"]
