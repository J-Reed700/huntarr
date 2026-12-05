"""Followed artists, release calendar, and canon-scoring repository.

Layer 2 — operates on ``StateDB``.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from huntarr.repos.base import StateDB


class ArtistsRepo:
    """Followed artists, release calendar, and artist canon scores."""

    def __init__(self, db: StateDB) -> None:
        self._db = db

    # --- canon (essential-albums scoring) ----------------------------------

    def upsert_canon(
        self,
        rgid: str,
        artist_mbid: str,
        artist: str,
        album: str,
        year: int,
        score: float,
        rtype: str,
    ) -> None:
        self._db.execute(
            "INSERT INTO canon (rgid, artist_mbid, artist, album, year, score,"
            " rtype, updated_ts) VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(rgid) DO UPDATE SET score=excluded.score,"
            " album=excluded.album, year=excluded.year, updated_ts=excluded.updated_ts",
            (rgid, artist_mbid, artist, album, year, score, rtype, int(time.time())),
        )
        self._db.commit()

    def canon_for_artist(self, artist_mbid: str) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT rgid, artist, album, year, score, rtype FROM canon"
            " WHERE artist_mbid=? ORDER BY score DESC",
            (artist_mbid,),
        ).fetchall()

    def canon_age(self, artist_mbid: str) -> float:
        row = self._db.execute(
            "SELECT MAX(updated_ts) FROM canon WHERE artist_mbid=?",
            (artist_mbid,),
        ).fetchone()
        return time.time() - row[0] if row and row[0] else 1e12

    # --- followed artists --------------------------------------------------

    def follow_artist(self, mbid: str, name: str) -> bool:
        cur = self._db.execute(
            "INSERT INTO artists (mbid, name, followed_ts) VALUES (?,?,?)"
            " ON CONFLICT(mbid) DO NOTHING",
            (mbid, name, int(time.time())),
        )
        self._db.commit()
        return cur.rowcount > 0

    def unfollow_artist(self, mbid: str) -> bool:
        cur = self._db.execute("DELETE FROM artists WHERE mbid=?", (mbid,))
        self._db.commit()
        return cur.rowcount > 0

    def followed_artists(self) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT mbid, name, followed_ts, last_check_ts, monitored,"
            " want_types,"
            " datetime(followed_ts,'unixepoch','localtime') AS followed"
            " FROM artists ORDER BY name COLLATE NOCASE"
        ).fetchall()

    def artist_by_mbid(self, mbid: str) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT mbid, name, followed_ts, last_check_ts, monitored, want_types"
            " FROM artists WHERE mbid=?",
            (mbid,),
        ).fetchone()

    def reset_artist_check(self, mbid: str) -> bool:
        cur = self._db.execute(
            "UPDATE artists SET last_check_ts=0 WHERE mbid=?", (mbid,)
        )
        self._db.commit()
        return cur.rowcount > 0

    def set_artist_option(
        self,
        mbid: str,
        monitored: bool | None = None,
        want_types: str | None = None,
    ) -> bool:
        sets: list[str] = []
        args: list[Any] = []
        if monitored is not None:
            sets.append("monitored=?")
            args.append(1 if monitored else 0)
        if want_types is not None:
            sets.append("want_types=?")
            args.append(want_types)
        if not sets:
            return False
        args.append(mbid)
        cur = self._db.execute(
            f"UPDATE artists SET {', '.join(sets)} WHERE mbid=?", args
        )
        self._db.commit()
        return cur.rowcount > 0

    def artists_due_check(
        self, older_than_ts: int, limit: int
    ) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT mbid, name, followed_ts, want_types FROM artists"
            " WHERE last_check_ts < ? AND monitored=1"
            " ORDER BY last_check_ts LIMIT ?",
            (older_than_ts, limit),
        ).fetchall()

    def mark_artist_checked(self, mbid: str) -> None:
        self._db.execute(
            "UPDATE artists SET last_check_ts=? WHERE mbid=?",
            (int(time.time()), mbid),
        )
        self._db.commit()

    # --- release calendar ---------------------------------------------------

    def upsert_calendar(
        self,
        rgid: str,
        artist_mbid: str,
        artist: str,
        album: str,
        date: str,
        rtype: str,
    ) -> None:
        self._db.execute(
            "INSERT INTO calendar (rgid, artist_mbid, artist, album, date,"
            " rtype, updated_ts) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(rgid) DO UPDATE SET artist=excluded.artist,"
            " album=excluded.album, date=excluded.date, rtype=excluded.rtype,"
            " updated_ts=excluded.updated_ts",
            (rgid, artist_mbid, artist, album, date, rtype, int(time.time())),
        )
        self._db.commit()

    def calendar_rows(self, since: str, until: str) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT rgid, artist, album, date, rtype FROM calendar"
            " WHERE date >= ? AND date <= ? ORDER BY date",
            (since, until),
        ).fetchall()

    def sync_renamed_artist(self, old_name: str, new_name: str, mbid: str) -> int:
        """Update followed artist, canon, and calendar rows after an artist rematch."""
        if not old_name or not new_name:
            return 0
        changed = 0
        old_trim = old_name.strip()
        with self._db.transaction():
            if mbid:
                existing_target = self._db.execute(
                    "SELECT 1 FROM artists WHERE mbid=?", (mbid,)
                ).fetchone()
                if existing_target:
                    changed += self._db.execute(
                        "UPDATE artists SET name=? WHERE mbid=?", (new_name, mbid)
                    ).rowcount
                    changed += self._db.execute(
                        "DELETE FROM artists WHERE (name=? OR TRIM(name)=? COLLATE NOCASE) AND mbid != ?",
                        (old_name, old_trim),
                    ).rowcount
                else:
                    rows = self._db.execute(
                        "SELECT mbid FROM artists WHERE name=? OR TRIM(name)=? COLLATE NOCASE ORDER BY followed_ts ASC",
                        (old_name, old_trim),
                    ).fetchall()
                    if rows:
                        changed += self._db.execute(
                            "UPDATE artists SET mbid=?, name=? WHERE mbid=?",
                            (mbid, new_name, rows[0]["mbid"]),
                        ).rowcount
                        for extra in rows[1:]:
                            changed += self._db.execute(
                                "DELETE FROM artists WHERE mbid=?", (extra["mbid"],)
                            ).rowcount
                self._db.execute(
                    "UPDATE canon SET artist=?, artist_mbid=? WHERE TRIM(artist)=? COLLATE NOCASE OR artist_mbid=?",
                    (new_name, mbid, old_trim or old_name, mbid),
                )
                self._db.execute(
                    "UPDATE calendar SET artist=?, artist_mbid=? WHERE TRIM(artist)=? COLLATE NOCASE OR artist_mbid=?",
                    (new_name, mbid, old_trim or old_name, mbid),
                )
            else:
                changed += self._db.execute(
                    "UPDATE artists SET name=? WHERE name=? OR TRIM(name)=? COLLATE NOCASE",
                    (new_name, old_name, old_trim),
                ).rowcount
        return changed


__all__ = ["ArtistsRepo"]
