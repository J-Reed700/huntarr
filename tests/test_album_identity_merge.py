"""Two want keys are merged into one want only when they surely name the same album: the
same MusicBrainz release group, or the same artist and title, edition included, in the
same known year, at comparable sizes (ACQ-3)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from tests.support.configs import make_cfg

CFG = make_cfg()  # no artist blocklist


class AlbumIdentityMergeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.st = MusicScoutState(Path(self._tmp.name) / "music_scout.db")

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        self._tmp.cleanup()

    def _apart(self, key_a: str, key_b: str, msg: str) -> None:
        a, b = self.st.wants.want_by_key(key_a), self.st.wants.want_by_key(key_b)
        self.assertNotEqual(a.id, b.id, msg)

    def test_year_unknown_want_is_not_merged_by_name(self) -> None:
        """ACQ-3 (R1-E2 case A): a CLI add (year unknown) of a self-titled album stays apart
        from the artist's new self-titled release and does not take its release group."""
        self.st.wants.upsert_want("manual:weezer:weezer", "Weezer", "Weezer", 0, None, "manual", resurrect=True, cfg=CFG)
        self.st.artists.follow_artist("mbid-weezer", "Weezer")
        self.assertTrue(
            self.st.wants.upsert_want("release:rg:rg-2026", "Weezer", "Weezer", 2026, 10, "drop",
                                source_ref="mbid-weezer", cfg=CFG),
            "R1-E2: the 2026 release was merged into a year-unknown manual want",
        )
        self._apart("manual:weezer:weezer", "release:rg:rg-2026", "R1-E2: merged by name across an unknown year")
        self.assertEqual(self.st.wants.want_by_key("manual:weezer:weezer").rgid, "",
                         "R1-E2: the manual want took another album's release group")

    def test_edition_qualifiers_tell_albums_apart(self) -> None:
        """ACQ-3 (R1-E2 cases B, D): a re-recording or a deluxe edition is its own album."""
        self.st.wants.upsert_want("sp-fearless", "Taylor Swift", "Fearless", 2008, 13, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("manual:taylor swift:fearless", "Taylor Swift",
                            "Fearless (Taylor's Version)", 0, None, "manual", resurrect=True, cfg=CFG)
        self._apart("sp-fearless", "manual:taylor swift:fearless", "R1-E2: merged a re-recording")
        self.st.wants.upsert_want("sp-std", "Kanye West", "Donda", 2021, 27, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-dlx", "Kanye West", "Donda (Deluxe)", 2021, 32, "saved_albums", cfg=CFG)
        self._apart("sp-std", "sp-dlx", "R1-E2: merged a deluxe edition into the standard one")
        self.assertEqual(self.st.wants.want_by_key("sp-dlx").track_count, 32,
                         "R1-E2: the deluxe edition lost its track count")

    def test_compilations_have_no_name_identity(self) -> None:
        """ACQ-3 (R1-E2 case C): two same-titled various-artists compilations are two albums."""
        self.st.wants.upsert_want("sp-va-1", "Various Artists", "Greatest Hits", 2020, 18, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-va-2", "Various Artists", "Greatest Hits", 2020, 22, "saved_albums", cfg=CFG)
        self._apart("sp-va-1", "sp-va-2", "R1-E2: merged two compilations by title")

    def test_a_leading_the_is_part_of_the_name(self) -> None:
        """ACQ-3 (R1-E2 case E): 'The The' and an artist called 'The' are different artists."""
        self.st.wants.upsert_want("sp-tt", "The The", "Soul Mining", 1983, 8, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-t", "The", "Soul Mining", 1983, 8, "saved_albums", cfg=CFG)
        self._apart("sp-tt", "sp-t", "R1-E2: 'The The' absorbed 'The'")

    def test_and_ampersand_and_plus_are_one_word(self) -> None:
        """ACQ-3 (R1-E2): '&', '+' and 'and' are the same word in a name."""
        self.st.wants.upsert_want("sp-sg-1", "Simon & Garfunkel", "Bookends", 1968, 12, "saved_albums", cfg=CFG)
        self.assertFalse(
            self.st.wants.upsert_want("sp-sg-2", "Simon and Garfunkel", "Bookends", 1968, 12, "saved_albums", cfg=CFG),
            "R1-E2: '&' and 'and' did not fold",
        )
        self.assertEqual(self.st.wants.want_by_key("sp-sg-2").id, self.st.wants.want_by_key("sp-sg-1").id)

    def test_names_without_letters_have_no_name_identity(self) -> None:
        """ACQ-3 (R1-E2): a name that normalises to nothing identifies nothing."""
        self.st.wants.upsert_want("sp-a", "!!!", "Strange Weather, Isn't It?", 2010, 9, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-b", "???", "Strange Weather, Isn't It?", 2010, 9, "saved_albums", cfg=CFG)
        self._apart("sp-a", "sp-b", "R1-E2: merged two punctuation-only artists")

    def test_hold_back_uses_the_same_rule(self) -> None:
        """ACQ-3 (R1-E2): a grabbed year-unknown want does not hold back a known-year
        namesake from the hunt."""
        self.st.wants.upsert_want("manual:weezer:weezer", "Weezer", "Weezer", 0, None, "manual", resurrect=True, cfg=CFG)
        self.st.grabs.mark_grabbed(self.st.wants.want_id_by_key("manual:weezer:weezer"), "p1", "Weezer/Weezer")
        self.st.wants.upsert_want("sp-w26", "Weezer", "Weezer", 2026, 10, "saved_albums", cfg=CFG)
        due = [w.spotify_album_id for w in self.st.hunt_queue.eligible_for_hunt(50)]
        self.assertIn("sp-w26", due, "R1-E2: held back by a different album's grab")

    def test_hold_back_reads_past_a_held_back_page(self) -> None:
        """ACQ-3 (R2-3): a page of wants all held back by a grab in flight does not end
        the hunt's list; the next page is still due."""
        self.st.wants.upsert_want("sp-a", "Artist A", "Record", 2020, 10, "saved_albums", cfg=CFG)
        grabbed = self.st.wants.want_id_by_key("sp-a")
        self.st.want_status.set_status(grabbed, "done", "", from_statuses=("wanted",))
        self.st.wants.upsert_want("sp-a2", "Artist A", "Record", 2020, 10, "saved_albums", cfg=CFG)
        self.st._conn.execute("UPDATE wants SET status='grabbed' WHERE id=?", (grabbed,))
        self.st._conn.commit()
        self.st.wants.upsert_want("sp-b", "Artist B", "Other Record", 2020, 10, "saved_albums", cfg=CFG)
        due = [w.spotify_album_id for w in self.st.hunt_queue.eligible_for_hunt(1)]
        self.assertEqual(due, ["sp-b"], "R2-3: a held-back page ended the hunt's list")

    def test_apostrophes_are_not_word_breaks(self) -> None:
        """ACQ-3 (R2-3): a name spelled with or without its apostrophe is one name."""
        self.st.wants.upsert_want("sp-gnr-1", "Guns N' Roses", "Appetite for Destruction", 1987, 12, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-gnr-2", "Guns N Roses", "Appetite for Destruction", 1987, 12, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-tv-1", "Taylor Swift", "Fearless (Taylor's Version)", 2021, 26, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-tv-2", "Taylor Swift", "Fearless (Taylors Version)", 2021, 26, "saved_albums", cfg=CFG)
        for a, b in (("sp-gnr-1", "sp-gnr-2"), ("sp-tv-1", "sp-tv-2")):
            self.assertEqual(self.st.wants.want_by_key(a).id, self.st.wants.want_by_key(b).id,
                             f"R2-3: {a} and {b} differ only by an apostrophe")

    def test_a_title_track_single_and_its_album_stay_apart(self) -> None:
        """ACQ-3 (R2-1, R2r-5): 'Lover' the single (1 track) and 'Lover' the album (18), in
        the same year, are two albums, whichever is wanted first; so are an EP and an
        album, and a maxi-single (the title track and its remixes) and its album, or any
        two listings where the smaller has under three quarters of the larger's tracks."""
        cases = {"single first": (1, 18), "album first": (18, 1), "EP and album": (6, 14),
                 "maxi-single and album": (6, 11), "just under three quarters": (11, 15)}
        for n, (name, sizes) in enumerate(cases.items()):
            with self.subTest(name):
                keys = [f"sp-{n}-{tracks}" for tracks in sizes]
                for key, tracks in zip(keys, sizes, strict=True):
                    self.st.wants.upsert_want(key, f"Artist {n}", "Lover", 2019, tracks, "playlist:Mix", cfg=CFG)
                self._apart(*keys, f"R2-1: {name}: {sizes[0]} and {sizes[1]} tracks merged")

    def test_a_grabbed_single_does_not_hold_back_its_album(self) -> None:
        """ACQ-3 (R2-1): the hold-back uses the same rule: a grabbed title-track single does
        not hold back the album."""
        self.st.wants.upsert_want("sp-single", "Taylor Swift", "Lover", 2019, 1, "saved_albums", cfg=CFG)
        single = self.st.wants.want_id_by_key("sp-single")
        self.st.want_status.set_status(single, "done", "", from_statuses=("wanted",))
        self.st.wants.upsert_want("sp-album", "Taylor Swift", "Lover", 2019, 18, "saved_albums", cfg=CFG)
        self.st._conn.execute("UPDATE wants SET status='grabbed' WHERE id=?", (single,))
        self.st._conn.commit()
        due = [w.spotify_album_id for w in self.st.hunt_queue.eligible_for_hunt(50)]
        self.assertIn("sp-album", due, "R2-1: the album was held back by its single's grab")

    def test_comparable_or_unknown_sizes_still_merge(self) -> None:
        """ACQ-3 (R2-1, R2r-5, R3-2/K4): one album listed with 10 tracks in one place and
        12 or 13 in others (bonus tracks), or with its size unknown, is one want; so is
        one whose smaller listing has exactly three quarters of the larger's tracks."""
        self.st.wants.upsert_want("sp-y12", "Artist Y", "Deluxe Record", 2026, 12, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-y16", "Artist Y", "Deluxe Record", 2026, 16, "saved_albums", cfg=CFG)
        self.assertEqual(self.st.wants.want_by_key("sp-y16").id, self.st.wants.want_by_key("sp-y12").id,
                         "R3-2/K4: 12 and 16 tracks, three quarters exactly, were kept apart")
        self.st.wants.upsert_want("sp-12", "Artist Z", "New Record", 2026, 12, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-13", "Artist Z", "New Record", 2026, 13, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-10", "Artist Z", "New Record", 2026, 10, "saved_albums", cfg=CFG)
        self.st.wants.upsert_want("sp-unknown", "Artist Z", "New Record", 2026, None, "saved_albums", cfg=CFG)
        ids = {self.st.wants.want_by_key(k).id for k in ("sp-12", "sp-13", "sp-10", "sp-unknown")}
        self.assertEqual(len(ids), 1, "R2-1: one album's listings were kept apart")

    def test_same_album_same_year_still_merges(self) -> None:
        """ACQ-3: the same artist, title and year under two keys is one want."""
        self.st.wants.upsert_want("sp-z", "Artist Z", "New Record", 2026, 12, "saved_albums", cfg=CFG)
        self.assertFalse(self.st.wants.upsert_want("sp-z2", "Artist Z", "New Record", 2026, 12, "saved_albums", cfg=CFG))
        self.assertEqual(self.st.wants.want_by_key("sp-z2").id, self.st.wants.want_by_key("sp-z").id)


if __name__ == "__main__":
    unittest.main()
