"""A write that fails half way must not be committed by the next transaction.

The state connection used Python's implicit transactions: a mutator's first
write opened one, so when its second write raised (record_grab: the attempt
count bumped, the attempts row refused), the first stayed pending, and the next
``transaction()`` saw a transaction already open, skipped its BEGIN IMMEDIATE
and committed the partial write. A write made outside any transaction
(``link_source``) likewise sat uncommitted until someone else committed."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from music_scout.data.state import MusicScoutState


class FailedWriteIsNotCommittedLaterTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name) / "music_scout.db"
        self.st = MusicScoutState(self.path)
        self.addCleanup(self.st.close)
        self.st.db.execute(
            "INSERT INTO wants (spotify_album_id, artist, album, created_ts, updated_ts)"
            " VALUES ('sp:1', 'A', 'Alb', 0, 0)"
        )
        self.st.db.conn.commit()
        self.want_id = self.st.wants.want_id_by_key("sp:1")

    def _other(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        self.addCleanup(conn.close)
        return conn

    def test_partial_record_grab_is_not_committed_by_the_next_transaction(self) -> None:
        self.st.db.execute(
            "CREATE TEMP TRIGGER refuse BEFORE INSERT ON attempts"
            " BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        with self.assertRaises(sqlite3.DatabaseError):
            self.st.grabs.record_grab(self.want_id, "peer", "dir")
        self.st.db.execute("DROP TRIGGER temp.refuse")
        with self.st.transaction():
            self.st.events.set_meta("unrelated", "1")
        attempts = self._other().execute(
            "SELECT attempts FROM wants WHERE id=?", (self.want_id,)
        ).fetchone()[0]
        self.assertEqual(attempts, 0)

    def test_a_write_outside_a_transaction_is_committed_at_once(self) -> None:
        self.st.sources.link_source(self.want_id, "spotify", "saved", "Saved albums")
        rows = self._other().execute(
            "SELECT COUNT(*) FROM want_sources WHERE want_id=?", (self.want_id,)
        ).fetchone()[0]
        self.assertEqual(rows, 1)


if __name__ == "__main__":
    unittest.main()
