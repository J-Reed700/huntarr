"""DATA-1: a library removal is durable item by item, and undo only claims
success once everything the run recorded is back in place."""
from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.removal import library_remove
from tests.library_fixture import BeetsLibrary


class RemovalCrashConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.album_id = self.lib.add_album("A", "Alb")
        self.tracks = [self.lib.add_item(self.album_id, "A", "Alb", f"0{i}") for i in (1, 2, 3)]

    def tearDown(self) -> None:
        self._td.cleanup()

    def _item_ids(self) -> list[int]:
        return sorted(r[0] for r in self.lib.sql("SELECT id FROM items"))

    def test_undo_after_a_crash_restores_every_item_moved_before_it(self) -> None:
        """DATA-1: kill the removal after N file moves; undo must put those N back."""
        n = 2
        real_move = library_remove._move_exact
        calls: list[str] = []

        def dying_move(src, dst):
            calls.append(str(src))
            if len(calls) > n:
                raise KeyboardInterrupt("simulated SIGKILL mid-removal")
            return real_move(src, dst)

        with mock.patch.object(library_remove, "_move_exact", dying_move), self.assertRaises(KeyboardInterrupt):
            self.lib.run("--artist=A", "--apply")
        self.assertEqual(sum(1 for _, p in self.tracks if not p.exists()), n)

        _, res = self.lib.undo()

        for _, path in self.tracks:
            self.assertTrue(path.is_file(), f"DATA-1: {path.name} left in quarantine by undo after a crash")
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks],
                         "DATA-1: beets rows of the crashed run not restored")
        self.assertTrue(res["ok"], res)
        self.assertTrue(json.loads(self.lib.manifest().read_text())["undone_ts"])

    def test_partial_undo_reports_counts_and_stays_undoable(self) -> None:
        """DATA-1: a file lost from quarantine makes undo ok:false with counts,
        and undone_ts stays unset so the run can be undone again."""
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        lost = sorted(self.lib.quarantine.rglob("*.flac"))[0]
        lost.unlink()

        _, res = self.lib.undo()

        self.assertFalse(res["ok"], f"DATA-1: undo claimed success with a file missing: {res}")
        self.assertEqual(res.get("missing"), 1, res)
        self.assertEqual(res.get("items_restored"), 2, res)
        self.assertIsNone(json.loads(self.lib.manifest().read_text())["undone_ts"],
                          "DATA-1: undone_ts set by a partial undo")
        self.assertEqual(len(self._item_ids()), 2, "DATA-1: a row was restored for a file that is gone")

    def test_row_is_kept_when_its_file_is_missing(self) -> None:
        """DATA-1: never delete the beets row of a track whose file is missing — report it."""
        gone_id, gone_path = self.tracks[0]
        gone_path.unlink()

        _, res = self.lib.run("--artist=A", "--apply")

        self.assertEqual(self._item_ids(), [gone_id], "DATA-1: row of a missing file was deleted")
        self.assertEqual(self.lib.sql("SELECT id FROM albums"), [(self.album_id,)],
                         "DATA-1: album row deleted while one of its rows remains")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res.get("missing"), 1, res)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_a_failed_move_leaves_no_copy_in_quarantine(self) -> None:
        """DATA-1: a move that fails (a folder the container user cannot write)
        leaves no copy in quarantine, so it cannot block the run's undo."""
        album_dir = self.tracks[0][1].parent
        album_dir.chmod(0o555)
        try:
            _, res = self.lib.run("--artist=A", "--apply")
        finally:
            album_dir.chmod(0o755)

        self.assertEqual(res.get("moved"), 0, res)
        self.assertEqual(sorted(self.lib.quarantine.rglob("*.flac")), [],
                         "DATA-1: a failed move left a copy in quarantine")
        _, res = self.lib.undo()
        self.assertTrue(res["ok"], f"DATA-1: a failed move made the run impossible to undo: {res}")
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_an_interrupted_cross_device_copy_never_sits_at_its_destination(self) -> None:
        """DATA-1: across filesystems a move is a copy; one that fails part-way
        leaves nothing at the recorded destination, and the others still round-trip."""
        real_copyfileobj = shutil.copyfileobj
        music = str(self.lib.music)

        def cross_device(real):
            def call(src, dst, *args, **kw):
                if str(src).startswith(music) != str(dst).startswith(music):
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                return real(src, dst, *args, **kw)
            return call

        def disk_full_on_first_track(fsrc, fdst, *args, **kw):
            if Path(fsrc.name).name == "01.flac":
                fdst.write(b"par")
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_copyfileobj(fsrc, fdst, *args, **kw)

        with mock.patch("os.rename", cross_device(os.rename)), mock.patch("os.link", cross_device(os.link)), \
                mock.patch("shutil.copyfileobj", disk_full_on_first_track):
            _, res = self.lib.run("--artist=A", "--apply")
            self.assertEqual(res.get("moved"), 2, res)
            self.assertEqual(sorted(p.name for p in self.lib.quarantine.rglob("*.flac")),
                             ["02.flac", "03.flac"],
                             "DATA-1: a part-copied file was left at its quarantine destination")
            _, res = self.lib.undo()

        self.assertTrue(res["ok"], f"DATA-1: cross-device run not undone: {res}")
        for _, path in self.tracks:
            self.assertEqual(path.read_bytes(), b"audio")
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_a_filesystem_that_refuses_the_rename_still_gets_moved(self) -> None:
        """DATA-1: some FUSE and network filesystems refuse a cross-mount rename
        with an errno other than EXDEV; the move still falls back to a copy."""
        music = str(self.lib.music)

        def refusing(real):
            def call(src, dst, *args, **kw):
                if str(src).startswith(music) != str(dst).startswith(music):
                    raise PermissionError(errno.EPERM, "Operation not permitted")
                return real(src, dst, *args, **kw)
            return call

        with mock.patch("os.rename", refusing(os.rename)), mock.patch("os.link", refusing(os.link)):
            _, res = self.lib.run("--artist=A", "--apply")
            self.assertEqual(res.get("moved"), 3, f"DATA-1: no copy fallback for a refused rename: {res}")
            _, res = self.lib.undo()

        self.assertTrue(res["ok"], res)
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def _copy_then_die(self, target: Path):
        """A _move_exact killed after its cross-filesystem copy reached *target*
        but before the source was deleted."""
        real_move = library_remove._move_exact

        def move(src, dst):
            if target in (Path(src), Path(dst)):
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                raise KeyboardInterrupt("simulated SIGKILL between copy and delete")
            return real_move(src, dst)

        return mock.patch.object(library_remove, "_move_exact", move)

    def test_a_removal_killed_between_copy_and_delete_stays_undoable(self) -> None:
        """DATA-1: the file is in both places; undo drops the identical quarantine
        copy instead of reporting a conflict forever."""
        with self._copy_then_die(self.tracks[0][1]), self.assertRaises(KeyboardInterrupt):
            self.lib.run("--artist=A", "--apply")

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], f"DATA-1: a removal killed mid-move can never be undone: {res}")
        self.assertEqual(sorted(self.lib.quarantine.rglob("*.flac")), [])
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_an_undo_killed_between_copy_and_delete_can_be_rerun(self) -> None:
        """DATA-1: the file is back but its row is not; re-running undo brings
        the row back instead of reporting a conflict forever."""
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        with self._copy_then_die(self.tracks[0][1]), self.assertRaises(KeyboardInterrupt):
            self.lib.undo()

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], f"DATA-1: an undo killed mid-move cannot be re-run: {res}")
        self.assertEqual(sorted(self.lib.quarantine.rglob("*.flac")), [])
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_undo_never_deletes_the_quarantined_file_a_link_points_at(self) -> None:
        """DATA-1: an original path that is a link to the quarantined file
        compares identical to it, but it is the same file, not a duplicate."""
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        _, path = self.tracks[0]
        (quarantined,) = self.lib.quarantine.rglob(path.name)
        path.parent.mkdir(parents=True)
        path.symlink_to(quarantined)

        _, res = self.lib.undo()

        self.assertTrue(quarantined.is_file(), "DATA-1: undo deleted the only copy of a track")
        self.assertEqual(res.get("conflicts"), 1, res)

    def test_undo_restores_rows_a_pre_journal_run_deleted_for_missing_files(self) -> None:
        """DATA-1: removals from before the journal deleted the row of a track
        whose file was already gone (moved: false, no error); undo brings it back."""
        iid, path = self.tracks[0]
        conn = sqlite3.connect(self.lib.db)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
        conn.execute("DELETE FROM items WHERE id=?", (iid,))
        conn.commit()
        conn.close()
        path.unlink()
        run_dir = self.lib.quarantine / "library_prune" / "20250101_000000_abcd_a"
        run_dir.mkdir(parents=True)
        (run_dir / "manifest.json").write_text(json.dumps({
            "id": run_dir.name, "undone_ts": None, "albums": [], "extras": [], "errors": [],
            "items": [{"item_id": iid, "src": str(path), "dst": str(run_dir / "files" / "A" / "Alb" / path.name),
                       "moved": False, "error": None, "row": library_remove._enc_row(row), "attrs": []}],
        }))

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], f"DATA-1: undo refused a row a pre-journal run deleted: {res}")
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_undo_never_inserts_a_row_the_removal_kept(self) -> None:
        """DATA-1: a track whose move failed keeps its row; if beets drops that
        row later, undo must not bring back a row the removal never deleted."""
        kept_id, kept_path = self.tracks[0]
        real_move = library_remove._move_exact

        def refuse_first_track(src, dst):
            if Path(src) == kept_path:
                raise PermissionError(errno.EACCES, "Permission denied", str(src))
            return real_move(src, dst)

        with mock.patch.object(library_remove, "_move_exact", refuse_first_track):
            _, res = self.lib.run("--artist=A", "--apply")
        self.assertEqual(res.get("moved"), 2, res)
        self.lib.sql("DELETE FROM items WHERE id=?", (kept_id,))      # a later `beet rm`

        _, res = self.lib.undo()

        self.assertNotIn(kept_id, self._item_ids(), "DATA-1: undo inserted a row the removal never deleted")
        self.assertTrue(res["ok"], res)


if __name__ == "__main__":
    unittest.main()
