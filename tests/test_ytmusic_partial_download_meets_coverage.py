"""A YouTube Music download is complete only by reconcile's own rule.

Reconcile marks an album owned at ``owned_coverage`` of its tracks (80% by
default). A download accepted below that lands in the library, never counts
as owned, and leaves the want stuck.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.ytmusic import (
    download as ytmusic_download,
)
from music_scout.clients.ytmusic import (
    errors as ytmusic_errors,
)
from music_scout.clients.ytmusic import (
    search as ytmusic_search,
)
from music_scout.core.config import MusicScoutConfig
from tests.fake_ytdlp import install_fake_ytdlp


def _writes(tracks: int, exit_code: int) -> str:
    return f"""
import pathlib, sys
_args = sys.argv[1:]
_out = pathlib.Path(_args[_args.index("-o") + 1]).parent
for n in range(1, {tracks} + 1):
    track = _out / f"{{n:02d}} - Track.m4a"
    track.write_bytes(b"m4a")
    print(f"141\\t256\\tm4a\\t{{track}}")
raise SystemExit({exit_code})
"""


def _candidate(track_count: int) -> ytmusic_search.YtAlbumCandidate:
    return ytmusic_search.YtAlbumCandidate(
        browse_id="MPREb_x",
        playlist_id="OLAK5uy_x",
        title="Album",
        credits=("Artist",),
        year=2024,
        track_count=track_count,
        kind="album",
        url="https://music.youtube.com/playlist?list=OLAK5uy_x",
        score=95.0,
    )


class PartialDownloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        tmp = Path(self._td.name)
        self.drop = tmp / "incoming"
        self.drop.mkdir()
        self.bin = tmp / "bin"
        env = {
            "MUSIC_SCOUT_STATE_DIR": str(tmp),
            "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(self.drop),
            "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS": "0",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.cfg = MusicScoutConfig.from_env()
        self.assertEqual(self.cfg.owned_coverage, 0.8)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _download(self, tracks: int, exit_code: int, track_count: int):
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.bin, _writes(tracks, exit_code))):
            return ytmusic_download.download_album(self.cfg, _candidate(track_count))

    def test_below_owned_coverage_is_refused(self) -> None:
        with self.assertRaises(ytmusic_errors.YtMusicError):
            self._download(7, 1, 10)
        self.assertEqual([p for p in self.drop.iterdir() if not p.name.startswith(".")], [])

    def test_failed_short_release_with_a_missing_track_is_refused(self) -> None:
        with self.assertRaises(ytmusic_errors.YtMusicError):
            self._download(1, 1, 2)

    def test_enough_tracks_despite_an_unavailable_one_is_kept(self) -> None:
        res = self._download(8, 1, 10)
        self.assertEqual(res.track_count, 8)


if __name__ == "__main__":
    unittest.main()
