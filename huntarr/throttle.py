"""Bounded brute-force throttle for sign-in passwords and the UI token.

Layer 1 — uses ``huntarr.netaddr``.

A record is (failures, last_failure, locked_until). A bucket is locked while
locked_until lies ahead, and its count starts afresh once its last failure is
LOCKOUT_SECONDS old. Password checks charge two buckets: (client, subject)
and, keyed by the bare client (never contains "|"), the client across all
subjects. UI-token checks charge (client, token) and, while the configured
token is shorter than UI_TOKEN_MIN_LENGTH, one bucket for every client
together, so rotating addresses buys no extra guesses at a short token.

The buckets are process-wide: each request opens its own Auth and the CLI
checks passwords too, so no single owner could hold them. The table is a
bounded LRU that evicts expired and oldest entries, never clears them all.
"""
from __future__ import annotations

import hmac
import threading
import time
from collections import OrderedDict

from huntarr.netaddr import client_key

LOCKOUT_AFTER = 6
LOCKOUT_SECONDS = 300
IP_LOCKOUT_AFTER = 30
UI_TOKEN_LOCKOUT_AFTER = 60  # wrong UI tokens from all clients per LOCKOUT_SECONDS
UI_TOKEN_MIN_LENGTH = 32  # shorter tokens are warned about and throttled across clients
_MAX_THROTTLE_ENTRIES = 10_000

_fails: OrderedDict[str, tuple[int, float, float]] = OrderedDict()
_fails_lock = threading.Lock()
_TOKEN_SUBJECT = "__ui_token__"
_TOKEN_ALL_CLIENTS = f"*|{_TOKEN_SUBJECT}"  # no client key is "*"
_NEVER_EVICTED = frozenset({_TOKEN_ALL_CLIENTS})  # a flood of new keys must not reset it
_MAX_SUBJECT_KEY = 64  # longer than any valid username: bounds key memory


def _throttle_key(ip: str, subject: str) -> str:
    return f"{client_key(ip)}|{subject.lower()[:_MAX_SUBJECT_KEY]}"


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
    non_locked = [
        k for k, (_n, _last, until) in _fails.items() if until <= now and k not in _NEVER_EVICTED
    ]
    for k in non_locked:
        _fails.pop(k, None)
        if len(_fails) <= target_size:
            return
    oldest = [k for k in _fails if k not in _NEVER_EVICTED]
    for k in oldest[: len(_fails) - target_size]:
        del _fails[k]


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


def reserve_attempt(ip: str, subject: str) -> int:
    """Charge a failure to both buckets *before* the password is verified.

    Check and charge are one atomic step, so N concurrent wrong guesses can
    never exceed the threshold. While a bucket is locked nothing is charged,
    and the seconds left on its lock are returned; 0 means charged.
    """
    key, client = _throttle_key(ip, subject), client_key(ip)
    now = time.monotonic()
    with _fails_lock:
        rem = max(_locked_remaining(key, now), _locked_remaining(client, now))
        if not rem:
            _charge(key, LOCKOUT_AFTER, now)
            _charge(client, IP_LOCKOUT_AFTER, now)
        return rem


def refund_attempt(ip: str, subject: str) -> None:
    """The attempt reached no verdict (e.g. hashing busy): return its charge."""
    with _fails_lock:
        _refund(_throttle_key(ip, subject), LOCKOUT_AFTER)
        _refund(client_key(ip), IP_LOCKOUT_AFTER)


def attempt_succeeded(ip: str, subject: str) -> None:
    """Correct password: forget the subject's failures, return the client charge."""
    with _fails_lock:
        _fails.pop(_throttle_key(ip, subject), None)
        _refund(client_key(ip), IP_LOCKOUT_AFTER)


def verify_ui_token(ip: str, supplied: str, expected: str) -> tuple[bool, bool]:
    """Check a supplied HUNTARR_UI_TOKEN under the throttle: ``(matched,
    locked)``. Lock check, comparison and charge are one atomic step, so
    concurrent guesses cannot overshoot a threshold and concurrent correct
    tokens are never refused. While a bucket it charges is locked, nothing
    is compared.

    The client's own bucket always applies. A token shorter than
    UI_TOKEN_MIN_LENGTH could be guessed by spreading attempts over many
    addresses, so its failures also count in one bucket for all clients. A
    longer one cannot be, and that bucket would only let anyone lock the
    token out for everyone."""
    buckets = [(_throttle_key(ip, _TOKEN_SUBJECT), LOCKOUT_AFTER)]
    if len(expected) < UI_TOKEN_MIN_LENGTH:
        buckets.append((_TOKEN_ALL_CLIENTS, UI_TOKEN_LOCKOUT_AFTER))
    now = time.monotonic()
    with _fails_lock:
        if any(_locked_remaining(key, now) for key, _limit in buckets):
            return False, True
        if expected and hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            _fails.pop(buckets[0][0], None)
            return True, False
        for key, limit in buckets:
            _charge(key, limit, now)
        return False, False


__all__ = [
    "IP_LOCKOUT_AFTER",
    "LOCKOUT_AFTER",
    "LOCKOUT_SECONDS",
    "UI_TOKEN_LOCKOUT_AFTER",
    "UI_TOKEN_MIN_LENGTH",
    "attempt_succeeded",
    "refund_attempt",
    "reserve_attempt",
    "verify_ui_token",
]
