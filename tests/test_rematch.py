"""Adversarial & unit tests for MusicBrainz re-match and fuzzy library safety."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from huntarr import libops, library, mb
from huntarr.config import HuntarrConfig
from huntarr.helpers import library_rematch
from huntarr.state import HuntarrState

_UUID_A = "11111111-2222-3333-4444-555555555555"
_UUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_UUID_C = "99999999-8888-7777-6666-555555555555"


class RematchMBTests(unittest.TestCase):
    def test_extract_mbid_accepts_bare_and_url(self) -> None:
        self.assertEqual(mb.extract_mbid(_UUID_A.upper()), _UUID_A)
        self.assertEqual(
            mb.extract_mbid(f"https://musicbrainz.org/release/{_UUID_B}?foo=bar"),
            _UUID_B,
        )
        self.assertIsNone(mb.extract_mbid("not-a-uuid"))
        self.assertIsNone(mb.extract_mbid(""))

    @patch("huntarr.mb.mb_get")
    def test_search_releases_direct_mbid_and_release_group_url(self, mock_get: MagicMock) -> None:
        mock_get.return_value = {
            "id": _UUID_A,
            "title": "OK Computer",
            "date": "1997-06-16",
            "country": "GB",
            "status": "Official",
            "artist-credit": [{"name": "Radiohead"}],
            "release-group": {"id": _UUID_B, "primary-type": "Album"},
            "media": [{"format": "CD", "track-count": 12}],
            "label-info": [{"label": {"name": "Parlophone"}}],
        }
        res = mb.search_releases(f"https://musicbrainz.org/release/{_UUID_A}")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["id"], _UUID_A)
        self.assertEqual(res[0]["tracks"], 12)
        self.assertTrue(mock_get.call_args.args[0].startswith(f"/release/{_UUID_A}"))

        # Pasting a release-group URL queries /release?release-group=... instead of 404ing
        mock_get.return_value = {"releases": [mock_get.return_value]}
        rg_res = mb.search_releases(f"https://musicbrainz.org/release-group/{_UUID_B}")
        self.assertEqual(len(rg_res), 1)
        self.assertEqual(mock_get.call_args.args[0], "/release")
        self.assertEqual(mock_get.call_args.args[1]["release-group"], _UUID_B)

    @patch("huntarr.mb.mb_get")
    def test_search_404_returns_empty_not_503(self, mock_get: MagicMock) -> None:
        mock_get.side_effect = mb.MBNotFound("404")
        self.assertEqual(mb.search_releases(_UUID_A), [])
        self.assertEqual(mb.search_recordings(_UUID_A), [])
        self.assertEqual(mb.search_artists(_UUID_A), [])

    @patch("huntarr.mb.mb_get")
    def test_free_text_lucene_searches_both_title_and_artist(self, mock_get: MagicMock) -> None:
        mock_get.return_value = {"releases": []}
        mb.search_releases("Taylor Swift - Red")
        q = mock_get.call_args.args[1]["query"]
        self.assertIn("artist:Taylor", q)
        self.assertIn("release:Red", q)
        self.assertNotIn(r"release:\-", q)

        # Punctuation-only band names ("!!!") still produce a query
        mb.search_releases("!!!")
        self.assertTrue(mock_get.call_args.args[1]["query"])

    @patch("huntarr.mb.mb_get")
    def test_release_detail_extracts_tracklist(self, mock_get: MagicMock) -> None:
        mock_get.return_value = {
            "id": _UUID_A,
            "title": "In Rainbows",
            "date": "2007-10-10",
            "artist-credit": [{"name": "Radiohead"}],
            "release-group": {"id": _UUID_B, "primary-type": "Album"},
            "media": [
                {
                    "position": 1,
                    "format": "Digital Media",
                    "track-count": 2,
                    "tracks": [
                        {
                            "number": "1",
                            "position": 1,
                            "title": "15 Step",
                            "length": 237000,
                            "recording": {"id": _UUID_C, "title": "15 Step"},
                        },
                    ],
                }
            ],
        }
        det = mb.release_detail(_UUID_A)
        self.assertEqual(det["album"], "In Rainbows")
        self.assertEqual(len(det["tracklist"]), 1)
        self.assertEqual(det["tracklist"][0]["recording_id"], _UUID_C)


class RematchJobTests(unittest.TestCase):
    def test_start_rematch_uses_library_kind_and_equals_argv(self) -> None:
        cfg = HuntarrConfig.from_env()
        jobs = MagicMock()
        jobs.start_beets.return_value = {"ok": True, "job": {"id": "j1"}}

        # Leading-dash artist "-M-" and trailing-space artist "Daft Punk " must not break argparse
        spec = libops.ArtistRematch(
            artist="-M- ", new_name="-M-", mbid=_UUID_C, sort_name="M",
        )
        argv = spec.to_argv()
        self.assertIn("--artist=-M- ", argv)
        self.assertIn("--new-name=-M-", argv)

        res = libops.start_rematch(cfg, jobs, spec, label="-M-  → -M-", apply=True)
        self.assertTrue(res["ok"])
        kw = jobs.start_beets.call_args.kwargs
        self.assertEqual(kw["kind"], "library")
        self.assertEqual(kw["meta"]["op"], "rematch")
        self.assertEqual(kw["meta"]["artist"], "-M- ")
        self.assertEqual(kw["meta"]["new_name"], "-M-")

        # Verify argparse inside library_rematch parses leading-dash values without SystemExit(2)
        with patch.dict(library_rematch._HANDLERS, {"artist": lambda a: (self.assertEqual(a.artist, "-M- "), 0)[1]}):
            rc = library_rematch.main(argv)
            self.assertEqual(rc, 0)

    def test_on_library_job_syncs_renamed_artist_and_logs_on_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "huntarr.db"
            with HuntarrState(db_path) as st:
                st.follow_artist("old-mbid-1", "Radio Head")
                st.follow_artist("old-mbid-2", "radio head ")
                st.upsert_want(
                    spotify_album_id="sp1",
                    artist="Radio Head",
                    album="Kid A",
                    year=2000,
                    track_count=10,
                    source="saved_albums",
                )
            cfg = HuntarrConfig.from_env()
            cfg = type(cfg)(**{**cfg.__dict__, "state_db": db_path})
            jobs = MagicMock()
            jobs.cfg = cfg

            libops.on_library_job(
                jobs,
                {
                    "id": "j1",
                    "status": "ok",
                    "mode": "apply",
                    "meta": {
                        "op": "rematch",
                        "rematch_kind": "artist",
                        "artist": "Radio Head",
                        "new_name": "Radiohead",
                        "mbid": _UUID_C,
                        "label": "Radio Head → Radiohead",
                        "requested_by": "josh",
                    },
                },
            )

            with HuntarrState(db_path) as st:
                followed = st.followed_artists()
                self.assertEqual(len(followed), 1)
                self.assertEqual(followed[0]["name"], "Radiohead")
                self.assertEqual(followed[0]["mbid"], _UUID_C)
                w = st._conn.execute("SELECT artist FROM wants WHERE spotify_album_id='sp1'").fetchone()
                self.assertEqual(w[0], "Radiohead")
                ev = st._conn.execute("SELECT kind FROM events WHERE kind='rematch'").fetchone()
                self.assertIsNotNone(ev)

    def test_rematch_specs_enforce_invariants(self) -> None:
        with self.assertRaises(ValueError):
            libops.AlbumRematch(album_id=0, mbid=_UUID_A)
        with self.assertRaises(ValueError):
            libops.TrackRematch(item_id=-1, mbid=_UUID_A)
        with self.assertRaises(ValueError):
            libops.ArtistRematch(artist="Radiohead", new_name="   ", mbid=_UUID_A)


class FuzzyLibraryCollisionGuardTests(unittest.TestCase):
    def test_band_names_with_punctuation_never_split(self) -> None:
        self.assertEqual(library._artist_keys("Earth, Wind & Fire"), {"earth wind fire"})
        self.assertEqual(library._artist_keys("Tyler, The Creator"), {"tyler the creator"})
        self.assertEqual(library._artist_keys("Belle and Sebastian"), {"belle and sebastian"})
        self.assertEqual(library._artist_keys("AC/DC"), {"ac dc"})
        # Explicit collaboration joiners still split cleanly
        self.assertIn("travis scott", library._artist_keys("Travis Scott feat. Drake"))
        self.assertIn("drake", library._artist_keys("Travis Scott feat. Drake"))
        self.assertIn("kanye west", library._artist_keys("Kanye West / Kid Cudi"))

    def test_sequels_volumes_and_live_editions_never_collide(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "musiclibrary.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE albums (id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT, mb_releasegroupid TEXT);
                CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, tracktotal INTEGER, format TEXT, disctotal INTEGER, disc INTEGER);
                INSERT INTO albums VALUES (1, 'Hans Zimmer', 'Dune: Part One', 'rg1');
                INSERT INTO items VALUES (1, 1, 1, 'FLAC', 1, 1);
                INSERT INTO albums VALUES (2, 'Fleetwood Mac', 'Rumours: Live', 'rg2');
                INSERT INTO items VALUES (2, 2, 1, 'FLAC', 1, 1);
                INSERT INTO albums VALUES (3, 'Radiohead', 'Kid A: Collector Subtitle', 'rg3');
                INSERT INTO items VALUES (3, 3, 1, 'FLAC', 1, 1);
                """
            )
            conn.commit()
            conn.close()

            with library.BeetsLibrary(db) as lib:
                # Dune: Part One must NOT satisfy Dune: Part Two!
                self.assertFalse(lib.owned("Hans Zimmer", "Dune: Part Two", 1, 0.8).owned)
                # Rumours: Live must NOT satisfy studio Rumours!
                self.assertFalse(lib.owned("Fleetwood Mac", "Rumours", 1, 0.8).owned)
                # One-way benign subtitle on library album DOES satisfy bare want title!
                self.assertTrue(lib.owned("Radiohead", "Kid A", 1, 0.8).owned)


if __name__ == "__main__":
    unittest.main()
