"""The finalization-outbox migration is atomic (review R1 MINOR-1, DATA-6).

Adding ``finalize_state`` and backfilling it from the legacy
``meta.finalized_ts`` stamp must land together. A crash in between would
otherwise leave every legacy row ``pending``: the scheduler would re-run
old removal/undo finalizers, and the backfill (tied to adding the column)
would never run again.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.infra import db

_LEGACY_JOBS = (
    "CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,"
    " argv TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'run', runner TEXT NOT NULL,"
    " exec_id TEXT, pid INTEGER, log TEXT NOT NULL, status TEXT NOT NULL,"
    " exit_code INTEGER, started_ts INTEGER NOT NULL, finished_ts INTEGER,"
    " meta TEXT NOT NULL DEFAULT '{}', origin TEXT NOT NULL DEFAULT 'ui')"
)


class OutboxMigrationCrash(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(db.reset_schema_cache)
        self.path = Path(self.tmp.name) / "music_scout.db"
        con = sqlite3.connect(self.path)
        con.execute(_LEGACY_JOBS)
        for job_id, meta in (("j_done", {"op": "remove", "finalized_ts": 5}),
                             ("j_todo", {"op": "remove"})):
            con.execute(
                "INSERT INTO jobs(id, kind, title, argv, runner, log, status, started_ts, meta)"
                " VALUES(?, 'library', 't', '[]', 'beets', 'x', 'ok', 1, ?)",
                (job_id, json.dumps(meta)),
            )
        con.commit()
        con.close()
        db.reset_schema_cache()

    def test_crash_between_alter_and_backfill_keeps_legacy_rows_done(self) -> None:
        """R1 MINOR-1: a migration that dies mid-way is redone in full on reopen."""
        crash = {("jobs", "finalize_state"): "SELECT crash_mid_migration()"}
        with mock.patch.dict(db._COLUMN_BACKFILLS, crash), \
             self.assertRaises(sqlite3.OperationalError):
            db.open_music_scout_db(self.path).close()
        db.reset_schema_cache()
        con = db.open_music_scout_db(self.path)
        try:
            states = dict(con.execute("SELECT id, finalize_state FROM jobs").fetchall())
        finally:
            con.close()
        self.assertEqual(states, {"j_done": "done", "j_todo": "pending"},
                         "R1 MINOR-1: finalized legacy rows left pending after a crash")


if __name__ == "__main__":
    unittest.main()
