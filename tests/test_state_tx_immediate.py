"""State transactions take the write lock up front, so read-then-write survives a concurrent writer."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from music_scout.data.repos.base import StateDB
from music_scout.infra.db import reset_schema_cache


class ReadThenWriteTransactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "music_scout.db"

    def tearDown(self) -> None:
        reset_schema_cache()
        self._tmp.cleanup()

    def test_read_then_write_survives_concurrent_commit(self) -> None:
        """DATA-7: a deferred BEGIN fails at once with 'database is locked' when another
        connection commits between the transaction's first read and its first write."""
        a = StateDB(self.path)
        b_done = threading.Event()
        b_errors: list[Exception] = []

        def other_writer() -> None:
            b = StateDB(self.path)
            try:
                b.execute("INSERT INTO meta(key, value) VALUES ('web', '1')")
                b.commit()
            except sqlite3.Error as exc:
                b_errors.append(exc)
            finally:
                b.close()
                b_done.set()

        writer = threading.Thread(target=other_writer)
        a_error: sqlite3.Error | None = None
        try:
            with a.transaction():
                a.execute("SELECT COUNT(*) FROM meta").fetchone()
                writer.start()
                b_done.wait(0.2)
                a.execute("INSERT INTO meta(key, value) VALUES ('pass', '1')")
        except sqlite3.OperationalError as exc:
            a_error = exc
        finally:
            writer.join(5)
        try:
            self.assertIsNone(a_error, f"DATA-7: read-then-write transaction failed: {a_error}")
            self.assertEqual(b_errors, [], "DATA-7: the concurrent writer must wait, not fail")
            keys = {r[0] for r in a.execute("SELECT key FROM meta")}
            self.assertTrue({"web", "pass"} <= keys, f"DATA-7: both writes must land, got {keys}")
        finally:
            a.close()


if __name__ == "__main__":
    unittest.main()
