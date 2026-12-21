"""A YouTube Music download that is deferred (the pass deadline is too close, yt-dlp
could not run) or unavailable hands its claim back: the want is wanted again and the
playlist untried, so the next pass can download it (D-6, DATA-8)."""
from __future__ import annotations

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
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.services import hunting
from tests.scheduler_harness import make_cfg

PLAYLIST_ID = "OLAK5uy_deferred01"


def _candidate() -> ytmusic_search.YtAlbumCandidate:
    return ytmusic_search.YtAlbumCandidate(
        browse_id="MPREb_d",
        playlist_id=PLAYLIST_ID,
        title="War",
        credits=("U2",),
        year=1983,
        track_count=2,
        kind="album",
        url=f"https://music.youtube.com/playlist?list={PLAYLIST_ID}",
        score=95.0,
    )


class YtMusicDeferralKeepsTheWant(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = make_cfg(Path(self._tmp.name))
        self.cfg.state_dir.mkdir(parents=True)
        self.st = MusicScoutState(self.cfg.state_db)
        self.addCleanup(reset_schema_cache)
        self.addCleanup(self.st.close)
        self.st.wants.upsert_want("request:u2-war", "U2", "War", 1983, 2, "request", cfg=self.cfg)
        self.wid = self.st.wants.want_id_by_key("request:u2-war")

    def _fallback_raising(self, exc: ytmusic_errors.YtMusicError) -> tuple[str | None, list[str]]:
        """Run the fallback with a download that raises *exc*; return its result and
        the want's status while the download ran."""
        during: list[str] = []

        def download(*_args, **_kwargs):
            during.append(self.st.wants.get_want(self.wid).status)
            raise exc

        want = self.st.wants.get_want(self.wid)
        with (
            mock.patch.object(ytmusic_search, "search_albums", return_value=[_candidate()]),
            mock.patch.object(ytmusic_download, "download_album", side_effect=download),
        ):
            out = hunting._ytmusic_fallback(
                self.cfg, self.st, want, True, set(), deadline=time.time() + 3600
            )
        return out, during

    def _assert_handed_back(self, label: str) -> None:
        want = self.st.wants.get_want(self.wid)
        self.assertEqual(want.status, "wanted", f"D-6: a {label} download stranded the claim")
        self.assertFalse(want.grabbed_username, f"D-6: a {label} download kept the claim's peer")
        self.assertEqual(self.st.grabs.tried_candidates(self.wid), set(),
                         f"D-6: a {label} download blamed the playlist")

    def test_a_deferred_download_hands_the_want_back(self) -> None:
        out, during = self._fallback_raising(ytmusic_errors.YtMusicDeferred("pass deadline too close"))
        self.assertEqual(during, ["grabbed"], "the download ran without a claim")
        self.assertEqual(out, "deferred")
        self._assert_handed_back("deferred")

    def test_an_unavailable_download_hands_the_want_back(self) -> None:
        out, during = self._fallback_raising(ytmusic_errors.YtMusicUnavailable("yt-dlp is missing"))
        self.assertEqual(during, ["grabbed"], "the download ran without a claim")
        self.assertEqual(out, "unavailable")
        self._assert_handed_back("unavailable")


if __name__ == "__main__":
    unittest.main()
