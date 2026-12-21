"""No YouTube Music download outlasts ``ytmusic_download.MAX_DOWNLOAD_SECONDS``, however many
tracks the album has and however far off the pass deadline is: the reconciler's bound
on an unsent claim (``reconcile.unsent_claim_seconds``) counts on it (M1, E7)."""
from __future__ import annotations

import subprocess
import tempfile
import time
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
from music_scout.clients.ytmusic import (
    ytdlp,
)
from tests.scheduler_harness import make_cfg


def _candidate(track_count: int) -> ytmusic_search.YtAlbumCandidate:
    return ytmusic_search.YtAlbumCandidate(
        browse_id="MPREb_long",
        playlist_id="OLAK5uy_long01",
        title="Box Set",
        credits=("Artist",),
        year=2024,
        track_count=track_count,
        kind="album",
        url="https://music.youtube.com/playlist?list=OLAK5uy_long01",
        score=95.0,
    )


class YtMusicDownloadTimeBound(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        drop = Path(self._tmp.name) / "incoming"
        drop.mkdir()
        self.cfg = make_cfg(Path(self._tmp.name), ytmusic_drop_dir=drop)

    def _ytdlp_timeout(self, track_count: int, deadline: float | None) -> float:
        """The time limit download_album gives yt-dlp for an album of *track_count*."""
        timeouts: list[float] = []

        def run(_cfg, args, *, timeout, die_with_parent):
            timeouts.append(timeout)
            return subprocess.CompletedProcess(args, 1, "", "stopped by the test")

        with (
            mock.patch.object(ytdlp, "ytdlp_available", return_value=True),
            mock.patch.object(ytdlp, "run_ytdlp", side_effect=run),
            self.assertRaises(ytmusic_errors.YtMusicError),
        ):
            ytmusic_download.download_album(self.cfg, _candidate(track_count), deadline=deadline)
        self.assertEqual(len(timeouts), 1, timeouts)
        return timeouts[0]

    def test_a_100_track_album_is_bounded_by_the_constant(self) -> None:
        for deadline in (None, time.time() + 24 * 3600):
            with self.subTest(deadline=deadline):
                self.assertLessEqual(self._ytdlp_timeout(100, deadline), ytmusic_download.MAX_DOWNLOAD_SECONDS)

    def test_the_constant_is_the_one_bound_download_album_applies(self) -> None:
        """Lowering the constant lowers the time limit: no second literal caps it."""
        with mock.patch.object(ytmusic_download, "MAX_DOWNLOAD_SECONDS", 300):
            self.assertLessEqual(self._ytdlp_timeout(100, None), 300)


if __name__ == "__main__":
    unittest.main()
