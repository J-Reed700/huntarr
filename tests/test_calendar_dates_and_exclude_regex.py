"""ACQ-9: (a) the release calendar compares MusicBrainz dates after
normalizing their precision, so year-only and year-month dates are kept;
(b) an invalid playlist-exclude regex is logged and ignored instead of
breaking every mirror pass.

Review D-3: the calendar's read path (``/api/calendar``, ``/calendar.ics``)
uses the same period-end rule, so a stored year-only release is shown.
Review D-19: the exclude compiler lives in ``domain``."""
from __future__ import annotations

import ast
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients import mb
from music_scout.clients.spotify import SpAlbum, SpPlaylist, SpTrack
from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.throttle import Throttle
from music_scout.services import pipeline, playlist_sync
from music_scout.web.context import Ctx
from music_scout.web.routes import discover

MBID = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"


def _cfg(tmp: str, **extra: str) -> MusicScoutConfig:
    env = {"MUSIC_SCOUT_STATE_DIR": tmp, "NAVIDROME_USER": "nd", "NAVIDROME_PASS": "pw", **extra}
    with mock.patch.dict(os.environ, env, clear=True):
        return MusicScoutConfig.from_env()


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
            with MusicScoutState(cfg.state_db) as st:
                st.artists.follow_artist(MBID, "Band")
                with mock.patch.object(mb, "artist_release_groups", return_value=rgs), \
                     mock.patch.object(mb, "rg_track_count", return_value=None):
                    pipeline.watch_artists(cfg, st, None, time.time() + 60)
                stored = {r["rgid"] for r in st.artists.calendar_rows("0000", "9999")}
        self.assertIn("rg-year", stored, "ACQ-9: a year-only release date dropped out of the calendar")
        self.assertIn("rg-month", stored, "ACQ-9: a year-month release date dropped out of the calendar")
        self.assertNotIn("rg-old", stored)


class CalendarRouteDatePrecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.cfg = _cfg(self._td.name)
        year = int(time.strftime("%Y"))
        with MusicScoutState(self.cfg.state_db) as st:
            for rgid, date in [
                ("rg-year", str(year)),
                ("rg-month", time.strftime("%Y-%m")),
                ("rg-next", str(year + 1)),
                ("rg-gone", str(year - 2)),
            ]:
                st.artists.upsert_calendar(rgid, MBID, "Band", rgid, date, "album")
        patcher = mock.patch("music_scout.web.common.annotate_owned", lambda *_a, **_k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_calendar_route_lists_year_and_month_precision_releases(self) -> None:
        """D-3: a current-year "YYYY" and current-month "YYYY-MM" release are shown."""
        body = json.loads(discover.calendar(Ctx(None, self.cfg, "GET", "/api/calendar", {}, {}, throttle=Throttle(), refusals=RefusalTally())).body)
        self.assertEqual([r["rgid"] for r in body["upcoming"]], ["rg-next"])
        self.assertCountEqual(
            [r["rgid"] for r in body["recent"]],
            ["rg-year", "rg-month"],
            "D-3: a stored year- or month-precision release is missing from /api/calendar",
        )

    def test_ics_feed_keeps_releases_whose_period_has_not_ended(self) -> None:
        """D-3: the iCal feed (today onwards) keeps this year's and this month's releases."""
        body = discover.calendar_ics(Ctx(None, self.cfg, "GET", "/calendar.ics", {}, {}, throttle=Throttle(), refusals=RefusalTally())).body.decode()
        self.assertEqual(
            sorted(line[4:].split("@")[0] for line in body.split("\r\n") if line.startswith("UID:")),
            ["rg-month", "rg-next", "rg-year"],
        )

    def test_ics_feed_dates_an_open_period_from_today_and_says_the_day_is_unknown(self) -> None:
        """Review D-29: a year- or month-precision release whose period has
        begun is dated today, not on the period's first day in the past; a
        later period starts on its first day; the summary says the day is
        unknown unless the date is a full one."""
        next_year = int(time.strftime("%Y")) + 1
        with MusicScoutState(self.cfg.state_db) as st:
            st.artists.upsert_calendar("rg-day", MBID, "Band", "rg-day", f"{next_year}-03-15", "album")
        body = discover.calendar_ics(Ctx(None, self.cfg, "GET", "/calendar.ics", {}, {}, throttle=Throttle(), refusals=RefusalTally())).body.decode()
        events = {}
        for block in body.split("BEGIN:VEVENT")[1:]:
            fields = dict(line.split(":", 1) for line in block.strip().split("\r\n") if ":" in line)
            events[fields["UID"].split("@")[0]] = (fields["DTSTART;VALUE=DATE"], fields["SUMMARY"])
        today = time.strftime("%Y%m%d")
        self.assertEqual(events, {
            "rg-year": (today, f"Band — rg-year ({time.strftime('%Y')}\\, day unknown)"),
            "rg-month": (today, f"Band — rg-month ({time.strftime('%b %Y')}\\, day unknown)"),
            "rg-next": (f"{next_year}0101", f"Band — rg-next ({next_year}\\, day unknown)"),
            "rg-day": (f"{next_year}0315", "Band — rg-day"),
        })

    def test_period_start_is_the_first_day_a_date_can_mean(self) -> None:
        """Review D-29: the counterpart of ``period_end``."""
        self.assertEqual(domain.period_start("2026"), "2026-01-01")
        self.assertEqual(domain.period_start("2026-09"), "2026-09-01")
        self.assertEqual(domain.period_start("2026-09-17"), "2026-09-17")


class PlaylistExcludeHomeTests(unittest.TestCase):
    def test_exclude_regex_compiler_lives_in_domain(self) -> None:
        """D-19: playlist_sync gets the compiler from domain (L0), not from its peer spsync."""
        self.assertIsNone(domain.compile_playlist_exclude("[unclosed"))
        self.assertIsNotNone(domain.compile_playlist_exclude("^daily").match("Daily Mix"))
        tree = ast.parse(Path(playlist_sync.__file__).read_text())
        imported: set[str] = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    imported.add(a.name)
            elif isinstance(n, ast.ImportFrom):
                if n.module:
                    imported.add(n.module)
                for a in n.names:
                    imported.add(f"{n.module}.{a.name}" if n.module else a.name)
        self.assertFalse(
            any(imp == "spsync" or imp.endswith(".spsync") for imp in imported),
            f"playlist_sync must not import spsync: {sorted(imported)}",
        )


class InvalidExcludeRegexTests(unittest.TestCase):
    def test_invalid_exclude_regex_is_logged_and_ignored(self) -> None:
        """ACQ-9: MUSIC_SCOUT_PLAYLIST_EXCLUDE="[" no longer aborts the mirror."""
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(td, MUSIC_SCOUT_PLAYLIST_EXCLUDE="[unclosed")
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
            with MusicScoutState(cfg.state_db) as st, \
                 mock.patch("music_scout.services.playlist_sync.SubsonicClient", return_value=sub), \
                 self.assertLogs("music_scout", "WARNING") as logs:
                st.spotify.upsert_playlist("p1", "Mix", 1)
                st.spotify.set_playlist_flag("p1", "mirror", True)
                try:
                    stats = pipeline.mirror(cfg, spotify, st, True, time.time() + 60)
                except Exception as exc:  # noqa: BLE001
                    self.fail(f"ACQ-9: an invalid exclude regex broke the mirror: {exc!r}")
        self.assertEqual(stats["playlists"], 1)
        self.assertTrue(any("[unclosed" in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()
