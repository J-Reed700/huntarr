"""Tests for cover art and library metadata on /api/want, /api/pulse, and /api/library/album_art."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout.data.audit import RefusalTally
from music_scout.data.library import library
from music_scout.data.state import MusicScoutState
from music_scout.infra.throttle import Throttle
from music_scout.web.context import Ctx
from music_scout.web.routes import core as core_routes
from music_scout.web.routes import library as library_routes
from music_scout.web.routes import wants as wants_routes
from tests.support.configs import make_cfg

_FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32


def _create_beets_db(db_path: Path, music_root: Path) -> None:
    track_dir = music_root / "Malaa" / "How it is (2022) [Single]"
    track_dir.mkdir(parents=True, exist_ok=True)
    track_file = track_dir / "01 - How It Is.m4a"
    track_file.write_bytes(b"fake-m4a")

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE albums (
            id INTEGER PRIMARY KEY,
            albumartist TEXT,
            album TEXT,
            year INTEGER,
            genre TEXT,
            albumtype TEXT,
            mb_releasegroupid TEXT,
            mb_albumid TEXT,
            comp INTEGER,
            label TEXT,
            country TEXT,
            mb_albumartistid TEXT,
            added REAL,
            artpath BLOB,
            albumartist_sort TEXT,
            albumstatus TEXT,
            albumdisambig TEXT,
            catalognum TEXT,
            original_year INTEGER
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
            disctotal INTEGER,
            year INTEGER,
            format TEXT,
            bitrate INTEGER,
            bitdepth INTEGER,
            samplerate INTEGER,
            length REAL,
            added REAL,
            path BLOB,
            genre TEXT,
            mb_albumid TEXT,
            mb_trackid TEXT,
            mb_releasegroupid TEXT,
            comments TEXT,
            bpm INTEGER,
            grouping TEXT,
            lyrics TEXT,
            composer TEXT,
            label TEXT,
            channels INTEGER,
            encoder TEXT,
            rg_track_gain REAL,
            rg_album_gain REAL,
            acoustid_id TEXT,
            isrc TEXT,
            mtime REAL,
            initial_key TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO albums VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            48393,
            "Malaa",
            "How it is",
            2022,
            "House",
            "single",
            "637e500f-be0e-443a-b4d1-f2ded87f8784",
            "79f3b881-1f4c-4b1b-8817-365d794b21d7",
            0,
            "Illegal Music Ltd.",
            "XW",
            "a0d47559-6ffc-464a-a4d6-30777e5c76f7",
            1700000000.0,
            b"",
            "Malaa",
            "Official",
            "",
            "00602448080035",
            2022,
        ),
    )
    conn.execute(
        "INSERT INTO items VALUES (" + ",".join("?" * 36) + ")",
        (
            186764,
            48393,
            "Malaa",
            "Malaa",
            "How it is",
            "How It Is",
            1,
            1,
            1,
            1,
            2022,
            "AAC",
            256005,
            16,
            44100,
            181.9,
            1700000000.0,
            str(track_file).encode("utf-8"),
            "House",
            "79f3b881-1f4c-4b1b-8817-365d794b21d7",
            "ebee8de9-ce69-4d75-a66d-65b3ae215d49",
            "637e500f-be0e-443a-b4d1-f2ded87f8784",
            "",
            0,
            "",
            "",
            "",
            "Illegal Music Ltd.",
            2,
            "Lavf",
            0.0,
            0.0,
            "",
            "FRUM72201609",
            1700000000.0,
            "",
        ),
    )
    conn.commit()
    conn.close()


class WantArtAndMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state_dir = root / "state"
        self.music_root = root / "music"
        self.beets_db = root / "musiclibrary.db"
        self.state_dir.mkdir(parents=True)
        self.music_root.mkdir(parents=True)
        _create_beets_db(self.beets_db, self.music_root)
        library.invalidate_library_cache()
        self.addCleanup(library.invalidate_library_cache)
        self.cfg = make_cfg(
            state_dir=self.state_dir,
            music_root=self.music_root,
            beets_db=self.beets_db,
            quarantine_enabled=False,
        )

    def _ctx(self, path: str, query: dict[str, list[str]] | None = None) -> Ctx:
        return Ctx(
            mock.Mock(),
            self.cfg,
            "GET",
            path,
            query or {},
            {},
            throttle=Throttle(),
            refusals=RefusalTally(),
        )

    def test_want_and_pulse_include_library_art_and_metadata_for_spotify_wants(self) -> None:
        with MusicScoutState(self.cfg.state_db) as st, st.transaction():
            st.wants.upsert_want(
                "2DjP7cXRnwyry7ji5iVYcc",
                "Malaa",
                "How it is",
                2022,
                1,
                "playlist:Pt 6 club house",
                cfg=self.cfg,
            )
            w = st.wants.want_by_key("2DjP7cXRnwyry7ji5iVYcc")
            assert w is not None
            st.want_status.set_status(
                w.id, "done", "beets album 48393 (1 items)", from_statuses=("wanted",)
            )

        want_resp = wants_routes.want(self._ctx("/api/want", {"id": [str(w.id)]}))
        self.assertEqual(want_resp.code, 200)
        want_data = json.loads(want_resp.body)
        owned = want_data["owned"]
        self.assertIsNotNone(owned)
        self.assertEqual(owned["album_id"], 48393)
        self.assertEqual(owned["rgid"], "637e500f-be0e-443a-b4d1-f2ded87f8784")
        self.assertEqual(owned["formats"], "AAC")
        self.assertEqual(owned["max_bitrate"], 256005)
        self.assertEqual(owned["label"], "Illegal Music Ltd.")
        self.assertEqual(owned["genre"], "House")
        self.assertEqual(owned["mb_albumid"], "79f3b881-1f4c-4b1b-8817-365d794b21d7")
        self.assertFalse(owned["has_art"])

        pulse_resp = core_routes.pulse(self._ctx("/api/pulse"))
        self.assertEqual(pulse_resp.code, 200)
        pulse_data = json.loads(pulse_resp.body)
        self.assertEqual(len(pulse_data["recent_done"]), 1)
        row = pulse_data["recent_done"][0]
        self.assertEqual(row["album_id"], 48393)
        self.assertEqual(row["rgid"], "637e500f-be0e-443a-b4d1-f2ded87f8784")
        self.assertEqual(row["formats"], "AAC")
        self.assertEqual(row["max_bitrate"], 256005)
        self.assertFalse(row["has_art"])

    def test_album_art_falls_back_to_embedded_cover_when_no_sidecar_file(self) -> None:
        class _FakeCovr(bytes):
            imageformat = 13

        fake_audio = SimpleNamespace(pictures=[], tags={"covr": [_FakeCovr(_FAKE_JPEG)]})
        fake_mutagen = SimpleNamespace(File=lambda _p: fake_audio)
        fake_flac = SimpleNamespace(Picture=object)
        with mock.patch.dict("sys.modules", {"mutagen": fake_mutagen, "mutagen.flac": fake_flac}):
            resp = library_routes.album_art(self._ctx("/api/library/album_art", {"id": ["48393"]}))
        self.assertEqual(resp.code, 200)
        self.assertEqual(resp.ctype, "image/jpeg")
        self.assertEqual(resp.body, _FAKE_JPEG)

    def test_album_art_rejects_embedded_path_outside_music_root(self) -> None:
        outside = Path(self.tmp.name) / "outside.m4a"
        outside.write_bytes(b"outside")
        with mock.patch("music_scout.data.library.libquery.facade.album_item_paths", return_value=[str(outside)]):
            resp = library_routes.album_art(self._ctx("/api/library/album_art", {"id": ["48393"]}))
        self.assertEqual(resp.code, 404)


if __name__ == "__main__":
    unittest.main()
