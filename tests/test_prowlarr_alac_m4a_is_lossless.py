"""``m4a`` is a container: ALAC in it is lossless.

The lossy pattern matched any ``m4a``, so a ``[ALAC M4A]`` release was
ranked as lossy and refused for a lossless-only want.
"""
from __future__ import annotations

import unittest

from music_scout.clients.prowlarr import _parse


def _lossless(title: str) -> bool:
    return _parse({"guid": "g", "indexerId": 1, "title": title}).lossless


class AlacM4aTest(unittest.TestCase):
    def test_alac_in_m4a_is_lossless(self) -> None:
        self.assertTrue(_lossless("Artist - Album (2020) [ALAC M4A]"))
        self.assertTrue(_lossless("Artist - Album [M4A ALAC 24bit]"))

    def test_m4a_without_alac_is_lossy(self) -> None:
        self.assertFalse(_lossless("Artist - Album [M4A]"))
        self.assertFalse(_lossless("Artist - Album [AAC M4A] FLAC"))

    def test_other_lossy_tags_still_win(self) -> None:
        self.assertFalse(_lossless("Artist - Album [ALAC] 320kbps"))


if __name__ == "__main__":
    unittest.main()
