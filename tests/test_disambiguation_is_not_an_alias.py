"""A trailing parenthetical is an alias only when it is the name in another
script ("BTS (방탄소년단)"). A disambiguation in the same script ("Nirvana
(UK)", "Genesis (band)") is not a name of the artist: read as one, the want
matched any folder or credit naming "UK" or "The Band"."""
from __future__ import annotations

import unittest

from music_scout.core import matching

# (wanted artist, haystack, matches?)
PATH_CASES = [
    ("Nirvana (UK)", "UK - Danger Money", False),
    ("Genesis (band)", "The Band - Music from Big Pink", False),
    ("Low (US)", "US3 - Hand on the Torch", False),
    ("Nirvana (UK)", "Nirvana (UK) - Local Anaesthetic", True),
    ("Nirvana (UK)", "Nirvana - Local Anaesthetic", True),
    ("BTS (방탄소년단)", "방탄소년단 - Proof", True),
    ("BTS (방탄소년단)", "BTS - Proof", True),
    ("!!! (Chk Chk Chk)", "Chk Chk Chk - Myth Takes", True),
]

# (wanted artist, credits, expected credit_match)
CREDIT_CASES = [
    ("Genesis (band)", ("The Band",), None),
    ("Nirvana (UK)", ("UK",), None),
    ("The Band", ("Genesis (band)",), None),
    ("Nirvana (UK)", ("Nirvana",), "same"),
    ("BTS", ("BTS (방탄소년단)",), "same"),
    ("방탄소년단", ("BTS (방탄소년단)",), "same"),
]


class DisambiguationIsNotAnAliasTest(unittest.TestCase):
    def test_artist_matches(self) -> None:
        for want, hay, expected in PATH_CASES:
            with self.subTest(want=want, hay=hay):
                self.assertIs(matching.artist_matches(want, hay), expected)

    def test_credit_match(self) -> None:
        for want, credits, expected in CREDIT_CASES:
            with self.subTest(want=want, credits=credits):
                self.assertEqual(matching.credit_match(want, credits), expected)


if __name__ == "__main__":
    unittest.main()
