"""A state DB written by the base release (f3384de) needs both schema
migrations on its first open: the job-outbox columns (WP-C) and the
want-sources upgrade (WP-E). They run in the one write transaction the
open commits, so the upgrade either lands whole or not at all."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.infra import db

_BASE_SCHEMA = Path(__file__).with_name("base_f3384de_schema.sql").read_text(encoding="utf-8")


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


class BaseDbUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(db.reset_schema_cache)
        self.path = Path(self.tmp.name) / "music_scout.db"
        con = sqlite3.connect(self.path)
        con.executescript(_BASE_SCHEMA)
        con.execute(
            "INSERT INTO wants (spotify_album_id, artist, album, source, status,"
            " created_ts, updated_ts) VALUES ('sp-1', 'A', 'Alb', 'saved_albums', 'wanted', 1, 1)"
        )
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

    def _raw(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path)
        self.addCleanup(con.close)
        return con

    def test_first_open_runs_both_migrations(self) -> None:
        db.open_music_scout_db(self.path).close()
        con = self._raw()
        self.assertNotIn("source", _columns(con, "wants"), "the want-sources upgrade did not run")
        self.assertEqual(
            con.execute("SELECT kind FROM want_sources").fetchall(), [("saved_albums",)],
            "the legacy label did not become a source link",
        )
        self.assertEqual(
            dict(con.execute("SELECT id, finalize_state FROM jobs").fetchall()),
            {"j_done": "done", "j_todo": "pending"},
            "the job-outbox migration did not backfill finalized legacy jobs",
        )

    def test_a_crash_in_the_want_sources_upgrade_undoes_the_column_migration(self) -> None:
        with mock.patch.object(db, "_rekey_by_title", side_effect=RuntimeError("crash")), \
             self.assertRaises(RuntimeError):
            db.open_music_scout_db(self.path).close()
        con = self._raw()
        self.assertIn("source", _columns(con, "wants"))
        self.assertNotIn("finalize_state", _columns(con, "jobs"),
                         "the column migration committed apart from the want-sources upgrade")
        con.close()
        db.reset_schema_cache()
        db.open_music_scout_db(self.path).close()
        con = self._raw()
        self.assertEqual(
            dict(con.execute("SELECT id, finalize_state FROM jobs").fetchall()),
            {"j_done": "done", "j_todo": "pending"},
        )
        self.assertNotIn("source", _columns(con, "wants"))


if __name__ == "__main__":
    unittest.main()
