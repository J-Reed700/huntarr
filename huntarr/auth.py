"""Authentication + authorization for the huntarr console: users and
sessions, and the first-run setup token.

Layer 2 — uses ``huntarr.db.open_huntarr_db``, ``huntarr.domain``,
``huntarr.passwords`` and ``huntarr.throttle``.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from huntarr import domain
from huntarr.db import inserted_id, open_huntarr_db
from huntarr.passwords import (
    check_password_policy,
    hash_password,
    rehashed,
    verify_attempt,
)
from huntarr.refusal import Refusal, Refused
from huntarr.throttle import Throttle

log = logging.getLogger("huntarr.auth")

ROLES = ("viewer", "operator", "admin")
_RANK = {r: i for i, r in enumerate(ROLES)}

_SESSION_TTL = 12 * 3600            # plain login
_SESSION_TTL_REMEMBER = 30 * 86_400  # "remember me"
_SESSION_TOUCH_EVERY = 300           # write last_seen at most this often

FAIL_DELAY = 0.3


@dataclass(frozen=True)
class Principal:
    """Who is making the request. ``via`` is cookie | token."""
    id: int
    username: str
    display: str
    role: str
    via: str = "cookie"
    session_id: str = ""
    must_change_pw: bool = False

    def can(self, role: str) -> bool:
        return _RANK.get(self.role, -1) >= _RANK.get(role, 99)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "display": self.display,
            "role": self.role,
            "via": self.via,
            "must_change_pw": self.must_change_pw,
        }


def _check_username(username: str) -> str:
    u = (username or "").strip()
    if not (2 <= len(u) <= 32):
        raise Refused(Refusal.INVALID, "username must be 2–32 characters")
    if not all(c.isalnum() or c in "._-" for c in u):
        raise Refused(Refusal.INVALID, "username may contain letters, digits, . _ -")
    if u.lower() in ("token", "system", "anonymous"):
        raise Refused(Refusal.INVALID, "reserved username")
    return u


def _tok_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --------------------------------------------------------------------------
# first-run setup token
# --------------------------------------------------------------------------


class SetupToken:
    """One-time secret required to create the first admin.

    Defeats DNS rebinding during first run: a hostile page can reach the port
    but can read neither the server log nor this 0600 file. The file is the
    single source of truth for whoever issues or checks the token.
    """

    FILENAME = "setup-token"

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / self.FILENAME

    def issue(self) -> str:
        token = secrets.token_urlsafe(32)
        domain.atomic_write_text(self.path, token + "\n", mode=0o600)
        return token

    def matches(self, supplied: str) -> bool:
        try:
            expected = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return False
        return bool(expected) and hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        )

    def discard(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("could not remove %s: %s", self.path, exc)


# --------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------


class Auth:
    def __init__(self, db_path: Path, *, session_lifetime: int | None = None):
        """*session_lifetime*: the absolute session lifetime in seconds
        (HUNTARR_SESSION_LIFETIME_DAYS). When given, every stored expiry is
        held to ``created + lifetime`` on open, and new and renewed sessions
        never outlive it, so the stored expiry alone says when a session ends.
        None (tools that mint no sessions) leaves stored expiries as they are.
        """
        self._conn = open_huntarr_db(db_path, timeout=15.0)
        self._lifetime = session_lifetime
        if session_lifetime is not None:
            try:
                self._clamp_session_expiry()
            except BaseException:  # e.g. "database is locked": no caller holds it to close
                self._conn.close()
                raise

    def _clamp_session_expiry(self) -> None:
        """Hold stored expiries to the lifetime, which may have been lowered
        since the sessions were made. Writes only when one needs it."""
        over = "expires_ts > created_ts + ?"
        if self._conn.execute(
            f"SELECT 1 FROM sessions WHERE {over} LIMIT 1", (self._lifetime,)
        ).fetchone():
            self._conn.execute(
                f"UPDATE sessions SET expires_ts = created_ts + ? WHERE {over}",
                (self._lifetime, self._lifetime),
            )
            self._conn.commit()

    def _session_ttl(self, remember: bool) -> int:
        ttl = _SESSION_TTL_REMEMBER if remember else _SESSION_TTL
        return ttl if self._lifetime is None else min(ttl, self._lifetime)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Auth:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ---- state ---------------------------------------------------------------

    def user_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    @property
    def setup_required(self) -> bool:
        return self.user_count() == 0

    # ---- users ---------------------------------------------------------------

    @staticmethod
    def _pub(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "username": r["username"],
            "display": r["display"],
            "role": r["role"],
            "created_ts": r["created_ts"],
            "updated_ts": r["updated_ts"],
            "last_login_ts": r["last_login_ts"],
            "disabled": bool(r["disabled"]),
            "must_change_pw": bool(r["must_change_pw"]),
            "created_by": r["created_by"],
        }

    def users(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT u.*, (SELECT COUNT(*) FROM sessions s WHERE s.user_id=u.id"
            " AND s.expires_ts > ?) AS sessions FROM users u"
            " ORDER BY CASE u.role WHEN 'admin' THEN 0 WHEN 'operator' THEN 1"
            " ELSE 2 END, u.username COLLATE NOCASE",
            (int(time.time()),),
        ).fetchall()
        out = []
        for r in rows:
            d = self._pub(r)
            d["sessions"] = r["sessions"]
            out.append(d)
        return out

    def user(self, user_id: int) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return self._pub(r) if r else None

    def _written_user(self, user_id: int) -> dict[str, Any]:
        """The user this connection just wrote, read back; gone only if
        another connection deleted it in between."""
        u = self.user(user_id)
        if u is None:
            raise Refused(Refusal.NOT_FOUND, "unknown user")
        return u

    def user_by_name(self, username: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM users WHERE username=?", (username.strip(),)
        ).fetchone()
        return self._pub(r) if r else None

    def create_first_admin(
        self, username: str, password: str, display: str = ""
    ) -> dict[str, Any]:
        """Atomically create the initial admin user under BEGIN IMMEDIATE."""
        username = _check_username(username)
        check_password_policy(password)
        if not self.setup_required:  # cheap refusal before the costly hash
            raise Refused(Refusal.CONFLICT, "setup already completed")
        pw_hash = hash_password(password)
        now = int(time.time())

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
                self._conn.rollback()
                raise Refused(Refusal.CONFLICT, "setup already completed")
            cur = self._conn.execute(
                "INSERT INTO users (username, display, role, pw, created_ts,"
                " updated_ts, must_change_pw, created_by)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    username,
                    (display or "").strip()[:64],
                    "admin",
                    pw_hash,
                    now,
                    now,
                    0,
                    "setup",
                ),
            )
            self._conn.commit()
        except sqlite3.IntegrityError:
            self._conn.rollback()
            raise Refused(Refusal.CONFLICT, "setup already completed") from None
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        log.info("first admin created: %s", username)
        return self._written_user(inserted_id(cur))

    def create_user(
        self,
        username: str,
        password: str,
        role: str = "viewer",
        display: str = "",
        created_by: str = "",
        must_change_pw: bool = False,
    ) -> dict[str, Any]:
        username = _check_username(username)
        check_password_policy(password)
        if role not in ROLES:
            raise Refused(Refusal.INVALID, f"role must be one of {', '.join(ROLES)}")
        now = int(time.time())
        pw_hash = hash_password(password)
        try:
            cur = self._conn.execute(
                "INSERT INTO users (username, display, role, pw, created_ts,"
                " updated_ts, must_change_pw, created_by) VALUES (?,?,?,?,?,?,?,?)",
                (
                    username,
                    (display or "").strip()[:64],
                    role,
                    pw_hash,
                    now,
                    now,
                    int(must_change_pw),
                    created_by,
                ),
            )
        except sqlite3.IntegrityError:
            self._conn.rollback()  # the INSERT opened a write transaction
            raise Refused(Refusal.CONFLICT, "username already exists") from None
        self._conn.commit()
        log.info("user created: %s (%s) by %s", username, role, created_by or "setup")
        return self._written_user(inserted_id(cur))

    def update_user(
        self,
        user_id: int,
        *,
        role: str | None = None,
        display: str | None = None,
        disabled: bool | None = None,
    ) -> dict[str, Any]:
        if role is not None and role not in ROLES:
            raise Refused(Refusal.INVALID, "bad role")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            u = self.user(user_id)
            if not u:
                raise Refused(Refusal.NOT_FOUND, "unknown user")
            sets: list[str] = []
            args: list[Any] = []
            if role is not None:
                if u["role"] == "admin" and role != "admin":
                    self._ensure_not_last_admin(user_id)
                sets.append("role=?")
                args.append(role)
            if display is not None:
                sets.append("display=?")
                args.append(display.strip()[:64])
            if disabled is not None:
                if disabled and u["role"] == "admin":
                    self._ensure_not_last_admin(user_id)
                sets.append("disabled=?")
                args.append(int(disabled))
            if not sets:
                self._conn.rollback()
                return u
            sets.append("updated_ts=?")
            args.append(int(time.time()))
            args.append(user_id)
            self._conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", args)
            if disabled:
                self._conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            self._conn.commit()
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        return self._written_user(user_id)

    def delete_user(self, user_id: int) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            u = self.user(user_id)
            if not u:
                raise Refused(Refusal.NOT_FOUND, "unknown user")
            if u["role"] == "admin":
                self._ensure_not_last_admin(user_id)
            self._conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            self._conn.execute("DELETE FROM users WHERE id=?", (user_id,))
            self._conn.commit()
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        log.info("user deleted: %s", u["username"])

    def _ensure_not_last_admin(self, user_id: int) -> None:
        n = self._conn.execute(
            "SELECT COUNT(*) FROM users WHERE role='admin' AND disabled=0 AND id!=?",
            (user_id,),
        ).fetchone()[0]
        if n == 0:
            raise Refused(Refusal.CONFLICT, "that would leave no active admin")

    def set_password(
        self,
        user_id: int,
        new: str,
        *,
        must_change: bool = False,
        keep_session: str = "",
    ) -> None:
        check_password_policy(new)
        if not self.user(user_id):
            raise Refused(Refusal.NOT_FOUND, "unknown user")
        try:
            self._conn.execute(
                "UPDATE users SET pw=?, must_change_pw=?, updated_ts=? WHERE id=?",
                (hash_password(new), int(must_change), int(time.time()), user_id),
            )
            if keep_session:
                self._conn.execute(
                    "DELETE FROM sessions WHERE user_id=? AND id!=?",
                    (user_id, keep_session),
                )
            else:
                self._conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            self._conn.commit()
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise

    def change_own_password(
        self,
        user_id: int,
        current: str,
        new: str,
        keep_session: str,
        *,
        throttle: Throttle,
        ip: str = "",
    ) -> None:
        subject = f"__pw__:{user_id}"
        r = self._conn.execute(
            "SELECT pw FROM users WHERE id=?", (user_id,)
        ).fetchone()
        pw_ok = verify_attempt(throttle, ip, subject, current or "", r["pw"] if r else None)
        if not r or not pw_ok:
            time.sleep(FAIL_DELAY)
            raise Refused(Refusal.DENIED, "current password is wrong")
        throttle.attempt_succeeded(ip, subject)
        if current == new:
            raise Refused(Refusal.INVALID, "new password must differ")
        self.set_password(user_id, new, keep_session=keep_session)

    # ---- login / sessions --------------------------------------------------

    def authenticate(
        self,
        username: str,
        password: str,
        *,
        throttle: Throttle,
        ip: str = "",
        ua: str = "",
        remember: bool = False,
    ) -> tuple[Principal, str, int | None]:
        """Timing- and oracle-resistant login. Returns ``(principal, raw_token, max_age)``."""
        username = (username or "").strip()
        r = self._conn.execute(
            "SELECT * FROM users WHERE username=?", (username,)
        ).fetchone()
        pw_ok = verify_attempt(throttle, ip, username, password or "", r["pw"] if r else None)
        if not r or not pw_ok or r["disabled"]:
            time.sleep(FAIL_DELAY)
            raise Refused(Refusal.UNAUTHENTICATED, "invalid credentials")

        throttle.attempt_succeeded(ip, username)
        upgraded_pw = rehashed(r["pw"], password)
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        ttl = self._session_ttl(remember)  # so the cookie's Max-Age is the stored expiry
        sid = _tok_hash(token)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # A password change or disable since the check above wins: no session.
            cur = self._conn.execute(
                "SELECT pw, disabled FROM users WHERE id=?", (r["id"],)
            ).fetchone()
            if cur is None or cur["pw"] != r["pw"] or cur["disabled"]:
                raise Refused(Refusal.UNAUTHENTICATED, "invalid credentials")
            if upgraded_pw:
                self._conn.execute(
                    "UPDATE users SET pw=? WHERE id=?", (upgraded_pw, r["id"])
                )
            self._conn.execute(
                "INSERT INTO sessions (id, user_id, created_ts, last_seen_ts, expires_ts,"
                " remember, ua, ip) VALUES (?,?,?,?,?,?,?,?)",
                (sid, r["id"], now, now, now + ttl, int(remember), ua[:200], ip[:64]),
            )
            self._conn.execute(
                "UPDATE users SET last_login_ts=? WHERE id=?", (now, r["id"])
            )
            self._conn.execute("DELETE FROM sessions WHERE expires_ts <= ?", (now,))
            self._conn.commit()
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        p = Principal(
            r["id"],
            r["username"],
            r["display"],
            r["role"],
            "cookie",
            sid,
            bool(r["must_change_pw"]),
        )
        return p, token, (ttl if remember else None)

    def principal_for_token(self, token: str, *, ip: str = "") -> Principal | None:
        """Resolve a session cookie against its stored expiry. Activity slides
        the expiry, never past the session's absolute lifetime."""
        if not token:
            return None
        sid = _tok_hash(token)
        now = int(time.time())
        r = self._conn.execute(
            "SELECT s.id AS sid, s.created_ts AS session_created_ts, s.last_seen_ts,"
            " s.expires_ts, s.remember, u.*"
            " FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id=?",
            (sid,),
        ).fetchone()
        if not r or r["expires_ts"] <= now or r["disabled"]:
            return None
        if now - r["last_seen_ts"] > _SESSION_TOUCH_EVERY:
            renewed = now + self._session_ttl(bool(r["remember"]))
            if self._lifetime is not None:
                renewed = min(renewed, r["session_created_ts"] + self._lifetime)
            self._conn.execute(
                "UPDATE sessions SET last_seen_ts=?, expires_ts=?, ip=? WHERE id=?",
                (now, renewed, ip[:64], sid),
            )
            self._conn.commit()
        return Principal(
            r["id"],
            r["username"],
            r["display"],
            r["role"],
            "cookie",
            sid,
            bool(r["must_change_pw"]),
        )

    def logout(self, session_id: str) -> None:
        self._conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        self._conn.commit()

    def revoke_session(
        self, session_id_prefix: str, user_id: int | None = None
    ) -> int:
        if len(session_id_prefix) < 8:
            raise Refused(Refusal.INVALID, "bad session id")
        sql = "DELETE FROM sessions WHERE id LIKE ? ESCAPE '\\'"
        args: list[Any] = [domain.escape_like(session_id_prefix) + "%"]
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(user_id)
        cur = self._conn.execute(sql, args)
        self._conn.commit()
        return cur.rowcount

    def revoke_all(self, user_id: int, except_session: str = "") -> int:
        cur = self._conn.execute(
            "DELETE FROM sessions WHERE user_id=? AND id!=?",
            (user_id, except_session),
        )
        self._conn.commit()
        return cur.rowcount

    def sessions(self, user_id: int, current: str = "") -> list[dict[str, Any]]:
        now = int(time.time())
        rows = self._conn.execute(
            "SELECT * FROM sessions WHERE user_id=? AND expires_ts > ?"
            " ORDER BY last_seen_ts DESC",
            (user_id, now),
        ).fetchall()
        return [
            {
                "id": r["id"][:12],
                "created_ts": r["created_ts"],
                "last_seen_ts": r["last_seen_ts"],
                "expires_ts": r["expires_ts"],
                "remember": bool(r["remember"]),
                "ua": r["ua"],
                "ip": r["ip"],
                "current": r["id"] == current,
            }
            for r in rows
        ]


def token_principal() -> Principal:
    return Principal(0, "token", "API token", "admin", "token", "")


__all__ = [
    "ROLES",
    "Auth",
    "Principal",
    "SetupToken",
    "token_principal",
]
