"""SQLite repository for ``users`` and ``sessions`` tables (Layer 2).

Isolates all authentication SQL queries and transaction handling from password
hashing, throttling, and principal policy in ``music_scout.auth``.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from music_scout.core import domain
from music_scout.infra.db import inserted_id, open_music_scout_db


class AuthRepo:
    """All ``users`` and ``sessions`` table SQL operations."""

    def __init__(
        self,
        db_path: Path,
        *,
        timeout: float = 15.0,
        open_fn: Callable[..., sqlite3.Connection] | None = None,
    ) -> None:
        opener = open_fn if open_fn is not None else open_music_scout_db
        self.conn: sqlite3.Connection = opener(db_path, timeout=timeout)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def clamp_session_expiry(self, lifetime: int) -> None:
        over = "expires_ts > created_ts + ?"
        if self.conn.execute(
            f"SELECT 1 FROM sessions WHERE {over} LIMIT 1", (lifetime,)
        ).fetchone():
            self.conn.execute(
                f"UPDATE sessions SET expires_ts = created_ts + ? WHERE {over}",
                (lifetime, lifetime),
            )
            self.conn.commit()

    def user_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def list_users_with_sessions(self, now: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT u.*, (SELECT COUNT(*) FROM sessions s WHERE s.user_id=u.id"
                " AND s.expires_ts > ?) AS sessions FROM users u"
                " ORDER BY CASE u.role WHEN 'admin' THEN 0 WHEN 'operator' THEN 1"
                " ELSE 2 END, u.username COLLATE NOCASE",
                (now,),
            ).fetchall()
        )

    def get_user(self, user_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

    def get_user_by_username(self, username: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM users WHERE username=?", (username,)
        ).fetchone()

    def get_password_hash(self, user_id: int) -> str | None:
        r = self.conn.execute("SELECT pw FROM users WHERE id=?", (user_id,)).fetchone()
        return str(r["pw"]) if r is not None else None

    def count_other_active_admins(self, user_id: int) -> int:
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM users WHERE role='admin' AND disabled=0 AND id!=?",
                (user_id,),
            ).fetchone()[0]
        )

    def insert_first_admin(
        self,
        *,
        username: str,
        display: str,
        pw_hash: str,
        now: int,
    ) -> int | None:
        """Atomically insert the first admin user; returns new ID or None if conflict."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
                self.conn.rollback()
                return None
            cur = self.conn.execute(
                "INSERT INTO users (username, display, role, pw, created_ts,"
                " updated_ts, must_change_pw, created_by)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (username, display, "admin", pw_hash, now, now, 0, "setup"),
            )
            self.conn.commit()
            return inserted_id(cur)
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return None
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def insert_user(
        self,
        *,
        username: str,
        display: str,
        role: str,
        pw_hash: str,
        now: int,
        must_change_pw: bool,
        created_by: str,
    ) -> int | None:
        """Insert a user row; returns new ID or None on username collision."""
        try:
            cur = self.conn.execute(
                "INSERT INTO users (username, display, role, pw, created_ts,"
                " updated_ts, must_change_pw, created_by) VALUES (?,?,?,?,?,?,?,?)",
                (
                    username,
                    display,
                    role,
                    pw_hash,
                    now,
                    now,
                    int(must_change_pw),
                    created_by,
                ),
            )
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return None
        self.conn.commit()
        return inserted_id(cur)

    def apply_user_update(
        self,
        user_id: int,
        *,
        role: str | None = None,
        display: str | None = None,
        disabled: bool | None = None,
        now: int,
    ) -> None:
        sets: list[str] = []
        args: list[Any] = []
        if role is not None:
            sets.append("role=?")
            args.append(role)
        if display is not None:
            sets.append("display=?")
            args.append(display)
        if disabled is not None:
            sets.append("disabled=?")
            args.append(int(disabled))
        if not sets:
            return
        sets.append("updated_ts=?")
        args.append(now)
        args.append(user_id)
        self.conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", args)
        if disabled:
            self.conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def delete_user_and_sessions(self, user_id: int) -> None:
        self.conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        self.conn.execute("DELETE FROM users WHERE id=?", (user_id,))

    def set_password_and_sessions(
        self,
        user_id: int,
        *,
        pw_hash: str,
        must_change: bool,
        now: int,
        keep_session: str = "",
    ) -> None:
        try:
            self.conn.execute(
                "UPDATE users SET pw=?, must_change_pw=?, updated_ts=? WHERE id=?",
                (pw_hash, int(must_change), now, user_id),
            )
            if keep_session:
                self.conn.execute(
                    "DELETE FROM sessions WHERE user_id=? AND id!=?",
                    (user_id, keep_session),
                )
            else:
                self.conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def complete_login(
        self,
        *,
        user_id: int,
        expected_pw: str,
        upgraded_pw: str | None,
        sid: str,
        now: int,
        ttl: int,
        remember: bool,
        ua: str,
        ip: str,
    ) -> bool:
        """Atomically re-verify password hash/enabled status and mint a session."""
        with self.transaction():
            cur = self.conn.execute(
                "SELECT pw, disabled FROM users WHERE id=?", (user_id,)
            ).fetchone()
            if cur is None or cur["pw"] != expected_pw or cur["disabled"]:
                return False
            if upgraded_pw:
                self.conn.execute(
                    "UPDATE users SET pw=? WHERE id=?", (upgraded_pw, user_id)
                )
            self.conn.execute(
                "INSERT INTO sessions (id, user_id, created_ts, last_seen_ts, expires_ts,"
                " remember, ua, ip) VALUES (?,?,?,?,?,?,?,?)",
                (sid, user_id, now, now, now + ttl, int(remember), ua, ip),
            )
            self.conn.execute(
                "UPDATE users SET last_login_ts=? WHERE id=?", (now, user_id)
            )
            self.conn.execute("DELETE FROM sessions WHERE expires_ts <= ?", (now,))
            return True

    def session_user_for_sid(self, sid: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT s.id AS sid, s.created_ts AS session_created_ts, s.last_seen_ts,"
            " s.expires_ts, s.remember, u.*"
            " FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id=?",
            (sid,),
        ).fetchone()

    def touch_session(self, sid: str, *, now: int, renewed: int, ip: str) -> None:
        self.conn.execute(
            "UPDATE sessions SET last_seen_ts=?, expires_ts=?, ip=? WHERE id=?",
            (now, renewed, ip, sid),
        )
        self.conn.commit()

    def delete_session(self, session_id: str) -> None:
        self.conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        self.conn.commit()

    def revoke_session_prefix(
        self, session_id_prefix: str, user_id: int | None = None
    ) -> int:
        sql = "DELETE FROM sessions WHERE id LIKE ? ESCAPE '\\'"
        args: list[Any] = [domain.escape_like(session_id_prefix) + "%"]
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(user_id)
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur.rowcount

    def revoke_all_sessions(self, user_id: int, except_session: str = "") -> int:
        cur = self.conn.execute(
            "DELETE FROM sessions WHERE user_id=? AND id!=?",
            (user_id, except_session),
        )
        self.conn.commit()
        return cur.rowcount

    def active_sessions(self, user_id: int, now: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM sessions WHERE user_id=? AND expires_ts > ?"
                " ORDER BY last_seen_ts DESC",
                (user_id, now),
            ).fetchall()
        )


__all__ = ["AuthRepo"]
