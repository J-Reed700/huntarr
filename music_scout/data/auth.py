"""Authentication + authorization for the Music Scout console: users and
sessions, and the first-run setup token.

Layer 2 — delegates all SQLite persistence to ``music_scout.repos.auth.AuthRepo``.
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

from music_scout.core import domain
from music_scout.core.refusal import Refusal, Refused
from music_scout.data.repos.auth import AuthRepo
from music_scout.infra.db import open_music_scout_db
from music_scout.infra.passwords import (
    check_password_policy,
    hash_password,
    rehashed,
    verify_attempt,
)
from music_scout.infra.throttle import Throttle

log = logging.getLogger("music_scout.auth")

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


class SetupToken:
    """One-time secret required to create the first admin."""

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


class Auth:
    def __init__(
        self,
        db_path: Path,
        *,
        session_lifetime: int | None = None,
        repo: AuthRepo | None = None,
    ):
        self._repo = (
            repo
            if repo is not None
            else AuthRepo(db_path, timeout=15.0, open_fn=open_music_scout_db)
        )
        self._lifetime = session_lifetime
        if session_lifetime is not None:
            try:
                self._repo.clamp_session_expiry(session_lifetime)
            except BaseException:
                self._repo.close()
                raise

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._repo.conn

    def _session_ttl(self, remember: bool) -> int:
        ttl = _SESSION_TTL_REMEMBER if remember else _SESSION_TTL
        return ttl if self._lifetime is None else min(ttl, self._lifetime)

    def close(self) -> None:
        self._repo.close()

    def __enter__(self) -> Auth:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def user_count(self) -> int:
        return self._repo.user_count()

    @property
    def setup_required(self) -> bool:
        return self.user_count() == 0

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
        out = []
        for r in self._repo.list_users_with_sessions(int(time.time())):
            d = self._pub(r)
            d["sessions"] = r["sessions"]
            out.append(d)
        return out

    def user(self, user_id: int) -> dict[str, Any] | None:
        r = self._repo.get_user(user_id)
        return self._pub(r) if r else None

    def _written_user(self, user_id: int) -> dict[str, Any]:
        u = self.user(user_id)
        if u is None:
            raise Refused(Refusal.NOT_FOUND, "unknown user")
        return u

    def user_by_name(self, username: str) -> dict[str, Any] | None:
        r = self._repo.get_user_by_username(username.strip())
        return self._pub(r) if r else None

    def create_first_admin(
        self, username: str, password: str, display: str = ""
    ) -> dict[str, Any]:
        """Atomically create the initial admin user under BEGIN IMMEDIATE."""
        username = _check_username(username)
        check_password_policy(password)
        if not self.setup_required:
            raise Refused(Refusal.CONFLICT, "setup already completed")
        new_id = self._repo.insert_first_admin(
            username=username,
            display=(display or "").strip()[:64],
            pw_hash=hash_password(password),
            now=int(time.time()),
        )
        if new_id is None:
            raise Refused(Refusal.CONFLICT, "setup already completed")
        log.info("first admin created: %s", username)
        return self._written_user(new_id)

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
        new_id = self._repo.insert_user(
            username=username,
            display=(display or "").strip()[:64],
            role=role,
            pw_hash=hash_password(password),
            now=int(time.time()),
            must_change_pw=must_change_pw,
            created_by=created_by,
        )
        if new_id is None:
            raise Refused(Refusal.CONFLICT, "username already exists")
        log.info("user created: %s (%s) by %s", username, role, created_by or "setup")
        return self._written_user(new_id)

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
        with self._repo.transaction():
            u = self.user(user_id)
            if not u:
                raise Refused(Refusal.NOT_FOUND, "unknown user")
            if role is not None and u["role"] == "admin" and role != "admin":
                self._ensure_not_last_admin(user_id)
            if disabled and u["role"] == "admin":
                self._ensure_not_last_admin(user_id)
            if role is None and display is None and disabled is None:
                return u
            self._repo.apply_user_update(
                user_id,
                role=role,
                display=display.strip()[:64] if display is not None else None,
                disabled=disabled,
                now=int(time.time()),
            )
        return self._written_user(user_id)

    def delete_user(self, user_id: int) -> None:
        with self._repo.transaction():
            u = self.user(user_id)
            if not u:
                raise Refused(Refusal.NOT_FOUND, "unknown user")
            if u["role"] == "admin":
                self._ensure_not_last_admin(user_id)
            self._repo.delete_user_and_sessions(user_id)
        log.info("user deleted: %s", u["username"])

    def _ensure_not_last_admin(self, user_id: int) -> None:
        if self._repo.count_other_active_admins(user_id) == 0:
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
        self._repo.set_password_and_sessions(
            user_id,
            pw_hash=hash_password(new),
            must_change=must_change,
            now=int(time.time()),
            keep_session=keep_session,
        )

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
        stored_pw = self._repo.get_password_hash(user_id)
        pw_ok = verify_attempt(throttle, ip, subject, current or "", stored_pw)
        if stored_pw is None or not pw_ok:
            time.sleep(FAIL_DELAY)
            raise Refused(Refusal.DENIED, "current password is wrong")
        throttle.attempt_succeeded(ip, subject)
        if current == new:
            raise Refused(Refusal.INVALID, "new password must differ")
        self.set_password(user_id, new, keep_session=keep_session)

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
        """Timing- and oracle-resistant login."""
        username = (username or "").strip()
        r = self._repo.get_user_by_username(username)
        pw_ok = verify_attempt(throttle, ip, username, password or "", r["pw"] if r else None)
        if not r or not pw_ok or r["disabled"]:
            time.sleep(FAIL_DELAY)
            raise Refused(Refusal.UNAUTHENTICATED, "invalid credentials")

        throttle.attempt_succeeded(ip, username)
        upgraded_pw = rehashed(r["pw"], password)
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        ttl = self._session_ttl(remember)
        sid = _tok_hash(token)
        if not self._repo.complete_login(
            user_id=r["id"],
            expected_pw=r["pw"],
            upgraded_pw=upgraded_pw,
            sid=sid,
            now=now,
            ttl=ttl,
            remember=remember,
            ua=ua[:200],
            ip=ip[:64],
        ):
            raise Refused(Refusal.UNAUTHENTICATED, "invalid credentials")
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
        if not token:
            return None
        sid = _tok_hash(token)
        now = int(time.time())
        r = self._repo.session_user_for_sid(sid)
        if not r or r["expires_ts"] <= now or r["disabled"]:
            return None
        if now - r["last_seen_ts"] > _SESSION_TOUCH_EVERY:
            renewed = now + self._session_ttl(bool(r["remember"]))
            if self._lifetime is not None:
                renewed = min(renewed, r["session_created_ts"] + self._lifetime)
            self._repo.touch_session(sid, now=now, renewed=renewed, ip=ip[:64])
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
        self._repo.delete_session(session_id)

    def revoke_session(
        self, session_id_prefix: str, user_id: int | None = None
    ) -> int:
        if len(session_id_prefix) < 8:
            raise Refused(Refusal.INVALID, "bad session id")
        return self._repo.revoke_session_prefix(session_id_prefix, user_id=user_id)

    def revoke_all(self, user_id: int, except_session: str = "") -> int:
        return self._repo.revoke_all_sessions(user_id, except_session=except_session)

    def sessions(self, user_id: int, current: str = "") -> list[dict[str, Any]]:
        rows = self._repo.active_sessions(user_id, int(time.time()))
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
