"""Download-bundle registry repository.

Layer 2 — one row per bundle; the bundle itself is a JSON object, the shape
``music_scout.downloads`` owns. Writes go through ``StateDB``'s transactions, so
the web server's builder and any other process never lose each other's edits.
"""
from __future__ import annotations

import json

from music_scout.data.repos.base import StateDB


class BundlesRepo:
    """The bundles ``music_scout.downloads`` builds, oldest first."""

    def __init__(self, db: StateDB) -> None:
        self._db = db

    def all(self) -> list[dict]:
        return [
            json.loads(r[0])
            for r in self._db.execute("SELECT bundle FROM download_bundles ORDER BY created_ts, id")
        ]

    def get(self, bid: str) -> dict | None:
        row = self._db.execute("SELECT bundle FROM download_bundles WHERE id=?", (bid,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, bundle: dict) -> None:
        self._db.execute(
            "INSERT INTO download_bundles (id, created_ts, bundle) VALUES (?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET created_ts=excluded.created_ts, bundle=excluded.bundle",
            (bundle["id"], int(bundle.get("created_ts") or 0), json.dumps(bundle)),
        )

    def add_missing(self, bundle: dict) -> None:
        """Add *bundle* unless one with its id exists."""
        self._db.execute(
            "INSERT OR IGNORE INTO download_bundles (id, created_ts, bundle) VALUES (?,?,?)",
            (bundle["id"], int(bundle.get("created_ts") or 0), json.dumps(bundle)),
        )

    def delete(self, bid: str) -> None:
        self._db.execute("DELETE FROM download_bundles WHERE id=?", (bid,))


__all__ = ["BundlesRepo"]
