"""One "&" / "and" / "+" fold (``domain.fold_and``), read the same way by album
identity and by artist matching. The table pins every stored-key function:
want keys were rekeyed through ``identity_name``, and ``norm_artist`` and
``norm_album`` feed ``manual_key`` and library ownership, so their output must
never move."""
from __future__ import annotations

import unittest

from music_scout.core import domain, matching

# name: (identity_name, norm_artist, norm_album)
STORED_KEYS = {
    "Hall & Oates": ("hall and oates", "hall oates", "hall oates"),
    "Hall and Oates": ("hall and oates", "hall and oates", "hall and oates"),
    "Simon and Garfunkel": ("simon and garfunkel", "simon and garfunkel", "simon and garfunkel"),
    "Simon & Garfunkel": ("simon and garfunkel", "simon garfunkel", "simon garfunkel"),
    "Earth, Wind & Fire": ("earth wind and fire", "earth wind fire", "earth wind fire"),
    "Rock & Roll": ("rock and roll", "rock roll", "rock roll"),
    "Rock and Roll": ("rock and roll", "rock and roll", "rock and roll"),
    "Rock&Roll": ("rock roll", "rock roll", "rock roll"),
    "ROCK AND ROLL": ("rock and roll", "rock and roll", "rock and roll"),
    "Florence + the Machine": ("florence and the machine", "florence the machine", "florence the machine"),
    "Florence and the Machine": ("florence and the machine", "florence and the machine", "florence and the machine"),
    "AC/DC": ("ac dc", "ac dc", "ac dc"),
    "Guns N' Roses": ("guns n roses", "guns n roses", "guns n roses"),
    "Beyoncé": ("beyonce", "beyonce", "beyonce"),
    "Sigur Rós": ("sigur ros", "sigur ros", "sigur ros"),
    "Band of Horses": ("band of horses", "band of horses", "band of horses"),
    "Andrew Bird": ("andrew bird", "andrew bird", "andrew bird"),
    "Sandra": ("sandra", "sandra", "sandra"),
    "R.E.M.": ("r e m", "r e m", "r e m"),
    "REM": ("rem", "rem", "rem"),
    "The The": ("the the", "the", "the the"),
}


class StoredKeysDoNotMoveTests(unittest.TestCase):
    def test_identity_name_norm_artist_and_norm_album_are_pinned(self) -> None:
        for name, (ident, artist, album) in STORED_KEYS.items():
            with self.subTest(name=name):
                self.assertEqual(domain.identity_name(name), ident)
                self.assertEqual(domain.norm_artist(name), artist)
                self.assertEqual(domain.norm_album(name), album)

    def test_ownership_still_tells_plus_from_and_and_initials_from_a_word(self) -> None:
        self.assertNotEqual(
            domain.norm_artist("Florence + the Machine"), domain.norm_artist("Florence and the Machine")
        )
        self.assertNotEqual(domain.norm_artist("R.E.M."), domain.norm_artist("REM"))

    def test_manual_key_is_pinned(self) -> None:
        self.assertEqual(domain.manual_key("Hall & Oates", "Rock & Roll"), "manual:hall oates:rock and roll")


class FoldAndTests(unittest.TestCase):
    def test_a_standalone_connector_is_the_word_and(self) -> None:
        for text, folded in {
            "Hall & Oates": "Hall and Oates",
            "Florence + the Machine": "Florence and the Machine",
            "Simon AND Garfunkel": "Simon and Garfunkel",
            "Rock&Roll": "Rock&Roll",
            "Band of Horses": "Band of Horses",
            "Andrew Bird": "Andrew Bird",
            "C++": "C++",
        }.items():
            with self.subTest(text=text):
                self.assertEqual(domain.fold_and(text), folded)


class MatchingReadsTheSameFoldTests(unittest.TestCase):
    def test_connectors_are_alike_in_a_name(self) -> None:
        for want, credit in (
            ("Hall & Oates", "Hall and Oates"),
            ("Simon and Garfunkel", "Simon & Garfunkel"),
            ("Florence + the Machine", "Florence and the Machine"),
            ("Rock & Roll", "Rock and Roll"),
            ("Earth, Wind & Fire", "Earth Wind and Fire"),
        ):
            with self.subTest(want=want):
                self.assertEqual(matching.credit_match(want, (credit,)), "same")

    def test_a_real_and_inside_a_word_is_no_connector(self) -> None:
        for want, credit in (
            ("Band of Horses", "B of Horses"),
            ("Andrew Bird", "rew Bird"),
            ("Sandra", "S"),
        ):
            with self.subTest(want=want):
                self.assertIsNone(matching.credit_match(want, (credit,)))

    def test_the_haystack_is_folded_as_the_name_is(self) -> None:
        for want, folder in (
            ("Hall & Oates", "Hall & Oates - Voices"),
            ("Hall & Oates", "Hall and Oates - Voices"),
            ("Hall and Oates", "Hall & Oates - Voices"),
            ("Hall & Oates", "Hall_&_Oates-Voices"),
            ("Florence + the Machine", "Florence + The Machine - Lungs"),
            ("Florence and the Machine", "Florence + The Machine - Lungs"),
            ("Earth, Wind & Fire", "Earth, Wind & Fire - September"),
            ("AC/DC", "AC-DC - Back in Black"),
            ("Guns N' Roses", "Guns N Roses - Appetite"),
            ("Beyoncé", "Beyonce - Lemonade"),
            ("Sigur Rós", "Sigur Ros - Agaetis Byrjun"),
            ("R.E.M.", "REM - Murmur"),
        ):
            with self.subTest(want=want, folder=folder):
                self.assertTrue(matching.artist_matches(want, folder))

    def test_a_connector_word_does_not_make_a_match(self) -> None:
        for want, folder in (
            ("Band of Horses", "Horses - and More"),
            ("Andrew Bird", "Bird and Drew"),
            ("Sandra", "S and Ra"),
        ):
            with self.subTest(want=want, folder=folder):
                self.assertFalse(matching.artist_matches(want, folder))


if __name__ == "__main__":
    unittest.main()
