"""Admission control for the UI server: counted slots with a total cap and a
per-key cap.

Layer 5 — stdlib only. The server holds four: open connections (keyed by
TCP peer), requests (keyed by client, held for the whole request), handlers
running at once (no key; released before the response is written) and
refusals draining unread input (no key).
"""
from __future__ import annotations

import threading


class Admission:
    """Counts slots held, in total and per key, and refuses past either cap.

    ``total`` bounds all slots, ``per_key`` each key's; None leaves that bound
    off. A holder ``exempt`` from the per-key bound (a trusted reverse proxy
    carries many clients) still counts toward the total.
    """

    def __init__(self, total: int | None, per_key: int | None):
        self._total = total
        self._per_key = per_key
        self._lock = threading.Lock()
        self._held = 0
        self._by_key: dict[str, int] = {}

    def admit(self, key: str = "", *, exempt: bool = False) -> bool:
        with self._lock:
            n = self._by_key.get(key, 0)
            if self._total is not None and self._held >= self._total:
                return False
            if not exempt and self._per_key is not None and n >= self._per_key:
                return False
            self._held += 1
            self._by_key[key] = n + 1
            return True

    def release(self, key: str = "") -> None:
        with self._lock:
            self._held -= 1
            n = self._by_key[key] - 1
            if n:
                self._by_key[key] = n
            else:
                del self._by_key[key]

    def held(self, key: str | None = None) -> int:
        """Slots held in all (no *key*) or by *key*."""
        with self._lock:
            return self._held if key is None else self._by_key.get(key, 0)


__all__ = ["Admission"]
