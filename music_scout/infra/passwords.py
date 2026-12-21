"""Passwords: scrypt hashing under a process-wide cap, the rehash policy, the
password policy, and a password check charged to a brute-force throttle.
Each refuses with ``refusal.Refused``, as the whole auth stack does.

Layer 1 — uses ``music_scout.throttle``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading

from music_scout.core.refusal import Refusal, Refused
from music_scout.infra.throttle import Throttle

_MIN_PASSWORD = 8
_MAX_PASSWORD = 256


_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1

# Every scrypt run pins ~32 MiB (N=2^15, r=8), and unauthenticated logins can
# trigger one each. The cap must be process-wide because the memory is: each
# request opens its own Auth (web.context.Ctx.auth) and the CLI hashes too, so
# no single owner could hold an injected limiter.
_HASH_CONCURRENCY = 2
HASH_WAIT_S = 5.0
_HASH_SLOTS = threading.BoundedSemaphore(_HASH_CONCURRENCY)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    """scrypt within the process-wide cap; UNAVAILABLE if no slot frees up in time."""
    if not _HASH_SLOTS.acquire(timeout=HASH_WAIT_S):
        raise Refused(Refusal.UNAVAILABLE, "server busy — try again shortly")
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
    """True when *stored* is not scrypt or any of its parameters is weaker than
    the current ones. A hash no weaker in any parameter is kept as it is, so
    a stronger one is never downgraded; a mixed one (a parameter above the
    current value, another below) is brought to the current parameters."""
    try:
        algo, n, r, p, _salt, _digest = stored.split("$")
        params = (int(n), int(r), int(p))
    except ValueError:
        return True
    current = (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    return algo != "scrypt" or any(have < want for have, want in zip(params, current, strict=True))


def rehashed(stored: str, password: str) -> str | None:
    """A current-parameter hash for a just-verified *password* whose *stored*
    hash is outdated; None if up to date or hashing is busy (next login)."""
    if not needs_rehash(stored):
        return None
    try:
        return hash_password(password)
    except Refused:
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
            _DUMMY_PW_HASH = hash_password("music-scout-constant-time-dummy")
        return _DUMMY_PW_HASH


def check_password_policy(password: str) -> None:
    if len(password) < _MIN_PASSWORD:
        raise Refused(Refusal.INVALID, f"password must be at least {_MIN_PASSWORD} characters")
    if len(password) > _MAX_PASSWORD:
        raise Refused(Refusal.INVALID, "password too long")
    if password.strip() != password:
        raise Refused(Refusal.INVALID, "password must not start or end with whitespace")


def verify_attempt(
    throttle: Throttle, ip: str, subject: str, password: str, stored: str | None
) -> bool:
    """Verify *password* (dummy hash if *stored* is None) under *throttle*.

    The reserved charge stands as the failure unless the caller settles a
    success with ``throttle.attempt_succeeded``; only an attempt that reaches
    no verdict (hashing busy) is refunded here.
    """
    rem = throttle.reserve_attempt(ip, subject)
    if rem:
        raise Refused(Refusal.OVER_QUOTA, f"too many attempts — try again in {rem} s")
    if len(password) > _MAX_PASSWORD:
        return False    # no account has one this long: refuse it unhashed
    try:
        return verify_password(password, _dummy_hash() if stored is None else stored)
    except Refused:
        throttle.refund_attempt(ip, subject)
        raise


__all__ = [
    "check_password_policy",
    "hash_password",
    "rehashed",
    "verify_attempt",
]
