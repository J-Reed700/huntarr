"""Review D-2: an artist *name* (a YouTube Music credit) is compared with the
wanted artist by ``matching.artist_credited``, not by the path matcher, so a
name that merely extends the wanted one ("Air Supply" for "Air") is another
artist. Both matchers treat "and"/"&"/"+" alike, accept a want's
parenthetical alias, and match a collaboration through a distinctive
(two-word or longer) credited name, but never through one word of a band's
name ("Earth" for "Earth, Wind & Fire")."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from huntarr import hunting, matching, ytmusic
from huntarr.config import HuntarrConfig
from huntarr.state import HuntarrState

# (wanted artist, candidate credit, same artist?)
CREDIT_TABLE = [
    # A name that extends the wanted name is another artist.
    ("Air", "Air Supply", False),
    ("The Band", "The Band Perry", False),
    ("The Fall", "Fall Out Boy", False),
    ("Prince", "Prince Buster", False),
    ("The Who", "Doctor Who", False),
    # One word of a band's name is not the band.
    ("Earth, Wind & Fire", "Earth", False),
    ("Simon & Garfunkel", "Simon", False),
    ("Crosby, Stills & Nash", "Nash", False),
    ("Simon & Garfunkel", "Paul Simon", False),
    # The original ACQ-5 cases.
    ("Red Hot Chili Peppers", "Simply Red", False),
    ("Air", "Fairground Attraction", False),
    ("R.E.M.", "REM", True),
    ("R.E.M.", "R.E.M.", True),
    # The The, and a leading "The".
    ("The The", "The The", True),
    ("The The", "The Beatles", False),
    ("The The", "The", False),
    ("The Beatles", "Beatles", True),
    # "and", "&" and "+" are one connector.
    ("Belle and Sebastian", "Belle & Sebastian", True),
    ("Simon and Garfunkel", "Simon & Garfunkel", True),
    ("Earth, Wind & Fire", "Earth Wind and Fire", True),
    ("Florence + the Machine", "Florence and the Machine", True),
    # A parenthetical alias, on either side.
    ("BTS (방탄소년단)", "BTS", True),
    ("BTS (방탄소년단)", "방탄소년단", True),
    ("BTS", "BTS (방탄소년단)", True),
    ("!!! (Chk Chk Chk)", "Chk Chk Chk", True),
    ("!!!", "!!!", True),
    # Collaborations.
    ("Tony Bennett & Lady Gaga", "Tony Bennett", True),
    ("Lady Gaga", "Tony Bennett, Lady Gaga", True),
    ("Drake", "Drake, Future", True),
    ("Future", "Drake, Future", False),
    ("Drake ft. Future", "Drake & Future", True),
    ("Calvin Harris x Dua Lipa", "Calvin Harris, Dua Lipa", True),
    # Featured artists.
    ("Calvin Harris feat. Rihanna", "Calvin Harris", True),
    ("Calvin Harris", "Calvin Harris feat. Rihanna", True),
    ("The The feat. Neneh Cherry", "The The", True),
    ("Drake feat. Rihanna", "Rihanna", False),
]

# (wanted artist, folder path or release title, names the artist?)
PATH_TABLE = [
    ("Simon and Garfunkel", "Simon & Garfunkel - Bookends", True),
    ("Belle and Sebastian", "Belle & Sebastian - Tigermilk", True),
    ("BTS (방탄소년단)", "BTS - Map of the Soul 7", True),
    ("Tony Bennett & Lady Gaga", "Tony Bennett - Cheek to Cheek", True),
    ("Earth, Wind & Fire", "Earth - Bees Made Honey", False),
    ("Simon & Garfunkel", "Simon - Bookends", False),
    ("Crosby, Stills & Nash", "Nash - Greatest Hits", False),
    ("Red Hot Chili Peppers", "Simply Red - Greatest Hits", False),
    ("Air", "Fairground Attraction - The First of a Million Kisses", False),
    ("R.E.M.", "REM - Murmur", True),
    ("The The", "The The - Soul Mining", True),
    ("The The", "The Beatles - Greatest Hits", False),
    ("Calvin Harris feat. Rihanna", "Calvin Harris - 18 Months", True),
]


class ArtistCreditedTests(unittest.TestCase):
    def test_credit_table(self) -> None:
        """D-2: the name-vs-name rule over the reviewer's table."""
        for want, credit, expected in CREDIT_TABLE:
            with self.subTest(want=want, credit=credit):
                self.assertIs(matching.artist_credited(want, credit), expected)

    def test_youtube_music_scoring_uses_the_name_rule(self) -> None:
        """D-2: a YouTube Music album is accepted exactly when its credit names the want."""
        for want, credit, expected in CREDIT_TABLE:
            with self.subTest(want=want, credit=credit):
                score = ytmusic.score_album_match(want, "Moon Safari", credit, "Moon Safari")
                if expected:
                    self.assertGreaterEqual(score, 60.0, f"D-2: {credit!r} rejected for {want!r}")
                else:
                    self.assertEqual(score, 0.0, f"D-2: {credit!r} accepted for {want!r}")


class ArtistMatchesPathTests(unittest.TestCase):
    def test_path_table(self) -> None:
        """D-2: the path matcher's connector, alias and collaboration recall."""
        for want, path, expected in PATH_TABLE:
            with self.subTest(want=want, path=path):
                self.assertIs(matching.artist_matches(want, path), expected)

    def test_album_only_tier_finds_the_ampersand_and_alias_folders(self) -> None:
        """D-2: the hunter's album-only tier grabs "Simon & Garfunkel" for
        "Simon and Garfunkel" and "BTS" for "BTS (방탄소년단)"."""
        for want_artist, album, folder in [
            ("Simon and Garfunkel", "Bookends", "Simon & Garfunkel\\Bookends"),
            ("BTS (방탄소년단)", "Map of the Soul 7", "BTS - Map of the Soul 7"),
        ]:
            with self.subTest(want=want_artist):
                with tempfile.TemporaryDirectory() as td:
                    with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": td}, clear=True):
                        cfg = HuntarrConfig.from_env()
                    slskd = mock.MagicMock()
                    files = [
                        {"filename": f"Music\\{folder}\\{i:02d} - Song.flac", "size": 30_000_000}
                        for i in range(1, 4)
                    ]
                    peer = {"username": "peer", "hasFreeUploadSlot": True, "files": files}
                    slskd.search.side_effect = lambda text, _t, a=album: [peer] if text == a.lower() else []
                    with HuntarrState(cfg.state_db) as st:
                        st.upsert_want("req:1", want_artist, album, 2000, 3, "request")
                        stats = hunting.hunt(cfg, st, slskd, None, False, 1, time.time() + 60)
                self.assertEqual(stats["would_grab"], 1)


if __name__ == "__main__":
    unittest.main()
