"""A first open waits for another process's first open (R3 NIT-5).

Two processes create ``huntarr.db`` together. One's switch to WAL is refused
while the other is switching to WAL itself: its header write is a
rollback-journal write transaction holding RESERVED. The refusal comes at
once, without consulting busy_timeout, since waiting could deadlock. The
open retries the switch until its own timeout.
"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from huntarr import db


class FirstOpenRace(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "huntarr.db"
        db.reset_schema_cache()
        self.addCleanup(db.reset_schema_cache)
        # The other process's first open, while it is switching to WAL itself:
        # its header write is a rollback-journal write transaction holding
        # RESERVED, as BEGIN IMMEDIATE on this brand-new database does.
        self.other = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.addCleanup(self.other.close)
        self.assertEqual(self.other.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        self.other.execute("BEGIN IMMEDIATE")

    def _other_commits_after(self, delay_s: float) -> None:
        """The other open commits *delay_s* from now, or at once on teardown."""
        teardown = threading.Event()

        def commit() -> None:
            teardown.wait(delay_s)
            self.other.execute("COMMIT")

        committer = threading.Thread(target=commit)
        committer.start()
        self.addCleanup(committer.join, 5)
        self.addCleanup(teardown.set)

    def test_the_switch_to_wal_waits_for_the_other_open_to_commit(self) -> None:
        self._other_commits_after(0.1)
        try:
            conn = db.open_huntarr_db(self.path, timeout=5)
        except sqlite3.OperationalError as exc:
            self.fail(f"R3 NIT-5: a first open failed beside another one: {exc}")
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            conn.close()

    def test_the_switch_gives_up_at_its_timeout(self) -> None:
        self._other_commits_after(2.0)
        started = time.monotonic()
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            db.open_huntarr_db(self.path, timeout=0.3)
        self.assertGreaterEqual(time.monotonic() - started, 0.3, "gave up before its timeout")


if __name__ == "__main__":
    unittest.main()
