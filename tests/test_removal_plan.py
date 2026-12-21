"""R3-n7: what a removal's preview tells the UI, pinned piece by piece: the
request it keeps, the sizes it estimates, a row per album the removal
touches, and the names and release groups the job's blocking acts on."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.removal import library_remove
from music_scout.data.removal import plan as removal_plan
from music_scout.data.removal.library_remove import HUGE
from tests.library_fixture import BeetsLibrary


class RemovalPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.cfg = self.lib.cfg()

    def tearDown(self) -> None:
        self._td.cleanup()

    def _plan(self, artists: list = (), album_ids: list = (), item_ids: list = ()) -> dict:
        return removal_plan.build(self.cfg, list(artists), list(album_ids), list(item_ids))

    def _album(self, artist: str, name: str, tracks: int, *, year: int = 2020, rgid: str = "") -> tuple[int, list[int]]:
        aid = self.lib.add_album(artist, name)
        self.lib.sql("UPDATE albums SET year=?, mb_releasegroupid=? WHERE id=?", (year, rgid, aid))
        return aid, [self.lib.add_item(aid, artist, name, f"{n:02}")[0] for n in range(1, tracks + 1)]

    def _row(self, plan: dict, aid: int) -> dict:
        (row,) = (r for r in plan["albums"] if r["album_id"] == aid)
        return row

    def test_a_request_is_kept_trimmed_positive_and_without_repeats(self) -> None:
        plan = self._plan([" A ", "A", "", "  "], [2, -1, 0, 2, "3"], [5, 5, -2, 0])

        self.assertEqual(plan["targets"], {"artists": ["A"], "album_ids": [2, 3], "item_ids": [5]})

    def test_a_request_keeps_one_track_id_past_the_most_a_job_takes(self) -> None:
        """So the job, not the plan, refuses a removal that is too large."""
        plan = self._plan(item_ids=range(1, HUGE + 10))

        self.assertEqual(plan["targets"]["item_ids"], list(range(1, HUGE + 2)))

    def test_sizes_are_estimated_from_bitrate_and_length(self) -> None:
        aid, (flac, mp3, unknown) = self._album("A", "Alb", 3)
        self.lib.sql("UPDATE items SET bitrate=NULL, length=100.0")
        self.lib.sql("UPDATE items SET format='flac' WHERE id=?", (flac,))
        self.lib.sql("UPDATE items SET format='MP3' WHERE id=?", (mp3,))
        self.lib.sql("UPDATE items SET format='OPUS', bitrate=128000, length=NULL WHERE id=?", (unknown,))

        plan = self._plan(["A"])

        self.assertEqual((plan["lossless"], plan["est_bytes"]), (1, 100 * 900_000 // 8 + 100 * 256_000 // 8))
        row = self._row(plan, aid)
        self.assertEqual(row["bytes"], plan["est_bytes"])
        self.assertIs(type(row["bytes"]), int)

    def test_each_album_row_says_what_the_removal_takes_of_it(self) -> None:
        kept, kept_tracks = self._album("A", "Kept", 3)
        gone, gone_tracks = self._album("A", "Gone", 2)

        plan = self._plan(item_ids=[kept_tracks[0], *gone_tracks])

        self.assertEqual({k: self._row(plan, kept)[k] for k in ("tracks", "full", "total")},
                         {"tracks": 1, "full": False, "total": 3})
        self.assertEqual({k: self._row(plan, gone)[k] for k in ("tracks", "full", "total")},
                         {"tracks": 2, "full": True, "total": None})
        self.assertEqual(plan["all_album_ids"], [gone])

    def test_a_track_with_no_album_artist_is_listed_under_its_artist(self) -> None:
        iid, _ = self.lib.add_item(None, "B", "Single", "01")
        self.lib.sql("UPDATE items SET albumartist=NULL WHERE id=?", (iid,))

        plan = self._plan(item_ids=[iid])

        self.assertEqual((self._row(plan, 0)["artist"], plan["artists"]), ("B", ["B"]))

    def test_an_album_with_no_tracks_still_has_a_row(self) -> None:
        aid = self.lib.add_album("A", "Empty")

        plan = self._plan(album_ids=[aid])

        self.assertFalse(plan["empty"])
        self.assertEqual({k: self._row(plan, aid)[k] for k in ("artist", "album", "tracks", "full", "total")},
                         {"artist": "A", "album": "Empty", "tracks": 0, "full": True, "total": 0})

    def test_rows_go_by_artist_then_year_then_title(self) -> None:
        late, _ = self._album("A", "A First", 1, year=2005)
        early, _ = self._album("A", "Z Last", 1, year=1999)
        other, _ = self._album("b", "Alb", 1, year=1990)

        plan = self._plan(["A", "b"])

        self.assertEqual([r["album_id"] for r in plan["albums"]], [early, late, other])

    def test_release_groups_are_those_of_emptied_albums_that_have_one(self) -> None:
        self._album("A", "With", 1, rgid="rg-1")
        self._album("A", "Without", 1, rgid="")
        kept, (taken, _) = self._album("A", "Kept", 2, rgid="rg-2")
        self.lib.sql("UPDATE items SET albumartist='C' WHERE album_id=?", (kept,))
        self.lib.sql("UPDATE items SET albumartist='A' WHERE id=?", (taken,))
        self.lib.sql("UPDATE albums SET albumartist='C' WHERE id=?", (kept,))

        plan = self._plan(["A"])

        self.assertEqual(plan["all_rgids"], ["rg-1"])

    def test_naming_an_artist_asks_for_the_name_to_be_typed(self) -> None:
        _, (iid,) = self._album("A", "Alb", 1)

        self.assertEqual((self._plan(["A"])["typed_confirm"], self._plan(item_ids=[iid])["typed_confirm"]),
                         (True, False))

    def test_an_artist_asked_for_is_named_with_no_music_in_beets(self) -> None:
        """The job blocks the plan's artists: one asked for by name is among
        them even with nothing of theirs left to remove."""
        self.assertEqual(self._plan(["Ghost"])["artists"], ["Ghost"])

    def test_the_plan_asks_for_every_column_it_reads(self) -> None:
        """R4-n3: the plan read album_id and albumartist, which only what the
        helper's resolver reads for itself fetched; it asks for them."""
        aid, (iid,) = self._album("A", "Alb", 1)
        self.lib.sql("UPDATE items SET artist='A feat. B' WHERE id=?", (iid,))
        empty = self.lib.add_album("A", "Empty")

        with mock.patch.object(library_remove, "_ITEM_COLUMNS", ("id", "album_id", "path")), \
                mock.patch.object(library_remove, "_ALBUM_COLUMNS", ("id", "added")):
            plan = self._plan(album_ids=[aid, empty])

        self.assertEqual((self._row(plan, aid)["artist"], self._row(plan, empty)["artist"]), ("A", "A"))


if __name__ == "__main__":
    unittest.main()
