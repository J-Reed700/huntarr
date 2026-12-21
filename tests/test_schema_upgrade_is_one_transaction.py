"""One migration runner.

Every change the state DB's schema needs is a step in one ordered list, run by one
runner: no write lock when no step is needed; otherwise one ``BEGIN IMMEDIATE``, a
re-check, the backup a destructive step asks for, the needed steps in order, one commit.

A base-era DB (the f3384de schema) needs every step but the finalization-ledger fold,
whose ledger came later. Its upgrade lands whole or not at all, a crash at any point
reopens to the state a clean upgrade reaches, and reopening an upgraded DB runs nothing.
"""
from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from music_scout.infra import db

_REPO = Path(__file__).resolve().parents[1]
_BASE_SCHEMA = Path(__file__).with_name("base_f3384de_schema.sql").read_text(encoding="utf-8")

_BASE_ROWS = """
INSERT INTO playlists (spotify_id, name, hunt, last_seen_ts) VALUES ('pl-road', 'Road Trip', 1, 1);
INSERT INTO sp_tracks (track_id, title, artist, album, album_id) VALUES ('t1', 'Song', 'X', 'Album X', 'alb-x');
INSERT INTO sp_playlist_tracks (playlist_id, track_id) VALUES ('pl-road', 't1');
INSERT INTO wants (spotify_album_id, artist, album, source, status, created_ts, updated_ts) VALUES
    ('alb-x', 'X', 'Album X', 'playlist:Road Trip', 'wanted', 1, 1),
    ('sp-saved', 'S', 'Saved', 'saved_albums', 'wanted', 1, 1),
    ('gapfill:beets:1', 'G', 'Gap', 'gapfill', 'skipped', 1, 1),
    ('manual:a|b', 'A', 'B (Deluxe)', 'manual', 'wanted', 1, 1);
INSERT INTO events (ts, kind, detail) VALUES (1, 'automation', 'gapfill paused (1 wants parked)');
"""

# Set from the clock by the upgrade itself, so two clean upgrades differ in them.
_VOLATILE_COLUMNS = {("paused_programs", "paused_ts")}

# Statements that change the DB (the PRAGMAs a connection sets change nothing stored).
_WRITES = ("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE", "DROP", "REPLACE")

# os._exit as each of these starts: before any step, inside each step, before the commit.
_CRASH_POINTS = (
    "BEGIN IMMEDIATE",
    "ADD COLUMN",
    "UPDATE jobs SET finalize_state",
    "CREATE TABLE IF NOT EXISTS want_sources",
    "INSERT OR IGNORE INTO want_sources",
    "DROP COLUMN source",
    "idx_wants_ident_rgid",
    "COMMIT",
)

_CRASHING_OPEN = """
import os, sys
from pathlib import Path
from music_scout.infra import db

point = sys.argv[2]
connect = db._connect_rw

def crashing(path, timeout):
    conn = connect(path, timeout)
    conn.set_trace_callback(lambda sql: os._exit(70) if point in sql else None)
    return conn

db._connect_rw = crashing
db.open_music_scout_db(Path(sys.argv[1])).close()
"""


def _base_db(path: Path) -> None:
    """A state DB as the f3384de release left it: in WAL mode, as that release set it."""
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(_BASE_SCHEMA + _BASE_ROWS)
    for job_id, meta in (("j_done", {"op": "remove", "finalized_ts": 5}), ("j_todo", {"op": "remove"})):
        con.execute(
            "INSERT INTO jobs(id, kind, title, argv, runner, log, status, started_ts, meta)"
            " VALUES(?, 'library', 't', '[]', 'beets', 'x', 'ok', 1, ?)",
            (job_id, json.dumps(meta)),
        )
    con.commit()
    con.close()


def _dump(path: Path) -> list:
    """Schema and rows, in a stable order, without the upgrade's clock readings."""
    con = sqlite3.connect(path)
    try:
        schema = con.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        out: list = [schema]
        for _, table, _ in (s for s in schema if s[0] == "table"):
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")
                    if (table, r[1]) not in _VOLATILE_COLUMNS]
            rows = con.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
            out.append((table, cols, sorted(rows, key=repr)))
        return out
    finally:
        con.close()


def _verb(sql: str) -> str:
    code = " ".join(line for line in sql.splitlines() if not line.lstrip().startswith("--")).split()
    return code[0].upper() if code else ""


def _traced_open(path: Path) -> list[str]:
    """Every statement a first open of *path* runs on its connection, in order."""
    statements: list[str] = []
    connect = db._connect_rw

    def traced(p: Path, timeout: float) -> sqlite3.Connection:
        conn = connect(p, timeout)
        conn.set_trace_callback(statements.append)
        return conn

    db.reset_schema_cache()
    with mock.patch.object(db, "_connect_rw", side_effect=traced):
        db.open_music_scout_db(path).close()
    return statements


class _BaseDbCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(db.reset_schema_cache)
        self.dir = Path(tmp.name)
        self.path = self.dir / "music_scout.db"
        _base_db(self.path)
        db.reset_schema_cache()


class OneRunner(_BaseDbCase):
    def test_a_base_db_upgrades_in_one_write_transaction(self) -> None:
        """Every step of a base-era DB's upgrade runs inside one BEGIN
        IMMEDIATE, committed once, each step once."""
        statements = _traced_open(self.path)
        verbs = [_verb(s) for s in statements]
        self.assertEqual((verbs.count("BEGIN"), verbs.count("COMMIT")), (1, 1),
                         "the upgrade took the write lock or committed more than once")
        begin, commit = verbs.index("BEGIN"), verbs.index("COMMIT")
        outside = [s for i, s in enumerate(statements) if verbs[i] in _WRITES and not begin < i < commit]
        self.assertEqual(outside, [], "the upgrade changed the DB outside its transaction")
        alters = [s for s in statements if _verb(s) == "ALTER"]
        self.assertEqual(len(alters), len(set(alters)), "a step ran twice")
        self.assertEqual(sum("DROP COLUMN source" in s for s in alters), 1)

    def test_reopening_an_upgraded_db_runs_no_step(self) -> None:
        """Once upgraded, a first open only reads: every step's check says
        there is nothing to do."""
        db.open_music_scout_db(self.path).close()
        statements = _traced_open(self.path)
        changes = [s for s in statements if _verb(s) in (*_WRITES, "BEGIN", "COMMIT")]
        self.assertEqual(changes, [], "reopening an upgraded DB ran migration statements")

    def test_an_upgraded_db_opens_while_a_writer_holds_the_lock(self) -> None:
        """No step's check takes the write lock, so the first open of an
        up-to-date DB never waits on a busy writer."""
        db.open_music_scout_db(self.path).close()
        writer = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        self.addCleanup(writer.execute, "ROLLBACK")
        db.reset_schema_cache()
        try:
            db.open_music_scout_db(self.path, timeout=0).close()
        except sqlite3.OperationalError as exc:
            self.fail(f"the first open of an up-to-date DB waited on the writer: {exc}")

    def test_an_upgrade_that_loses_the_race_rechecks_under_the_lock(self) -> None:
        """Another process upgrades the DB between the unlocked check and the
        write lock; the loser re-checks every step instead of applying one twice."""
        rival = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        self.addCleanup(rival.close)
        rival.execute("BEGIN IMMEDIATE")
        checked = threading.Event()
        real_pending = db._pending

        def first_check(conn: sqlite3.Connection) -> list:
            pending = real_pending(conn)
            checked.set()
            return pending

        errors: list[BaseException] = []

        def first_open() -> None:
            try:
                db.open_music_scout_db(self.path, timeout=5).close()
            except sqlite3.Error as exc:
                errors.append(exc)

        with mock.patch.object(db, "_pending", side_effect=first_check):
            opener = threading.Thread(target=first_open)
            opener.start()
            self.assertTrue(checked.wait(5), "the opener never ran its unlocked check")
            rival.execute("ALTER TABLE wants DROP COLUMN source")   # its want-sources step
            rival.execute("COMMIT")
            opener.join(5)
        self.assertFalse(opener.is_alive())
        self.assertEqual(errors, [], "the losing upgrade applied a step already applied")

    def test_an_interrupted_upgrade_releases_the_write_lock(self) -> None:
        """A step stopped by KeyboardInterrupt rolls the upgrade back at once,
        so the opener's write lock does not outlive it."""
        interrupted = tuple(
            dataclasses.replace(step, apply=mock.Mock(side_effect=KeyboardInterrupt))
            if step.name == "want-sources" else step
            for step in db._MIGRATIONS
        )
        with mock.patch.object(db, "_MIGRATIONS", interrupted):
            try:
                db.open_music_scout_db(self.path)
            except KeyboardInterrupt as exc:
                # Its traceback keeps the opener's connection alive, as a caller's would.
                interrupt = exc
            else:
                self.fail("the interrupt did not reach the caller")
        other = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        self.addCleanup(other.close)
        try:
            other.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            self.fail(f"the interrupted upgrade still holds the write lock: {exc}")
        other.execute("ROLLBACK")
        self.assertIsNotNone(interrupt.__traceback__)


class CrashMidUpgrade(_BaseDbCase):
    """A process killed (os._exit) anywhere in the upgrade."""

    def setUp(self) -> None:
        super().setUp()
        self.before = _dump(self.path)
        clean = self.dir / "clean.db"
        _base_db(clean)
        db.open_music_scout_db(clean).close()
        self.after = _dump(clean)
        self.pristine = self.dir / "pristine.db"
        shutil.copy(self.path, self.pristine)

    def _crash_at(self, point: str) -> None:
        shutil.copy(self.pristine, self.path)
        for leftover in self.dir.glob("music_scout.db?*"):
            leftover.unlink()
        proc = subprocess.run(
            [sys.executable, "-c", _CRASHING_OPEN, str(self.path), point],
            cwd=_REPO, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(proc.returncode, 70, f"the upgrade never ran {point!r}: {proc.stderr}")

    def test_a_crash_leaves_the_db_as_it_was_or_upgraded(self) -> None:
        """The upgrade lands whole or not at all."""
        for point in _CRASH_POINTS:
            with self.subTest(crash_at=point):
                self._crash_at(point)
                self.assertTrue(_dump(self.path) in (self.before, self.after),
                                f"a crash at {point!r} left a half-upgraded DB")

    def test_a_crash_reopens_to_the_state_of_a_clean_upgrade(self) -> None:
        """The next open redoes what the crash undid, and the backup is the
        DB before the upgrade."""
        backup = self.path.with_name("music_scout.db.pre-want-sources")
        for point in _CRASH_POINTS:
            with self.subTest(crash_at=point):
                self._crash_at(point)
                db.reset_schema_cache()
                db.open_music_scout_db(self.path).close()
                self.assertEqual(_dump(self.path), self.after,
                                 f"a crash at {point!r} reopened to another state")
                self.assertEqual(_dump(backup), self.before, "the backup is not the base DB")


if __name__ == "__main__":
    unittest.main()
