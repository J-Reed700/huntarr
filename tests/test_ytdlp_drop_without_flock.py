"""Review D-23: a drop folder whose filesystem refuses flock (ENOLCK, as on
an NFSv3 mount without a reachable lock manager) must not defer every
YouTube Music download forever. Run-folder locks are best effort there: the
download runs unlocked, the orphan sweep falls back to its age guard alone,
and the operator is warned once."""
from __future__ import annotations

import errno
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.ytmusic import download as ytmusic_download
from music_scout.clients.ytmusic import search as ytmusic_search
from music_scout.core import lock
from music_scout.core.config import MusicScoutConfig
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp


def _candidate() -> ytmusic_search.YtAlbumCandidate:
    return ytmusic_search.YtAlbumCandidate(
        browse_id="MPREb_n",
        playlist_id="OLAK5uy_nolock01",
        title="Album",
        credits=("Artist",),
        year=2024,
        track_count=1,
        kind="album",
        url="https://music.youtube.com/playlist?list=OLAK5uy_nolock01",
        score=95.0,
    )


class DropWithoutFlockTests(unittest.TestCase):
    def setUp(self) -> None:
        lock._warn_no_flock.cache_clear()
        self.addCleanup(lock._warn_no_flock.cache_clear)

    def test_downloads_run_unlocked_and_old_orphans_are_swept(self) -> None:
        """D-23: both downloads finish, a two-hour-old orphan staging folder
        is swept, and one WARNING covers both downloads."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            env = {
                "MUSIC_SCOUT_STATE_DIR": td,
                "MUSIC_SCOUT_YTMUSIC_FALLBACK": "1",
                "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(drop),
                "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS": "0",
                **install_fake_ytdlp(tmp / "bin", WRITE_ONE_TRACK),
            }
            orphan = drop / ".music_scout_yt_deadbeef0000"
            orphan.mkdir()
            (orphan / "part.m4a").write_bytes(b"x")
            old = time.time() - 7200
            os.utime(orphan, (old, old))
            no_locks = OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
            with mock.patch.dict(os.environ, env, clear=True):
                cfg = MusicScoutConfig.from_env()
                with mock.patch("music_scout.core.lock.fcntl.flock", side_effect=no_locks), \
                        self.assertLogs("music_scout", "WARNING") as logs:
                    results = [ytmusic_download.download_album(cfg, _candidate(), deadline=time.time() + 600) for _ in range(2)]
            self.assertEqual([len(r.files) for r in results], [1, 1])
            self.assertFalse(orphan.exists(), "D-23: the old orphan was not swept")
            warnings = [r.getMessage() for r in logs.records if r.name == "music_scout.core.lock"]
            self.assertEqual(len(warnings), 1, warnings)
            self.assertIn(os.strerror(errno.ENOLCK), warnings[0])


if __name__ == "__main__":
    unittest.main()
