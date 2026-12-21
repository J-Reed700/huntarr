"""M1, m1, m2, m10: undo finds a track's album by what beets never changes
about it (when it added it, and its release id), under whatever id it has
now; makes an album only for a track that comes back; and never files a
track from an old manifest under a stranger that took its album's id."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.removal import library_remove
from tests.library_fixture import BeetsLibrary


class UndoAlbumIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))

    def tearDown(self) -> None:
        self._td.cleanup()

    def _album(self, n: int = 3) -> tuple[int, list[tuple[int, Path]]]:
        aid = self.lib.add_album("A", "Alb")
        return aid, [self.lib.add_item(aid, "A", "Alb", f"0{i}") for i in range(1, n + 1)]

    def _remove(self, *args: str) -> Path:
        _, res = self.lib.run(*args, "--apply")
        self.assertTrue(res["ok"], res)
        return Path(res["manifest"])

    def _undo(self, manifest: Path) -> dict:
        return self.lib.run("--undo", str(manifest), "--apply")[1]

    def _album_of(self, item_path: Path) -> int | None:
        rows = self.lib.sql("SELECT album_id FROM items WHERE path=?", (str(item_path).encode(),))
        return rows[0][0] if rows else None

    def test_a_track_returns_to_its_album_after_the_album_is_retitled(self) -> None:
        """M1: a partial removal, then `beet modify -a` or mbsync corrects the
        album's title; undo still finds the album the track came from."""
        aid, tracks = self._album(2)
        run = self._remove(f"--item-id={tracks[0][0]}")
        self.lib.sql("UPDATE albums SET album='Alb (Deluxe)', albumartist='A.' WHERE id=?", (aid,))

        res = self._undo(run)

        self.assertTrue(res["ok"], f"M1: an edited album strands its removed track forever: {res}")
        self.assertEqual(self._album_of(tracks[0][1]), aid)

    def test_a_retitled_album_with_a_release_id_is_found(self) -> None:
        """M1: with beets' mb_albumid column, an album is its added time and
        its release id; a title edit still does not lose it."""
        self.lib.sql("ALTER TABLE albums ADD COLUMN mb_albumid TEXT")
        aid, tracks = self._album(2)
        self.lib.sql("UPDATE albums SET mb_albumid='mbid-1' WHERE id=?", (aid,))
        run = self._remove(f"--item-id={tracks[0][0]}")
        self.lib.sql("UPDATE albums SET album='Alb (Remaster)' WHERE id=?", (aid,))

        res = self._undo(run)

        self.assertTrue(res["ok"], f"M1: a retitled album with a release id strands its track: {res}")
        self.assertEqual(self._album_of(tracks[0][1]), aid)

    def _edition(self, name: str = "Alb") -> int:
        """Another album of A's named *name*, with a track in a folder of its own."""
        aid = self.lib.add_album("A", name)
        self.lib.add_item(aid, "A", name, "01", path=self.lib.music / "A" / f"{name} [{aid}]" / "01.flac")
        return aid

    def _track_back_after_its_album(self, aid: int, tracks: list[tuple[int, Path]]) -> int:
        """Run 1 takes a track of *aid*, run 2 the rest, and a new album takes
        the id; both runs are undone, latest first. Returns the id the
        album came back under."""
        run1 = self._remove(f"--item-id={tracks[0][0]}")
        run2 = self._remove(f"--album-id={aid}")
        self.assertEqual(self.lib.add_album("New", "Stranger"), aid, "the fixture must reuse the id")
        self.assertTrue(self._undo(run2)["ok"])
        res = self._undo(run1)
        self.assertTrue(res["ok"], res)
        return self._album_of(tracks[1][1])

    def test_the_release_id_tells_albums_added_together_apart(self) -> None:
        """R3-m3 (A2): two editions of an album, added in one import, differ
        only by release id; a track rejoins its own edition."""
        self.lib.sql("ALTER TABLE albums ADD COLUMN mb_albumid TEXT")
        other = self._edition()
        aid, tracks = self._album(2)
        self.lib.sql("UPDATE albums SET added=1700000000.0, mb_albumid='mbid-' || id")

        back = self._track_back_after_its_album(aid, tracks)

        self.assertNotEqual(back, other, "R3-m3: the album came back as the other edition added with it")
        self.assertEqual(self._album_of(tracks[0][1]), back,
                         "R3-m3: the track joined the other edition added with its own")

    def test_among_albums_added_together_without_a_release_id_a_track_finds_its_own_by_name(self) -> None:
        """R3-n6: an added time taken from file mtimes and an empty release id
        make two albums alike by key. Its album re-imported (beets keeps the
        added time, not the id), a track rejoins the one with its own name."""
        self.lib.sql("ALTER TABLE albums ADD COLUMN mb_albumid TEXT")
        self._edition("Other")
        aid, tracks = self._album(2)
        self.lib.sql("UPDATE albums SET added=1700000000.0, mb_albumid=''")
        run = self._remove(f"--item-id={tracks[0][0]}")
        again = self.lib.insert("INSERT INTO albums (albumartist, album, year, added, mb_albumid)"
                                " SELECT albumartist, album, year, added, mb_albumid FROM albums WHERE id=?", (aid,))
        self.lib.sql("UPDATE items SET album_id=? WHERE album_id=?", (again, aid))
        self.lib.sql("DELETE FROM albums WHERE id=?", (aid,))

        res = self._undo(run)

        self.assertTrue(res["ok"], res)
        self.assertEqual(self._album_of(tracks[0][1]), again,
                         "R3-n6: the track joined another album added with its own")

    def test_a_track_prefers_its_old_album_among_albums_alike(self) -> None:
        """R3-m3 (A7): albums alike in all a track's record holds (imported
        twice, say): the track goes back to the one it was taken from."""
        first = self.lib.add_album("A", "Alb")
        aid, tracks = self._album(2)
        last = self.lib.add_album("A", "Alb")
        self.lib.sql("UPDATE albums SET added=1700000000.0")
        run = self._remove(f"--item-id={tracks[0][0]}")

        self.assertTrue(self._undo(run)["ok"])

        self.assertEqual(self._album_of(tracks[0][1]), aid,
                         f"R3-m3: the track left its album for one alike (first {first}, last {last})")

    def test_a_track_whose_album_row_was_gone_is_not_filed_under_a_stranger(self) -> None:
        """R3-m3 (A6): a track whose album row was already gone when it was
        removed must not join an album that took that id since."""
        iid, path = self.lib.add_item(99, "A", "Alb", "01")
        run = self._remove(f"--item-id={iid}")
        self.lib.insert("INSERT INTO albums (id, albumartist, album, added) VALUES (99, 'Stranger', 'Other', 1.0)")

        res = self._undo(run)

        self.assertIsNone(self._album_of(path), "R3-m3: the track was filed under a stranger album")
        self.assertEqual(res.get("conflicts"), 1, res)

    def test_an_album_made_for_a_track_that_fails_to_go_back_is_not_kept(self) -> None:
        """R3-m3 (O16, m1): an album is made with the first of its tracks to
        come back, in one commit; when that track's row cannot be written,
        no empty album is left behind."""
        aid, _ = self._album(2)
        run = self._remove(f"--album-id={aid}")
        self.lib.sql("CREATE TRIGGER no_items BEFORE INSERT ON items BEGIN SELECT RAISE(ABORT, 'disk full'); END")

        res = self._undo(run)

        self.assertFalse(res["ok"], res)
        self.assertEqual(self.lib.sql("SELECT id FROM albums"), [],
                         "R3-m3: undo left an album none of whose tracks came back")

    def test_a_track_follows_its_album_back_under_a_new_id(self) -> None:
        """M1: run 1 takes a track, run 2 the rest of its album, and a new album
        reuses the id; undoing run 2 brings the album back under a fresh id,
        and undoing run 1 then puts the track into it."""
        aid, tracks = self._album(3)
        run1 = self._remove(f"--item-id={tracks[0][0]}")
        run2 = self._remove(f"--album-id={aid}")
        self.assertEqual(self.lib.add_album("New", "Other"), aid, "the fixture must reuse the id")

        self.assertTrue(self._undo(run2)["ok"])
        res = self._undo(run1)

        self.assertTrue(res["ok"], f"M1: the track of an album that came back under a new id is stranded: {res}")
        back = self._album_of(tracks[1][1])
        self.assertNotEqual(back, aid)
        self.assertEqual(self._album_of(tracks[0][1]), back, "M1: the track did not rejoin its album")

    def test_refusing_a_track_whose_album_is_still_removed_says_what_to_do(self) -> None:
        """M1: undoing the earlier of two runs first finds no album; the refusal
        names the way out instead of a dead end."""
        aid, tracks = self._album(2)
        run1 = self._remove(f"--item-id={tracks[0][0]}")
        self._remove(f"--album-id={aid}")

        res = self._undo(run1)

        self.assertFalse(res["ok"], res)
        self.assertIn("undo the later removal that took it first", res["error"],
                      "M1: the refusal gives no way to get the track back")
        self.assertIn(str(run1.parent), res["error"])

    def test_undo_never_makes_an_album_none_of_whose_tracks_come_back(self) -> None:
        """m1: the album was re-imported at the same paths; every track of the
        run conflicts, so undo must not leave an empty copy of the album."""
        aid, tracks = self._album(2)
        run = self._remove(f"--album-id={aid}")
        again = self.lib.add_album("A", "Alb")
        for _, path in tracks:
            self.lib.add_item(again, "A", "Alb", path.stem, data=b"re-imported")

        res = self._undo(run)

        self.assertFalse(res["ok"], res)
        empty = self.lib.sql("SELECT id FROM albums a WHERE NOT EXISTS"
                             " (SELECT 1 FROM items i WHERE i.album_id = a.id)")
        self.assertEqual(empty, [], "m1: undo made an album none of whose tracks came back")
        self.assertIn(f"album {aid}", res["error"])

    def test_an_album_removed_without_tracks_comes_back(self) -> None:
        """m1: an album with no tracks in the run is made right away."""
        self._album(1)
        aid = self.lib.add_album("A", "Empty")
        run = self._remove(f"--album-id={aid}")

        res = self._undo(run)

        self.assertTrue(res["ok"], res)
        self.assertEqual(self.lib.sql("SELECT album FROM albums WHERE id=?", (aid,)), [("Empty",)])

    def test_an_undo_killed_after_restoring_an_album_makes_it_once(self) -> None:
        """m10: killed once the album is back but before its last track, a
        re-run finds that album instead of making a second one."""
        aid, tracks = self._album(2)
        run = self._remove(f"--album-id={aid}")
        real = library_remove._Undo._restore_file
        calls: list[str] = []

        def dies_on_the_last_track(undo, src, dst):
            calls.append(src)
            if len(calls) == len(tracks):
                raise KeyboardInterrupt("simulated SIGKILL")
            return real(undo, src, dst)

        with mock.patch.object(library_remove._Undo, "_restore_file", dies_on_the_last_track), \
                self.assertRaises(KeyboardInterrupt):
            self._undo(run)
        res = self._undo(run)

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.lib.sql("SELECT id FROM albums")), 1, "m10: the re-run made the album twice")
        self.assertEqual(len(self.lib.sql("SELECT id FROM items")), len(tracks))


class LegacyManifestAlbumTests(unittest.TestCase):
    """m2: a manifest from before the journal kept only the album's id."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.aid = self.lib.add_album("A", "Alb")
        self.iid, self.path = self.lib.add_item(self.aid, "A", "Alb", "01")
        self.lib.add_item(self.aid, "A", "Alb", "02")

    def tearDown(self) -> None:
        self._td.cleanup()

    def _legacy_removal(self) -> None:
        """What a pre-journal run left for one track: its file in quarantine,
        its row gone, and a manifest entry with no record of the album."""
        conn = sqlite3.connect(self.lib.db)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM items WHERE id=?", (self.iid,)).fetchone()
        conn.execute("DELETE FROM items WHERE id=?", (self.iid,))
        conn.commit()
        conn.close()
        run_dir = self.lib.quarantine / "library_prune" / "20250101_000000_a"
        dst = run_dir / "files" / "A" / "Alb" / self.path.name
        dst.parent.mkdir(parents=True)
        self.path.rename(dst)
        (run_dir / "manifest.json").write_text(json.dumps({
            "id": run_dir.name, "undone_ts": None, "albums": [], "extras": [], "errors": [],
            "items": [{"item_id": self.iid, "src": str(self.path), "dst": str(dst), "moved": True,
                       "error": None, "row": library_remove._enc_row(row), "attrs": []}],
        }))

    def _album_of_track(self) -> list[tuple]:
        return self.lib.sql("SELECT album_id FROM items WHERE path=?", (str(self.path).encode(),))

    def test_a_legacy_track_is_never_filed_under_a_stranger_that_took_its_albums_id(self) -> None:
        """m2: the album was removed out of band and a new one reused its id."""
        self._legacy_removal()
        self.lib.sql("DELETE FROM items WHERE album_id=?", (self.aid,))
        self.lib.sql("DELETE FROM albums WHERE id=?", (self.aid,))
        self.assertEqual(self.lib.add_album("Stranger", "Other"), self.aid, "the fixture must reuse the id")

        _, res = self.lib.undo()

        self.assertEqual(self._album_of_track(), [], "m2: a legacy track was filed under a stranger album")
        self.assertEqual(res.get("conflicts"), 1, res)

    def test_a_legacy_track_returns_to_its_album(self) -> None:
        """m2: the album the id names is still the track's own."""
        self._legacy_removal()

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], res)
        self.assertEqual(self._album_of_track(), [(self.aid,)])


if __name__ == "__main__":
    unittest.main()
