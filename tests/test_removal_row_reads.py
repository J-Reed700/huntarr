"""R3-m2: resolving a removal reads only the columns its users need, so a
preview of thousands of tracks does not hold every column of each (lyrics
and all) in the web process; the job reads a row whole only as it journals
it, and undo still puts every column back."""
from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.library.libquery import ops as libquery_ops
from music_scout.data.removal import library_remove
from music_scout.data.removal import plan as removal_plan
from tests.library_fixture import BeetsLibrary

_WHOLE_ROW = re.compile(r"SELECT\s+\*\s+FROM\s+(items|albums)\b", re.IGNORECASE)
_BY_ID = re.compile(r"SELECT \* FROM (items|albums) WHERE id=\S+$")
_COLUMNS = re.compile(r"SELECT (.+?) FROM (?:items|albums) WHERE")
_TABLES = ("items", "albums", "item_attributes", "album_attributes")


class RowReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.aid = self.lib.add_album("A", "Alb", art=b"jpg")
        self.tracks = [self.lib.add_item(self.aid, "A", "Alb", t) for t in ("01", "02")]
        self.lib.sql("UPDATE albums SET mb_releasegroupid='rg-1'")
        self.lib.add_attr("item_attributes", self.tracks[0][0], "mood", "calm")
        self.lib.add_attr("album_attributes", self.aid, "shelf", "B")

    def tearDown(self) -> None:
        self._td.cleanup()

    @staticmethod
    def _traced(connect) -> tuple:
        """*connect*, tracing the statements of every connection it makes."""
        statements: list[str] = []

        def traced(*args, **kw):
            conn = connect(*args, **kw)
            conn.set_trace_callback(statements.append)
            return conn
        return traced, statements

    def _library(self) -> dict[str, list[tuple]]:
        return {t: self.lib.sql(f"SELECT * FROM {t} ORDER BY id") if t in ("items", "albums")
                else self.lib.sql(f"SELECT entity_id, key, value FROM {t} ORDER BY entity_id, key")
                for t in _TABLES}

    def test_the_preview_reads_no_row_whole(self) -> None:
        traced, statements = self._traced(libquery_ops.connect)

        with mock.patch.object(libquery_ops, "connect", traced):
            plan = removal_plan.build(self.lib.cfg(), ["A"], [], [])

        self.assertTrue(statements, "the trace saw no statement")
        self.assertEqual([s for s in statements if _WHOLE_ROW.search(s)], [],
                         "R3-m2: the preview read rows whole")
        (album,) = plan["albums"]
        self.assertEqual((plan["tracks"], plan["lossless"], plan["est_bytes"]), (2, 2, 2 * 180 * 900_000 // 8))
        self.assertEqual((album["artist"], album["album"], album["year"], album["rgid"], album["has_art"]),
                         ("A", "Alb", 2020, "rg-1", True))

    def test_the_preview_asks_for_each_column_once(self) -> None:
        """R4-n3: the plan names every column it reads, and resolving reads
        some of them for itself; each is fetched once."""
        traced, statements = self._traced(libquery_ops.connect)

        with mock.patch.object(libquery_ops, "connect", traced):
            removal_plan.build(self.lib.cfg(), ["A"], [], [])

        selected = [m.group(1).split(", ") for s in statements if (m := _COLUMNS.match(s))]
        self.assertTrue(selected, "the trace saw no select")
        self.assertEqual([c for c in selected if len(set(c)) != len(c)], [], "R4-n3: a column was fetched twice")

    def test_resolving_a_removal_reads_no_row_whole(self) -> None:
        conn = sqlite3.connect(self.lib.db)
        conn.row_factory = sqlite3.Row
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            targets = library_remove.resolve_targets(conn, ["A"], [self.aid], [self.tracks[0][0]])
        finally:
            conn.close()

        self.assertEqual((sorted(targets.items), sorted(targets.full)), ([i for i, _ in self.tracks], [self.aid]))
        self.assertEqual([s for s in statements if _WHOLE_ROW.search(s)], [],
                         "R3-m2: resolving a removal read rows whole")

    def test_the_job_reads_a_row_whole_only_to_journal_it(self) -> None:
        traced, statements = self._traced(sqlite3.connect)

        with mock.patch("sqlite3.connect", traced):
            _, res = self.lib.run("--artist=A", "--apply")

        self.assertTrue(res["ok"], res)
        whole = [s for s in statements if _WHOLE_ROW.search(s)]
        self.assertTrue(all(_BY_ID.match(s) for s in whole), f"R3-m2: the job read rows whole in bulk: {whole}")
        self.assertEqual(len(whole), 3, f"R3-m2: one whole read per journaled row: {whole}")

    def test_the_journal_holds_rows_whole_and_undo_puts_every_column_back(self) -> None:
        before = self._library()

        _, res = self.lib.run("--artist=A", "--apply")

        self.assertTrue(res["ok"], res)
        self.assertEqual(self.lib.sql("SELECT COUNT(*) FROM items"), [(0,)])
        columns = {t: sorted(r[1] for r in self.lib.sql(f"PRAGMA table_info({t})")) for t in ("items", "albums")}
        journal = self.lib.manifest().parent / library_remove.JOURNAL_NAME
        rows = [r for r in map(json.loads, journal.read_text().splitlines()) if r["op"] in ("item", "album")]
        self.assertEqual([r["op"] for r in rows], ["item", "item", "album"])
        for r in rows:
            self.assertEqual(sorted(r["row"]), columns[f"{r['op']}s"], f"R3-m2: a journaled row is not whole: {r}")
        _, undone = self.lib.undo()
        self.assertTrue(undone["ok"], undone)
        self.assertEqual(self._library(), before, "R3-m2: undo did not put every column back")

    def test_a_track_gone_from_beets_since_the_run_began_is_left_alone(self) -> None:
        """Only something outside Music Scout's jobs can delete a row mid-run;
        the job then leaves that track's file where it is."""
        (first, _), (second, second_path) = self.tracks
        real_done = library_remove._Journal.done

        def done(journal, ref: str) -> None:
            real_done(journal, ref)
            if ref == f"item:{first}":
                self.lib.sql("DELETE FROM items WHERE id=?", (second,))

        with mock.patch.object(library_remove._Journal, "done", done):
            _, res = self.lib.run("--artist=A", "--apply")

        self.assertEqual((res["ok"], res["moved"], res["errors"]), (False, 1, 1), res)
        self.assertTrue(second_path.is_file(), "the job moved the file of a track beets no longer has")
        self.assertIn(f"item {second}: gone from beets", json.dumps(library_remove.load_run(self.lib.manifest())))

    def test_an_album_gone_from_beets_since_the_run_began_is_left_alone(self) -> None:
        last = self.tracks[-1][0]
        real_done = library_remove._Journal.done

        def done(journal, ref: str) -> None:
            real_done(journal, ref)
            if ref == f"item:{last}":
                self.lib.sql("DELETE FROM albums WHERE id=?", (self.aid,))

        with mock.patch.object(library_remove._Journal, "done", done):
            _, res = self.lib.run("--artist=A", "--apply")

        self.assertEqual((res["ok"], res["moved"], res["albums_removed"], res["errors"]), (False, 2, 0, 1), res)
        self.assertIn(f"album {self.aid}: gone from beets", json.dumps(library_remove.load_run(self.lib.manifest())))


if __name__ == "__main__":
    unittest.main()
