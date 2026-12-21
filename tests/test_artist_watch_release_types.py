"""ACQ-7: a followed artist's release types (e.g. "single") reach the
MusicBrainz release-group query, so wanting singles actually finds them."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from music_scout.clients import mb
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services import pipeline
from tests.support.configs import make_cfg

MBID = "a74b1b7f-71a5-4011-9441-d0b5e4122711"


class ArtistWatchReleaseTypeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self._td.name}, clear=True):
            self.cfg = MusicScoutConfig.from_env()
        self.queries: list[dict] = []
        today = time.strftime("%Y-%m-%d")
        self.catalogue = [
            {"id": "rg-album", "title": "LP", "primary-type": "Album", "first-release-date": today},
            {"id": "rg-single", "title": "Hit Single", "primary-type": "Single", "first-release-date": today},
        ]

    def _mb_get(self, path: str, params: dict, **_kw) -> dict:
        self.queries.append(dict(params))
        types = {t.lower() for t in params["type"].split("|")}
        page = [rg for rg in self.catalogue if rg["primary-type"].lower() in types]
        return {"release-groups": page, "release-group-count": len(page)}

    def _watch(self, want_types: str) -> MusicScoutState:
        st = MusicScoutState(self.cfg.state_db)
        self.addCleanup(st.close)
        st.artists.follow_artist(MBID, "Band")
        st.artists.set_artist_option(MBID, want_types=want_types)
        st._conn.execute("UPDATE artists SET followed_ts=?", (int(time.time()) - 30 * 86_400,))
        st._conn.commit()
        with mock.patch.object(mb, "mb_get", side_effect=self._mb_get), \
             mock.patch.object(mb, "rg_track_count", return_value=10):
            pipeline.watch_artists(self.cfg, st, None, time.time() + 60)
        return st

    def _queried_types(self) -> set[str]:
        self.assertTrue(self.queries, "MusicBrainz was never queried")
        return {t for q in self.queries for t in q["type"].split("|")}

    def test_single_want_type_is_sent_to_musicbrainz(self) -> None:
        """ACQ-7: want_types "album,single" queries MB for singles too."""
        st = self._watch("album,single")
        self.assertIn("single", self._queried_types(), "ACQ-7: singles were never requested from MusicBrainz")
        self.assertIsNotNone(st.wants.want_by_key("release:rg:rg-single"), "ACQ-7: a wanted single was never auto-wanted")
        self.assertIsNotNone(st.wants.want_by_key("release:rg:rg-album"))

    def test_wanted_singles_stay_off_the_release_calendar(self) -> None:
        """ACQ-7: singles are fetched for auto-wants only; the release
        calendar keeps listing albums and EPs."""
        st = self._watch("album,single")
        listed = {row["rgid"] for row in st.artists.calendar_rows("0000", "9999")}
        self.assertEqual(listed, {"rg-album"}, "ACQ-7: a single landed on the album/EP release calendar")

    def test_default_types_query_album_and_ep_only(self) -> None:
        """ACQ-7: the default want types keep the album|ep query."""
        st = self._watch("album,ep")
        self.assertEqual(self._queried_types(), {"album", "ep"})
        self.assertIsNone(st.wants.want_by_key("release:rg:rg-single"))


class SinglesPaginationTests(unittest.TestCase):
    def test_many_singles_never_push_albums_past_the_page_cap(self) -> None:
        """Review D-20: singles are paged on their own, so an artist with
        hundreds of singles still has every album and EP found."""
        singles = [{"id": f"rg-s{i}", "title": f"S{i}", "primary-type": "Single"} for i in range(600)]
        albums = [{"id": f"rg-a{i}", "title": f"A{i}", "primary-type": "Album"} for i in range(3)]

        def browse(path: str, params: dict, **_kw) -> dict:
            # MusicBrainz browses an artist's release groups in one order
            # across types; here the singles come first.
            types = set(params["type"].split("|"))
            pool = [rg for rg in singles + albums if rg["primary-type"].lower() in types]
            return {"release-groups": pool[params["offset"]:params["offset"] + params["limit"]]}

        with mock.patch.object(mb, "mb_get", side_effect=browse):
            found = {rg["rgid"] for rg in mb.artist_release_groups(MBID, ("album", "ep", "single"), cfg=make_cfg())}
        albums_found = sorted(rgid for rgid in found if rgid.startswith("rg-a"))
        self.assertEqual(albums_found, ["rg-a0", "rg-a1", "rg-a2"], "D-20: singles pushed the albums past the cap")
        self.assertIn("rg-s0", found)


if __name__ == "__main__":
    unittest.main()
