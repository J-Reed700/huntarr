"""Review D-15: the hunter gives up on slskd after three wants in a row whose
search ended in a transport error. A want that slskd answered resets the
streak; a want that ended in a transport error counts even if an earlier
tier of it was answered."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from music_scout.clients.slskd_client import SlskdError
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services import hunting


def _peer(folder: str) -> dict:
    return {
        "username": "peer",
        "hasFreeUploadSlot": True,
        "files": [
            {"filename": f"Music\\{folder}\\{i:02d} - Song.flac", "size": 30_000_000}
            for i in range(1, 4)
        ],
    }


class _ScriptedSlskd:
    """Plays one behaviour per want, in the order the hunter reaches them.

    ``down``: every query is a transport error. ``answers_then_down``: the
    first tier is answered (nothing found), the next is a transport error.
    ``found_late``: the first tier finds nothing, the album-only tier finds
    the want's folder. Wants past the end of the script are ``down``.
    """

    def __init__(self, script: list[str]) -> None:
        self._script = list(script)
        self._artist: str | None = None
        self._behaviour = ""
        self._tier = 0
        self.wants_searched: list[str] = []

    def search(self, text: str, _timeout: int) -> list[dict]:
        artist = text.split()[0]
        if artist.startswith("Artist") and artist != self._artist:
            self._artist, self._tier = artist, 0
            self._behaviour = self._script.pop(0) if self._script else "down"
            self.wants_searched.append(artist)
        self._tier += 1
        if self._behaviour == "down" or (self._behaviour == "answers_then_down" and self._tier > 1):
            raise SlskdError("connection refused")
        if self._behaviour == "found_late" and self._tier > 1:
            return [_peer(f"{self._artist} - {text}")]
        return []


class TransportStreakTests(unittest.TestCase):
    def _hunt(self, script: list[str], wants: int) -> tuple[dict[str, int], list[str]]:
        slskd = _ScriptedSlskd(script)
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": td}, clear=True):
                cfg = MusicScoutConfig.from_env()
            with MusicScoutState(cfg.state_db) as st:
                for i in range(1, wants + 1):
                    st.wants.upsert_want(f"req:{i}", f"Artist{i}", f"Album{i}", 2000, 3, "request", cfg=cfg)
                stats = hunting.hunt(cfg, st, slskd, None, False, 10, time.time() + 60)
        return stats, slskd.wants_searched

    def test_a_want_found_on_a_later_tier_resets_the_streak(self) -> None:
        """D-15: down, found on the album-only tier, then down x3: the abort
        comes only after the third error following the success."""
        stats, searched = self._hunt(["down", "found_late", "down", "down", "down"], wants=6)
        self.assertEqual(stats["would_grab"], 1)
        self.assertEqual(stats["transport_error"], 4)
        self.assertEqual(len(searched), 5, f"D-15: the streak survived a found want: {searched}")

    def test_a_want_ending_in_a_transport_error_counts_even_if_a_tier_answered(self) -> None:
        """D-15: down, answered then down, down: three wants in a row could
        not be searched, so the hunt phase stops before the fourth."""
        stats, searched = self._hunt(["down", "answers_then_down", "down"], wants=4)
        self.assertEqual(stats["transport_error"], 3)
        self.assertEqual(len(searched), 3, f"D-15: the hunter kept going after 3 failed wants: {searched}")


if __name__ == "__main__":
    unittest.main()
