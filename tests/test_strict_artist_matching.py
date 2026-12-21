"""ACQ-5: strict, whole-token artist matching (``matching``) guards the slskd
album-only tier, YouTube Music scoring and Prowlarr ranking, so another
artist's album with the same title is never grabbed."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from music_scout.clients.prowlarr import Release, rank
from music_scout.clients.ytmusic import search as ytmusic_search
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services import hunting

# (wanted artist, candidate artist) pairs from the audit.
WRONG_ARTIST = [
    ("Red Hot Chili Peppers", "Simply Red"),
    ("Air", "Fairground Attraction"),
    ("The The", "The Beatles"),
]
SAME_ARTIST = [
    ("The Beatles", "Beatles"),
    ("Beatles", "The Beatles"),
    ("Calvin Harris feat. Rihanna", "Calvin Harris"),
    ("Calvin Harris", "Calvin Harris feat. Rihanna"),
    ("R.E.M.", "REM"),
    ("The The", "The The"),
    ("The The feat. Neneh Cherry", "The The"),
]


def _peer(folder: str, tracks: int = 3) -> dict:
    return {
        "username": "peer",
        "hasFreeUploadSlot": True,
        "files": [
            {"filename": f"Music\\{folder}\\{i:02d} - Song.flac", "size": 30_000_000}
            for i in range(1, tracks + 1)
        ],
    }


class AlbumOnlyTierTests(unittest.TestCase):
    """The artist-less ("Greatest Hits") slskd tier must still be about the wanted artist."""

    def _would_grab(self, want_artist: str, folder: str) -> int:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": td}, clear=True):
                cfg = MusicScoutConfig.from_env()
            slskd = mock.MagicMock()
            slskd.search.side_effect = lambda text, _t: [_peer(folder)] if text == "greatest hits" else []
            with MusicScoutState(cfg.state_db) as st:
                st.wants.upsert_want("req:1", want_artist, "Greatest Hits", 1992, 3, "request", cfg=cfg)
                stats = hunting.hunt(cfg, st, slskd, None, False, 1, time.time() + 60)
            return stats["would_grab"]

    def test_album_only_tier_rejects_other_artists_folders(self) -> None:
        """ACQ-5: one shared artist token ("red") is not the wanted artist."""
        for want_artist, cand_artist in WRONG_ARTIST:
            with self.subTest(want=want_artist, cand=cand_artist):
                self.assertEqual(
                    self._would_grab(want_artist, f"{cand_artist}\\Greatest Hits"),
                    0,
                    f"ACQ-5: {want_artist!r} want grabbed {cand_artist!r}'s Greatest Hits",
                )

    def test_album_only_tier_keeps_the_wanted_artists_folder(self) -> None:
        """ACQ-5: strict matching still accepts the real artist."""
        for want_artist, cand_artist in SAME_ARTIST:
            with self.subTest(want=want_artist, cand=cand_artist):
                self.assertEqual(self._would_grab(want_artist, f"{cand_artist} - Greatest Hits"), 1)


class YtMusicScoringTests(unittest.TestCase):
    def test_other_artist_scores_zero(self) -> None:
        """ACQ-5: "Air" is not a substring match for "Fairground Attraction"."""
        for want_artist, cand_artist in WRONG_ARTIST:
            with self.subTest(want=want_artist, cand=cand_artist):
                self.assertEqual(
                    ytmusic_search.score_album_match(want_artist, "Moon Safari", (cand_artist,), "Moon Safari"),
                    0.0,
                    f"ACQ-5: YouTube Music accepted {cand_artist!r} for {want_artist!r}",
                )

    def test_same_artist_still_scores(self) -> None:
        """ACQ-5: "The"-prefix and featured-artist variants of the same artist still match."""
        for want_artist, cand_artist in SAME_ARTIST:
            with self.subTest(want=want_artist, cand=cand_artist):
                self.assertGreaterEqual(
                    ytmusic_search.score_album_match(want_artist, "Moon Safari", (cand_artist,), "Moon Safari"),
                    60.0,
                )


class ProwlarrRankTests(unittest.TestCase):
    @staticmethod
    def _titles(want_artist: str, cand_artist: str) -> list[str]:
        rel = Release(f"{cand_artist} - Greatest Hits FLAC", "g", 1, "IDX", "usenet", 300_000_000, None, True, 1.0)
        kept = rank([rel], want_artist, "Greatest Hits", prefer_lossless=True, lossless_only=False, tried=set())
        return [r.title for r in kept]

    def test_other_artist_release_rejected(self) -> None:
        """ACQ-5: Prowlarr keeps rejecting other artists' releases."""
        for want_artist, cand_artist in WRONG_ARTIST:
            with self.subTest(want=want_artist, cand=cand_artist):
                self.assertEqual(self._titles(want_artist, cand_artist), [])

    def test_same_artist_release_kept(self) -> None:
        """ACQ-5: Prowlarr accepts "The"-prefix and featured-artist variants."""
        for want_artist, cand_artist in SAME_ARTIST:
            with self.subTest(want=want_artist, cand=cand_artist):
                self.assertEqual(len(self._titles(want_artist, cand_artist)), 1)


if __name__ == "__main__":
    unittest.main()
