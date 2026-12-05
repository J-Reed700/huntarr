"""ACQ-9: (a) the release calendar compares MusicBrainz dates after
normalizing their precision, so year-only and year-month dates are kept;
(b) an invalid playlist-exclude regex is logged and ignored instead of
breaking every mirror pass."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from huntarr import mb, pipeline
from huntarr.config import HuntarrConfig
from huntarr.spotify import SpAlbum, SpPlaylist, SpTrack
from huntarr.state import HuntarrState

MBID = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"


def _cfg(tmp: str, **extra: str) -> HuntarrConfig:
    env = {"HUNTARR_STATE_DIR": tmp, "NAVIDROME_USER": "nd", "NAVIDROME_PASS": "pw", **extra}
    with mock.patch.dict(os.environ, env, clear=True):
        return HuntarrConfig.from_env()


class CalendarDatePrecisionTests(unittest.TestCase):
    def test_year_and_month_precision_dates_reach_the_calendar(self) -> None:
        """ACQ-9: "YYYY" and "YYYY-MM" dates are compared as the end of their period."""
        this_year = time.strftime("%Y")
        cutoff_month = pipeline._date_minus_days(90)[:7]
        rgs = [
            {"rgid": "rg-year", "album": "Year Only", "year": int(this_year), "date": this_year, "type": "Album", "secondary": []},
            {"rgid": "rg-month", "album": "Month Only", "year": int(this_year), "date": cutoff_month, "type": "Album", "secondary": []},
            {"rgid": "rg-old", "album": "Old", "year": 2001, "date": "2001", "type": "Album", "secondary": []},
        ]
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(td)
            with HuntarrState(cfg.state_db) as st:
                st.follow_artist(MBID, "Band")
                with mock.patch.object(mb, "artist_release_groups", return_value=rgs), \
                     mock.patch.object(mb, "rg_track_count", return_value=None):
                    pipeline.watch_artists(cfg, st, None, time.time() + 60)
                stored = {r["rgid"] for r in st.calendar_rows("0000", "9999")}
        self.assertIn("rg-year", stored, "ACQ-9: a year-only release date dropped out of the calendar")
        self.assertIn("rg-month", stored, "ACQ-9: a year-month release date dropped out of the calendar")
        self.assertNotIn("rg-old", stored)


class InvalidExcludeRegexTests(unittest.TestCase):
    def test_invalid_exclude_regex_is_logged_and_ignored(self) -> None:
        """ACQ-9: HUNTARR_PLAYLIST_EXCLUDE="[" no longer aborts the mirror."""
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(td, HUNTARR_PLAYLIST_EXCLUDE="[unclosed")
            spotify = mock.MagicMock()
            spotify.playlists.return_value = [SpPlaylist("p1", "Mix", 1)]
            spotify.playlist_tracks.return_value = [
                SpTrack("t1", "One", "Art", 180, SpAlbum("a1", "Art", "Alb", 2020, 1))
            ]
            sub = mock.MagicMock()
            sub.__enter__.return_value = sub
            sub.playlists_multi.return_value = {}
            sub.search_songs.return_value = [{"id": "nd-1", "title": "One", "artist": "Art", "duration": 180}]
            sub.create_or_replace.return_value = "nd-pl-1"
            with HuntarrState(cfg.state_db) as st, \
                 mock.patch("huntarr.playlist_sync.SubsonicClient", return_value=sub), \
                 self.assertLogs("huntarr", "WARNING") as logs:
                st.upsert_playlist("p1", "Mix", 1)
                st.set_playlist_flag("p1", "mirror", True)
                try:
                    stats = pipeline.mirror(cfg, spotify, st, True, time.time() + 60)
                except Exception as exc:  # noqa: BLE001
                    self.fail(f"ACQ-9: an invalid exclude regex broke the mirror: {exc!r}")
        self.assertEqual(stats["playlists"], 1)
        self.assertTrue(any("[unclosed" in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()
