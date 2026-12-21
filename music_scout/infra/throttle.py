"""Bounded brute-force throttle for sign-in passwords and the UI token.

Layer 1 — uses ``music_scout.netaddr``.

A record is (failures, last_failure, locked_until). A bucket is locked while
locked_until lies ahead, and its count starts afresh once its last failure is
LOCKOUT_SECONDS old. Password checks charge two buckets: (client, subject)
and, keyed by the bare client (never contains "|"), the client across all
subjects. UI-token checks charge (client, token) and, while the configured
token is shorter than UI_TOKEN_MIN_LENGTH, one bucket for every client
together, so rotating addresses buys no extra guesses at a short token.

A Throttle holds the buckets; the UI server owns one and passes it to every
check. The table is a bounded LRU that evicts open entries, oldest first, and
never a live lockout: a table holding only lockouts refuses a new key until
one of them expires.
"""
from __future__ import annotations

import hmac
import threading
import time
from collections import OrderedDict

from music_scout.core.netaddr import client_key

LOCKOUT_AFTER = 6
LOCKOUT_SECONDS = 300
IP_LOCKOUT_AFTER = 30
UI_TOKEN_LOCKOUT_AFTER = 60  # wrong UI tokens from all clients per LOCKOUT_SECONDS
UI_TOKEN_MIN_LENGTH = 32  # shorter tokens are warned about and throttled across clients
_MAX_THROTTLE_ENTRIES = 10_000

_TOKEN_SUBJECT = "__ui_token__"
_TOKEN_ALL_CLIENTS = f"*|{_TOKEN_SUBJECT}"  # no client key is "*"
_NEVER_EVICTED = frozenset({_TOKEN_ALL_CLIENTS})  # a flood of new keys must not reset it
_MAX_SUBJECT_KEY = 64  # longer than any valid username: bounds key memory


def _throttle_key(ip: str, subject: str) -> str:
    return f"{client_key(ip)}|{subject.lower()[:_MAX_SUBJECT_KEY]}"


class Throttle:
    """The failure buckets of one server, behind one lock."""

    def __init__(self) -> None:
        self._fails: OrderedDict[str, tuple[int, float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def _room_for(self, keys: set[str], now: float) -> int:
        """0 when *keys* fit in the table, else the seconds until one may.

        Evicts open entries, oldest first, down to 90% so a full table is not
        rescanned on every request; a pinned one goes only once its count has
        aged out. A live lockout is never evicted: forgetting it would buy its
        client fresh guesses. Caller holds ``_lock``."""
        fails = self._fails
        needed = len(keys - fails.keys())
        if len(fails) + needed <= _MAX_THROTTLE_ENTRIES:
            return 0
        target = min(int(_MAX_THROTTLE_ENTRIES * 0.9), _MAX_THROTTLE_ENTRIES - needed)
        for k, (_n, last, until) in list(fails.items()):
            if len(fails) <= target:
                break
            if until <= now and (k not in _NEVER_EVICTED or now - last >= LOCKOUT_SECONDS):
                del fails[k]
        if len(fails) + needed <= _MAX_THROTTLE_ENTRIES:
            return 0
        soonest = min((until for _n, _last, until in fails.values() if until > now), default=now)
        return max(1, int(soonest - now))

    def _locked_remaining(self, key: str, now: float) -> int:
        """Seconds left on *key*'s lock (0 = open). Caller holds ``_lock``."""
        rec = self._fails.get(key)
        if rec is None or rec[2] <= now:
            return 0
        self._fails.move_to_end(key)
        return max(1, int(rec[2] - now))

    def _charge(self, key: str, limit: int, now: float) -> None:
        """Count one failure; the *limit*-th locks the bucket. The caller holds
        the lock and has made room (``_room_for``)."""
        rec = self._fails.get(key)
        n = 1 if rec is None or now - rec[1] >= LOCKOUT_SECONDS else rec[0] + 1
        self._fails[key] = (n, now, now + LOCKOUT_SECONDS if n >= limit else 0.0)
        self._fails.move_to_end(key)

    def _refund(self, key: str, limit: int) -> None:
        """Undo one ``_charge`` (unlocking below *limit*). Caller holds the lock."""
        rec = self._fails.get(key)
        if rec is None:
            return
        n, last, until = rec
        if n <= 1:
            del self._fails[key]
        else:
            self._fails[key] = (n - 1, last, until if n - 1 >= limit else 0.0)

    def reserve_attempt(self, ip: str, subject: str) -> int:
        """Charge a failure to both buckets *before* the password is verified.

        Check and charge are one atomic step, so N concurrent wrong guesses can
        never exceed the threshold. While a bucket is locked, or the table has
        no room to count the attempt, nothing is charged and the seconds to wait
        are returned; 0 means charged.
        """
        key, client = _throttle_key(ip, subject), client_key(ip)
        now = time.monotonic()
        with self._lock:
            rem = max(self._locked_remaining(key, now), self._locked_remaining(client, now))
            rem = rem or self._room_for({key, client}, now)
            if not rem:
                self._charge(key, LOCKOUT_AFTER, now)
                self._charge(client, IP_LOCKOUT_AFTER, now)
            return rem

    def refund_attempt(self, ip: str, subject: str) -> None:
        """The attempt reached no verdict (e.g. hashing busy): return its charge."""
        with self._lock:
            self._refund(_throttle_key(ip, subject), LOCKOUT_AFTER)
            self._refund(client_key(ip), IP_LOCKOUT_AFTER)

    def attempt_succeeded(self, ip: str, subject: str) -> None:
        """Correct password: forget the subject's failures, return the client charge."""
        with self._lock:
            self._fails.pop(_throttle_key(ip, subject), None)
            self._refund(client_key(ip), IP_LOCKOUT_AFTER)

    def verify_ui_token(self, ip: str, supplied: str, expected: str) -> tuple[bool, bool]:
        """Check a supplied MUSIC_SCOUT_UI_TOKEN under the throttle: ``(matched,
        locked)``. Lock check, comparison and charge are one atomic step, so
        concurrent guesses cannot overshoot a threshold and concurrent correct
        tokens are never refused. While a bucket it charges is locked, nothing
        is compared, nor while the table has no room to count a failure.

        The client's own bucket always applies. A token shorter than
        UI_TOKEN_MIN_LENGTH could be guessed by spreading attempts over many
        addresses, so its failures also count in one bucket for all clients. A
        longer one cannot be, and that bucket would only let anyone lock the
        token out for everyone."""
        buckets = [(_throttle_key(ip, _TOKEN_SUBJECT), LOCKOUT_AFTER)]
        if len(expected) < UI_TOKEN_MIN_LENGTH:
            buckets.append((_TOKEN_ALL_CLIENTS, UI_TOKEN_LOCKOUT_AFTER))
        now = time.monotonic()
        with self._lock:
            if any(self._locked_remaining(key, now) for key, _limit in buckets):
                return False, True
            if self._room_for({key for key, _limit in buckets}, now):
                return False, True
            if expected and hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
                self._fails.pop(buckets[0][0], None)
                return True, False
            for key, limit in buckets:
                self._charge(key, limit, now)
            return False, False


__all__ = [
    "IP_LOCKOUT_AFTER",
    "LOCKOUT_AFTER",
    "LOCKOUT_SECONDS",
    "UI_TOKEN_LOCKOUT_AFTER",
    "UI_TOKEN_MIN_LENGTH",
    "Throttle",
]
