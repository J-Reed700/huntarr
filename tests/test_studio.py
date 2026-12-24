"""Unit tests for Library Studio queries, services, rematch service, and routes."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from huntarr import libquery, rematch_service, studio_service
from huntarr.refusal import Refusal, Refused
from tests.support.configs import make_cfg


def _seed_beets_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(
        """
        CREATE TABLE albums (
            id INTEGER PRIMARY KEY,
            albumartist TEXT,
            album TEXT,
            year INTEGER,
            original_year INTEGER,
            genre TEXT,
            label TEXT,
            catalognum TEXT,
            country TEXT DEFAULT '',
            albumtype TEXT,
            albumstatus TEXT DEFAULT '',
            added REAL DEFAULT 0,
            mb_albumid TEXT,
            mb_releasegroupid TEXT,
            mb_albumartistid TEXT,
            artpath BLOB,
            comp INTEGER DEFAULT 0,
            disctotal INTEGER DEFAULT 1,
            rg_album_gain REAL
        );
        CREATE TABLE items (
            id INTEGER PRIMARY KEY,
            album_id INTEGER,
            artist TEXT,
            albumartist TEXT,
            album TEXT,
            title TEXT,
            track INTEGER,
            tracktotal INTEGER,
            disc INTEGER,
            disctotal INTEGER DEFAULT 1,
            year INTEGER,
            original_year INTEGER,
            genre TEXT,
            label TEXT,
            catalognum TEXT,
            albumtype TEXT,
            format TEXT,
            bitrate INTEGER,
            samplerate INTEGER,
            bitdepth INTEGER,
            channels INTEGER DEFAULT 2,
            length REAL,
            added REAL DEFAULT 0,
            mtime REAL DEFAULT 0,
            bpm INTEGER,
            initial_key TEXT DEFAULT '',
            lyrics TEXT,
            rg_track_gain REAL,
            mb_trackid TEXT,
            mb_albumid TEXT,
            mb_artistid TEXT DEFAULT '',
            mb_releasegroupid TEXT,
            mb_albumartistid TEXT,
            acoustid_id TEXT,
            isrc TEXT DEFAULT '',
            comments TEXT DEFAULT '',
            composer TEXT DEFAULT '',
            lyricist TEXT DEFAULT '',
            path BLOB
        );
        """
    )
    con.execute(
        "INSERT INTO albums (id, albumartist, album, year, original_year, genre, label, "
        "catalognum, albumtype, mb_albumid, mb_releasegroupid, mb_albumartistid, artpath, rg_album_gain) VALUES "
        "(1, 'Pink Floyd', 'Dark Side of the Moon', 1973, 1973, 'Progressive Rock', 'Harvest', 'SHVL 804', 'album', "
        " '11111111-1111-1111-1111-111111111111', 'rg-dsotm', 'aa-pf', '/art/1.jpg', -7.2),"
        "(2, 'Pink Floyd', 'The Dark Side of the Moon', 2011, 1973, 'progressive rock', 'EMI', 'PF2', 'album', "
        " '22222222-2222-2222-2222-222222222222', 'rg-dsotm', 'aa-pf', '', NULL),"
        "(3, 'Shouse ', 'Love Tonight ', 0, 0, 'Music', '', '', 'single', '', '', '', '', NULL),"
        "(4, 'Shouse', 'Won''t Forget You', 2022, 2022, 'House', 'Hell Beach', '', 'album', 'mb-4', 'rg-4', 'aa-s', '/art/4.jpg', -6.0),"
        "(5, 'Shouse & Guest', 'Collab Cut', 2023, 2023, 'House', '', '', 'single', 'mb-5', 'rg-5', '', '', NULL)"
    )
    con.execute(
        "INSERT INTO items (id, album_id, artist, albumartist, album, title, track, tracktotal, disc, "
        "year, genre, format, bitrate, samplerate, bitdepth, length, bpm, lyrics, rg_track_gain, "
        "mb_trackid, acoustid_id, path) VALUES "
        "(10, 1, 'Pink Floyd', 'Pink Floyd', 'Dark Side of the Moon', 'Speak to Me', 1, 2, 1, 1973, 'Progressive Rock', 'FLAC', 900000, 44100, 24, 90.0, 100, 'hey', -7.0, 't-1', 'fp-1', ?),"
        "(11, 1, 'Pink Floyd', 'Pink Floyd', 'Dark Side of the Moon', 'Breathe', 2, 2, 1, 1973, '', 'FLAC', 900000, 44100, 24, 160.0, 100, '', -7.0, 't-2', 'fp-2', ?),"
        "(12, 2, 'Pink Floyd', 'Pink Floyd', 'The Dark Side of the Moon', 'Speak to Me', 1, 1, 1, 2011, '', 'MP3', 320000, 44100, 0, 90.0, 0, '', NULL, 't-1', '', ?),"
        "(13, 3, 'Shouse ', 'Shouse ', 'Love Tonight ', '', 0, 1, 1, 0, '', NULL, 0, 0, 0, 180.0, 0, '', NULL, '', '', ?),"
        "(14, 4, 'Shouse', 'Shouse', 'Won''t Forget You', 'Track A', 1, 3, 1, 2022, 'House', 'FLAC', 900000, 44100, 16, 200.0, 124, '', -6.0, 't-14', 'fp-14', ?),"
        "(15, 4, 'Shouse', 'Shouse', 'Won''t Forget You', 'Track B', 2, 3, 1, 2022, 'House', 'FLAC', 900000, 44100, 16, 200.0, 124, '', -6.0, 't-15', 'fp-15', ?),"
        "(16, 4, 'Shouse', 'Shouse', 'Won''t Forget You', 'Track C', 3, 3, 1, 2022, 'House', 'FLAC', 900000, 44100, 16, 200.0, 124, '', -6.0, 't-16', 'fp-16', ?),"
        "(17, 5, 'Shouse & Guest', 'Shouse & Guest', 'Collab Cut', 'Collab', 1, 1, 1, 2023, '', 'MP3', 320000, 44100, 0, 190.0, 0, '', NULL, '', '', ?)",
        (
            b"/merged/Music/Pink Floyd/DSOTM (1973)/01 - Speak to Me.flac",
            b"/merged/Music/Pink Floyd/DSOTM (1973)/02 - Breathe.flac",
            b"/merged/Music/Pink Floyd/DSOTM (2011)/01 - Speak to Me.mp3",
            b"/merged/Music/Shouse/Love Tonight (0000)/01 -.flac",
            b"/merged/Music/Shouse/WFY (2022)/01 - Track A.flac",
            b"/merged/Music/Shouse/WFY (2022)/02 - Track B.relocated.flac",
            b"/merged/Music/Shouse/WFY2 (2022)/03 - Track C.flac",
            b"/merged/Music/Shouse & Guest/Collab (2023)/01 - Collab.mp3",
        ),
    )
    con.commit()
    con.close()


class LibqueryStudioTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "musiclibrary.db"
        _seed_beets_db(self.db)
        self.cfg = dataclasses.replace(
            make_cfg(),
            beets_db=self.db,
            quarantine_dir=self.root / "quarantine",
            docker_sock=self.root / "docker.sock",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_studio_health_and_editions_and_taxonomy(self) -> None:
        h = libquery.studio_health(self.cfg)
        self.assertTrue(h["supported"])
        self.assertGreaterEqual(h["score"], 0)
        self.assertLessEqual(h["score"], 100)
        self.assertEqual(h["totals"]["albums"], 5)
        self.assertEqual(h["totals"]["tracks"], 8)
        self.assertEqual(h["identity"]["missing_mb_album"], 1)
        self.assertEqual(h["metadata"]["null_format"], 1)
        self.assertEqual(h["metadata"]["blank_titles"], 1)
        self.assertEqual(h["dedup"]["duplicate_rg_groups"], 1)
        self.assertEqual(h["taxonomy"]["junk_genre_albums"], 1)
        self.assertEqual(h["taxonomy"]["genre_case_dupes"], 1)
        self.assertEqual(h["taxonomy"]["artist_case_dupes"], 1)
        self.assertEqual(h["organize"]["split_folder_albums"], 1)
        self.assertEqual(h["organize"]["relocated_files"], 1)
        self.assertEqual(h["organize"]["zero_year_folders"], 1)
        self.assertEqual(h["organize"]["blank_title_files"], 1)

        ed = libquery.duplicate_release_groups(self.cfg)
        self.assertEqual(ed["total"], 1)
        # Album #1 is lossless 24-bit 2 tracks vs Album #2 MP3 1 track -> keeper must be #1
        self.assertEqual(ed["groups"][0]["suggest_keep"], 1)

        ar = libquery.artist_hygiene(self.cfg)
        self.assertEqual(ar["case_dupes_total"], 1)
        self.assertEqual(ar["case_dupes"][0]["canonical"], "Shouse")
        self.assertEqual(ar["collab_ghosts_total"], 1)
        self.assertEqual(ar["collab_ghosts"][0]["target"], "Shouse")

        gr = libquery.genre_hygiene(self.cfg)
        self.assertEqual(gr["junk_total"], 1)
        self.assertEqual(gr["junk"][0]["genre"], "Music")
        self.assertEqual(gr["case_dupes_total"], 1)
        self.assertGreaterEqual(gr["propagatable_tracks"], 2)


class StudioServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sock = self.root / "docker.sock"
        self.sock.write_text("", encoding="utf-8")
        self.db = self.root / "musiclibrary.db"
        _seed_beets_db(self.db)
        self.cfg = dataclasses.replace(
            make_cfg(),
            beets_db=self.db,
            quarantine_dir=self.root / "quarantine",
            docker_sock=self.sock,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_start_pipeline_validates_stages_and_launches_job(self) -> None:
        jobs = mock.MagicMock()
        jobs.start_beets.return_value = {"ok": True, "job": {"id": "j1"}}

        with self.assertRaises(Refused) as ctx:
            studio_service.start_pipeline(self.cfg, jobs, stages=["bogus_stage"])
        self.assertEqual(ctx.exception.kind, Refusal.INVALID)

        res = studio_service.start_pipeline(
            self.cfg, jobs, profile="quick_hygiene", apply=True, limit=50, min_confidence=0.92
        )
        self.assertTrue(res["ok"])
        argv = jobs.start_beets.call_args.kwargs["argv"]
        self.assertIn("--apply", argv)
        self.assertIn("--limit", argv)
        self.assertIn("0.92", argv)

    def test_consolidate_rg_rejects_bad_uuid_and_launches_valid(self) -> None:
        jobs = mock.MagicMock()
        jobs.start_beets.return_value = {"ok": True, "job": {"id": "j2"}}
        with self.assertRaises(Refused):
            studio_service.consolidate_rg(self.cfg, jobs, rgid="not-a-uuid")

        rgid = "11111111-2222-3333-4444-555555555555"
        res = studio_service.consolidate_rg(self.cfg, jobs, rgid=rgid, keep_album_id=1, apply=True)
        self.assertTrue(res["ok"])
        argv = jobs.start_beets.call_args.kwargs["argv"]
        self.assertIn("--rgid", argv)
        self.assertIn(rgid, argv)
        self.assertIn("--keep-album-id", argv)
        self.assertIn("--apply", argv)

    def test_list_runs_reads_manifests_and_rollback_validates_id(self) -> None:
        run_dir = self.root / "quarantine" / "recovery" / "studio_runs" / "core_tags_20261224_1"
        run_dir.mkdir(parents=True)
        (run_dir / "manifest.json").write_text(
            json.dumps({
                "run_id": "core_tags_20261224_1",
                "profile": "repair_core_tags",
                "mode": "apply",
                "stages": ["core_tags"],
                "tag_changes": [{"entity": "item", "entity_id": 1, "field": "title", "before": "a", "after": "b"}],
                "moved_files": [],
            }),
            encoding="utf-8",
        )
        listed = studio_service.list_runs(self.cfg)
        self.assertEqual(len(listed["runs"]), 1)
        self.assertEqual(listed["runs"][0]["tag_changes_count"], 1)

        jobs = mock.MagicMock()
        jobs.start_beets.return_value = {"ok": True, "job": {"id": "j3"}}
        with self.assertRaises(Refused):
            studio_service.rollback_run(self.cfg, jobs, "../escape")
        res = studio_service.rollback_run(self.cfg, jobs, "core_tags_20261224_1", apply=True)
        self.assertTrue(res["ok"])

    def test_rematch_preview_and_apply(self) -> None:
        dk = mock.MagicMock()
        dk.exec_run.return_value = {
            "exit_code": 0,
            "output": json.dumps({"ok": True, "album_id": 1, "candidates": [{"release_id": "11111111-2222-3333-4444-555555555555", "confidence": 0.96}]}),
        }
        prev = rematch_service.preview_album_rematch(self.cfg, dk, 1)
        self.assertTrue(prev["ok"])
        self.assertEqual(len(prev["candidates"]), 1)

        jobs = mock.MagicMock()
        jobs.start_beets.return_value = {"ok": True, "job": {"id": "j4"}}
        with self.assertRaises(Refused):
            rematch_service.apply_album_rematch(self.cfg, jobs, album_id=1, release_id="bad")
        with mock.patch.object(
            libquery, "album", return_value={"id": 1, "artist": "Pink Floyd", "album": "Dark Side of the Moon"}
        ):
            res = rematch_service.apply_album_rematch(
                self.cfg, jobs, album_id=1, release_id="11111111-2222-3333-4444-555555555555"
            )
        self.assertTrue(res["ok"])
        self.assertIn("--release-id", jobs.start_beets.call_args.kwargs["argv"])


if __name__ == "__main__":
    unittest.main()
