"""Opening an up-to-date ``music_scout.db`` takes no write lock (review R2 MINOR-A).

A process's first ``open_music_scout_db`` runs the column migrations. When no
column is missing, that must stay read-only: every pass child, CLI job and
``docker exec`` would otherwise queue behind whichever writer is busy, and
fail with "database is locked" once ``busy_timeout`` ran out.
"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from music_scout.infra import db


class OpenWhileAWriterHoldsTheLock(unittest.TestCase):
    def test_first_open_of_a_migrated_db_does_not_wait_for_the_writer(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(db.reset_schema_cache)
        path = Path(tmp.name) / "music_scout.db"
        db.open_music_scout_db(path).close()
        writer = sqlite3.connect(path, timeout=0)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE jobs SET title=title")
        self.addCleanup(writer.rollback)
        db.reset_schema_cache()
        try:
            db.open_music_scout_db(path, timeout=0.2).close()
        except sqlite3.OperationalError as exc:
            self.fail(f"R2 MINOR-A: first open of a migrated DB waited on the writer: {exc}")

    def test_a_migrator_that_loses_the_race_rechecks_under_the_lock(self) -> None:
        """Another process adds the column between the unlocked check and the
        write lock: the loser must re-read, not add it a second time."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(db.reset_schema_cache)
        path = Path(tmp.name) / "music_scout.db"
        db.open_music_scout_db(path).close()
        con = sqlite3.connect(path)
        con.execute("ALTER TABLE jobs DROP COLUMN finalize_error")
        con.commit()
        con.close()
        db.reset_schema_cache()
        rival = sqlite3.connect(path, timeout=0, isolation_level=None)
        self.addCleanup(rival.close)
        rival.execute("BEGIN IMMEDIATE")
        checked = threading.Event()
        real_missing = db._missing_columns

        def spy(conn):
            missing = real_missing(conn)
            checked.set()
            return missing

        errors: list[Exception] = []

        def first_open():
            try:
                db.open_music_scout_db(path, timeout=5).close()
            except sqlite3.Error as exc:
                errors.append(exc)

        with mock.patch.object(db, "_missing_columns", side_effect=spy):
            opener = threading.Thread(target=first_open)
            opener.start()
            self.assertTrue(checked.wait(5), "the opener never ran its unlocked check")
            rival.execute("ALTER TABLE jobs ADD COLUMN finalize_error TEXT NOT NULL DEFAULT ''")
            rival.execute("COMMIT")
            opener.join(5)
        self.assertFalse(opener.is_alive())
        self.assertEqual(errors, [], "the losing migrator added the column twice")


if __name__ == "__main__":
    unittest.main()
