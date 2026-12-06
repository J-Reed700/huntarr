"""A first open waits for another process's first open (R3 NIT-5).

Two processes create ``huntarr.db`` together. One's switch to WAL is refused
while the other is switching to WAL itself: its header write is a
rollback-journal write transaction holding RESERVED. The refusal comes at
once, without consulting busy_timeout, since waiting could deadlock. The
open retries the switch until its own timeout.
"""
from __future__ import annotations

import os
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


class OnlyALockedSwitchIsRetried(unittest.TestCase):
    """R4-5: a switch refused for any reason but a lock is a fault, and fails
    at once rather than at the timeout."""

    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "huntarr.db"
        db.reset_schema_cache()
        self.addCleanup(db.reset_schema_cache)

    def _fails_at_once(self, error: type[sqlite3.Error], message: str) -> None:
        started = time.monotonic()
        with self.assertRaisesRegex(error, message):
            db.open_huntarr_db(self.path, timeout=5)
        self.assertLess(time.monotonic() - started, 1,
                        "R4-5: a switch refused for a reason other than a lock was retried")

    @unittest.skipIf(os.geteuid() == 0, "root can write a read-only file")
    def test_a_read_only_database_fails_at_once(self) -> None:
        made = sqlite3.connect(self.path)
        made.execute("CREATE TABLE t (x)")   # a database, still in rollback-journal mode
        made.commit()
        made.close()
        self.path.chmod(0o444)
        self.addCleanup(self.path.chmod, 0o644)
        self._fails_at_once(sqlite3.OperationalError, "readonly")

    def test_a_file_that_is_not_a_database_fails_at_once(self) -> None:
        """Its DatabaseError is not an OperationalError, so the retry never
        sees it; the read-only case above is the one a looser retry fails."""
        self.path.write_bytes(b"this is not a database\n" * 200)
        self._fails_at_once(sqlite3.DatabaseError, "not a database")


if __name__ == "__main__":
    unittest.main()
