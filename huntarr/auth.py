"""Authentication + authorization for the huntarr console.

Layer 2 — uses ``huntarr.db.open_huntarr_db`` and ``huntarr.domain``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from huntarr import domain
from huntarr.db import open_huntarr_db

log = logging.getLogger("huntarr.auth")

ROLES = ("viewer", "operator", "admin")
_RANK = {r: i for i, r in enumerate(ROLES)}

SESSION_COOKIE = "huntarr_session"
SESSION_TTL = 12 * 3600            # plain login
SESSION_TTL_REMEMBER = 30 * 86_400  # "remember me"
SESSION_TOUCH_EVERY = 300           # write last_seen at most this often

MIN_PASSWORD = 8
LOCKOUT_AFTER = 6
LOCKOUT_SECONDS = 300
FAIL_DELAY = 0.3
_MAX_THROTTLE_ENTRIES = 10_000

_REDACT_EXACT = frozenset({"new", "current", "code", "auth_code", "url", "sp_dc"})
_REDACT_SUBSTR = (
    "password", "passwd", "secret", "token", "api_key", "cookie", "authorization",
)


def _should_redact(key: str) -> bool:
    lk = key.lower()
    return lk in _REDACT_EXACT or any(s in lk for s in _REDACT_SUBSTR)

_AUDIT_KEEP = 20_000


class AuthError(Exception):
    """User-facing auth failure (message is safe to return)."""

    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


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


# --------------------------------------------------------------------------
# password hashing
# --------------------------------------------------------------------------

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1

# Every scrypt run pins ~32 MiB (N=2^15, r=8), and unauthenticated logins can
# trigger one each. The cap must be process-wide because the memory is: each
# request opens its own Auth (web.context.Ctx.auth) and the CLI hashes too, so
# no single owner could hold an injected limiter.
HASH_CONCURRENCY = 2
HASH_WAIT_S = 5.0
_HASH_SLOTS = threading.BoundedSemaphore(HASH_CONCURRENCY)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    """scrypt within the process-wide cap; 503 if no slot frees up in time."""
    if not _HASH_SLOTS.acquire(timeout=HASH_WAIT_S):
        raise AuthError("server busy — try again shortly", 503)
    try:
        return hashlib.scrypt(
            password.encode(),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=64 * 1024 * 1024,
            dklen=32,
        )
    finally:
        _HASH_SLOTS.release()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt)}${b64(digest)}"


def needs_rehash(stored: str) -> bool:
    """True when *stored* was not produced with the current scrypt parameters."""
    return not stored.startswith(f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$")


def _rehashed(stored: str, password: str) -> str | None:
    """A current-parameter hash for a just-verified *password* whose *stored*
    hash is outdated; None if up to date or hashing is busy (next login)."""
    if not needs_rehash(stored):
        return None
    try:
        return hash_password(password)
    except AuthError:
        return None


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


_DUMMY_PW_HASH: str | None = None
_DUMMY_LOCK = threading.Lock()


def _dummy_hash() -> str:
    global _DUMMY_PW_HASH
    with _DUMMY_LOCK:
        if _DUMMY_PW_HASH is None:
            _DUMMY_PW_HASH = hash_password("huntarr-constant-time-dummy")
        return _DUMMY_PW_HASH


def check_password_policy(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AuthError(f"password must be at least {MIN_PASSWORD} characters")
    if len(password) > 256:
        raise AuthError("password too long")
    if password.strip() != password:
        raise AuthError("password must not start or end with whitespace")


def check_username(username: str) -> str:
    u = (username or "").strip()
    if not (2 <= len(u) <= 32):
        raise AuthError("username must be 2–32 characters")
    if not all(c.isalnum() or c in "._-" for c in u):
        raise AuthError("username may contain letters, digits, . _ -")
    if u.lower() in ("token", "system", "anonymous"):
        raise AuthError("reserved username")
    return u


# --------------------------------------------------------------------------
# bounded LRU brute-force throttle (evicts expired/oldest; never clears all)
# --------------------------------------------------------------------------

# A record is (failures, last_failure, locked_until). A bucket is locked while
# locked_until lies ahead, and its count starts afresh once its last failure is
# LOCKOUT_SECONDS old. Password checks charge two buckets: (client, subject)
# and, keyed by the bare client (never contains "|"), the client across all
# subjects.
IP_LOCKOUT_AFTER = 30

_fails: OrderedDict[str, tuple[int, float, float]] = OrderedDict()
_fails_lock = threading.Lock()
_TOKEN_SUBJECT = "__ui_token__"
_MAX_SUBJECT_KEY = 64  # longer than any valid username: bounds key memory


def _client_key(ip: str) -> str:
    """A client's throttle identity: an IPv6 client is its /64, the block one
    host can rotate through at will."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network((addr, 64), strict=False))
    return ip


def _throttle_key(ip: str, subject: str) -> str:
    return f"{_client_key(ip)}|{subject.lower()[:_MAX_SUBJECT_KEY]}"


def _evict_if_full(now: float) -> None:
    if len(_fails) < _MAX_THROTTLE_ENTRIES:
        return
    # Reclaim headroom in batches (10%) to avoid O(N) thrashing on every request.
    target_size = max(1, int(_MAX_THROTTLE_ENTRIES * 0.9))
    stale = [k for k, (_n, last, _until) in _fails.items() if now - last >= LOCKOUT_SECONDS]
    for k in stale:
        _fails.pop(k, None)
    if len(_fails) <= target_size:
        return
    non_locked = [k for k, (_n, _last, until) in _fails.items() if until <= now]
    for k in non_locked:
        _fails.pop(k, None)
        if len(_fails) <= target_size:
            return
    while len(_fails) > target_size:
        _fails.popitem(last=False)


def _locked_remaining(key: str, now: float) -> int:
    """Seconds left on *key*'s lock (0 = open). Caller holds ``_fails_lock``."""
    rec = _fails.get(key)
    if rec is None or rec[2] <= now:
        return 0
    _fails.move_to_end(key)
    return max(1, int(rec[2] - now))


def _charge(key: str, limit: int, now: float) -> None:
    """Count one failure; the *limit*-th locks the bucket. Caller holds the lock."""
    rec = _fails.get(key)
    if rec is None:
        _evict_if_full(now)
    n = 1 if rec is None or now - rec[1] >= LOCKOUT_SECONDS else rec[0] + 1
    _fails[key] = (n, now, now + LOCKOUT_SECONDS if n >= limit else 0.0)
    _fails.move_to_end(key)


def _refund(key: str, limit: int) -> None:
    """Undo one ``_charge`` (unlocking below *limit*). Caller holds the lock."""
    rec = _fails.get(key)
    if rec is None:
        return
    n, last, until = rec
    if n <= 1:
        del _fails[key]
    else:
        _fails[key] = (n - 1, last, until if n - 1 >= limit else 0.0)


def _reserve_attempt(ip: str, subject: str) -> None:
    """Charge a failure to both buckets *before* the password is verified.

    Check and charge are one atomic step, so N concurrent wrong guesses can
    never exceed the threshold. Raises 429, charging nothing, while locked.
    """
    key, client = _throttle_key(ip, subject), _client_key(ip)
    now = time.monotonic()
    with _fails_lock:
        rem = max(_locked_remaining(key, now), _locked_remaining(client, now))
        if rem:
            raise AuthError(f"too many attempts — try again in {rem} s", 429)
        _charge(key, LOCKOUT_AFTER, now)
        _charge(client, IP_LOCKOUT_AFTER, now)


def _refund_attempt(ip: str, subject: str) -> None:
    """The attempt reached no verdict (e.g. hashing busy): return its charge."""
    with _fails_lock:
        _refund(_throttle_key(ip, subject), LOCKOUT_AFTER)
        _refund(_client_key(ip), IP_LOCKOUT_AFTER)


def _attempt_succeeded(ip: str, subject: str) -> None:
    """Correct password: forget the subject's failures, return the client charge."""
    with _fails_lock:
        _fails.pop(_throttle_key(ip, subject), None)
        _refund(_client_key(ip), IP_LOCKOUT_AFTER)


def _verify_attempt(ip: str, subject: str, password: str, stored: str | None) -> bool:
    """Verify *password* (dummy hash if *stored* is None) under the throttle.

    The reserved charge stands as the failure unless the caller settles a
    success with ``_attempt_succeeded``; only an attempt that reaches no
    verdict (hashing busy, 503) is refunded here.
    """
    _reserve_attempt(ip, subject)
    try:
        return verify_password(password, _dummy_hash() if stored is None else stored)
    except AuthError:
        _refund_attempt(ip, subject)
        raise


def reserve_token_attempt(ip: str) -> int:
    """Charge a UI-token attempt as a failure *before* it is compared, in one
    atomic step. Returns the seconds left on the lock (nothing charged), or 0."""
    key = _throttle_key(ip, _TOKEN_SUBJECT)
    now = time.monotonic()
    with _fails_lock:
        rem = _locked_remaining(key, now)
        if not rem:
            _charge(key, LOCKOUT_AFTER, now)
        return rem


def clear_token_failure(ip: str) -> None:
    with _fails_lock:
        _fails.pop(_throttle_key(ip, _TOKEN_SUBJECT), None)


# --------------------------------------------------------------------------
# cookie helpers (string-level only)
# --------------------------------------------------------------------------

def parse_cookies(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k:
            out[k] = v
    return out


def session_cookie(
    token: str, max_age: int | None, *, secure: bool = False
) -> str:
    base = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax"
    if secure:
        base += "; Secure"
    if max_age is not None:
        base += f"; Max-Age={int(max_age)}"
    return base


def clear_cookie(*, secure: bool = False) -> str:
    base = f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
    if secure:
        base += "; Secure"
    return base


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
    def __init__(self, db_path: Path):
        self._conn = open_huntarr_db(db_path, timeout=15.0)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Auth":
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

    def user_by_name(self, username: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM users WHERE username=?", (username.strip(),)
        ).fetchone()
        return self._pub(r) if r else None

    def create_first_admin(
        self, username: str, password: str, display: str = ""
    ) -> dict[str, Any]:
        """Atomically create the initial admin user under BEGIN IMMEDIATE."""
        username = check_username(username)
        check_password_policy(password)
        if not self.setup_required:  # cheap refusal before the costly hash
            raise AuthError("setup already completed", 409)
        pw_hash = hash_password(password)
        now = int(time.time())

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
                self._conn.rollback()
                raise AuthError("setup already completed", 409)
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
            raise AuthError("setup already completed", 409) from None
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        log.info("first admin created: %s", username)
        return self.user(cur.lastrowid)  # type: ignore[return-value]

    def create_user(
        self,
        username: str,
        password: str,
        role: str = "viewer",
        display: str = "",
        created_by: str = "",
        must_change_pw: bool = False,
    ) -> dict[str, Any]:
        username = check_username(username)
        check_password_policy(password)
        if role not in ROLES:
            raise AuthError(f"role must be one of {', '.join(ROLES)}")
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
            raise AuthError("username already exists", 409) from None
        self._conn.commit()
        log.info("user created: %s (%s) by %s", username, role, created_by or "setup")
        return self.user(cur.lastrowid)  # type: ignore[return-value]

    def update_user(
        self,
        user_id: int,
        *,
        role: str | None = None,
        display: str | None = None,
        disabled: bool | None = None,
    ) -> dict[str, Any]:
        if role is not None and role not in ROLES:
            raise AuthError("bad role")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            u = self.user(user_id)
            if not u:
                raise AuthError("unknown user", 404)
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
        return self.user(user_id)  # type: ignore[return-value]

    def delete_user(self, user_id: int) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            u = self.user(user_id)
            if not u:
                raise AuthError("unknown user", 404)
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
            raise AuthError("that would leave no active admin", 409)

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
            raise AuthError("unknown user", 404)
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
        ip: str = "",
    ) -> None:
        subject = f"__pw__:{user_id}"
        r = self._conn.execute(
            "SELECT pw FROM users WHERE id=?", (user_id,)
        ).fetchone()
        pw_ok = _verify_attempt(ip, subject, current or "", r["pw"] if r else None)
        if not r or not pw_ok:
            time.sleep(FAIL_DELAY)
            raise AuthError("current password is wrong", 403)
        _attempt_succeeded(ip, subject)
        if current == new:
            raise AuthError("new password must differ")
        self.set_password(user_id, new, keep_session=keep_session)

    # ---- login / sessions --------------------------------------------------

    def authenticate(
        self,
        username: str,
        password: str,
        *,
        ip: str = "",
        ua: str = "",
        remember: bool = False,
    ) -> tuple[Principal, str, int | None]:
        """Timing- and oracle-resistant login. Returns ``(principal, raw_token, max_age)``."""
        username = (username or "").strip()
        r = self._conn.execute(
            "SELECT * FROM users WHERE username=?", (username,)
        ).fetchone()
        pw_ok = _verify_attempt(ip, username, password or "", r["pw"] if r else None)
        if not r or not pw_ok or r["disabled"]:
            time.sleep(FAIL_DELAY)
            raise AuthError("invalid credentials", 401)

        _attempt_succeeded(ip, username)
        upgraded_pw = _rehashed(r["pw"], password)
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        ttl = SESSION_TTL_REMEMBER if remember else SESSION_TTL
        sid = _tok_hash(token)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # A password change or disable since the check above wins: no session.
            cur = self._conn.execute(
                "SELECT pw, disabled FROM users WHERE id=?", (r["id"],)
            ).fetchone()
            if cur is None or cur["pw"] != r["pw"] or cur["disabled"]:
                raise AuthError("invalid credentials", 401)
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

    def principal_for_token(
        self, token: str, *, ip: str = "", lifetime: int
    ) -> Principal | None:
        """Resolve a session cookie. Activity slides ``expires_ts``, but never
        past ``created_ts + lifetime`` (the absolute session lifetime, s)."""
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
        if not r:
            return None
        deadline = r["session_created_ts"] + lifetime
        if min(r["expires_ts"], deadline) <= now or r["disabled"]:
            return None
        if now - r["last_seen_ts"] > SESSION_TOUCH_EVERY:
            ttl = SESSION_TTL_REMEMBER if r["remember"] else SESSION_TTL
            self._conn.execute(
                "UPDATE sessions SET last_seen_ts=?, expires_ts=?, ip=? WHERE id=?",
                (now, min(now + ttl, deadline), ip[:64], sid),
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
            raise AuthError("bad session id")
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

    # ---- audit ---------------------------------------------------------------

    def audit(
        self,
        user: Principal | None,
        action: str,
        target: str = "",
        detail: str = "",
        ip: str = "",
        ok: bool = True,
    ) -> None:
        """Append an audit row. Best-effort: the action it records has already
        happened, so a failed write is logged, never raised to the caller."""
        try:
            cur = self._conn.execute(
                "INSERT INTO audit (ts, user, role, action, target, detail, ip, ok)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    int(time.time()),
                    user.username if user else "anonymous",
                    user.role if user else "",
                    action[:120],
                    target[:200],
                    detail[:600],
                    ip[:64],
                    int(ok),
                ),
            )
            if (cur.lastrowid or 0) % 200 == 0:
                self._conn.execute(
                    "DELETE FROM audit WHERE id NOT IN"
                    " (SELECT id FROM audit ORDER BY id DESC LIMIT ?)",
                    (_AUDIT_KEEP,),
                )
            self._conn.commit()
        except sqlite3.Error:
            log.exception("audit write failed: %s %s", action[:120], target[:200])
            if self._conn.in_transaction:
                self._conn.rollback()

    def audit_rows(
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


def token_principal() -> Principal:
    return Principal(0, "token", "API token", "admin", "token", "")


@dataclass
class Perm:
    role: str = "operator"
    audit: bool = True
    fields: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_public(self) -> bool:
        return self.role == "public"


__all__ = [
    "Auth",
    "AuthError",
    "FAIL_DELAY",
    "HASH_CONCURRENCY",
    "HASH_WAIT_S",
    "IP_LOCKOUT_AFTER",
    "LOCKOUT_AFTER",
    "LOCKOUT_SECONDS",
    "MIN_PASSWORD",
    "Perm",
    "Principal",
    "ROLES",
    "SESSION_COOKIE",
    "SESSION_TTL",
    "SESSION_TTL_REMEMBER",
    "SetupToken",
    "check_password_policy",
    "check_username",
    "clear_cookie",
    "clear_token_failure",
    "hash_password",
    "needs_rehash",
    "parse_cookies",
    "reserve_token_attempt",
    "session_cookie",
    "summarize_body",
    "target_of",
    "token_principal",
    "verify_password",
]
