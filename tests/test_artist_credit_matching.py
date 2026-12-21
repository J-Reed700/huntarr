"""Review D-2: a YouTube Music album's artist credits (the list of names
ytmusicapi returns) are compared with the wanted artist by
``matching.credit_match``, not by the path matcher. YouTube Music returns a
band as one entry ("Ike & Tina Turner", "Earth, Wind & Fire") and a
collaboration as one entry per artist ("Tony Bennett", "Lady Gaga"), so a
credit entry is never split on "&", "," or "and": "Tina Turner" is not
"Ike & Tina Turner". Names still ignore case, accents, punctuation, a
leading "The" and a feat. tail, treat "and"/"&"/"+" alike, and accept a
parenthetical alias."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from music_scout.clients.ytmusic import search as ytmusic_search
from music_scout.core import matching
from music_scout.core.config import MusicScoutConfig
from music_scout.data.state import MusicScoutState
from music_scout.services import hunting

# (wanted artist, YouTube Music credits, same artist?)
CREDIT_TABLE = [
    # A name that extends the wanted name is another artist.
    ("Air", ("Air Supply",), False),
    ("The Band", ("The Band Perry",), False),
    ("The Fall", ("Fall Out Boy",), False),
    ("Prince", ("Prince Buster",), False),
    ("The Who", ("Doctor Who",), False),
    # One word of a band's name is not the band, and the band is not one of its names.
    ("Earth, Wind & Fire", ("Earth",), False),
    ("Simon & Garfunkel", ("Simon",), False),
    ("Crosby, Stills & Nash", ("Nash",), False),
    ("Simon & Garfunkel", ("Paul Simon",), False),
    ("Tina Turner", ("Ike & Tina Turner",), False),
    ("Earth", ("Earth, Wind & Fire",), False),
    # The original ACQ-5 cases.
    ("Red Hot Chili Peppers", ("Simply Red",), False),
    ("Air", ("Fairground Attraction",), False),
    ("R.E.M.", ("REM",), True),
    ("R.E.M.", ("R.E.M.",), True),
    # The The, and a leading "The".
    ("The The", ("The The",), True),
    ("The The", ("The Beatles",), False),
    ("The The", ("The",), False),
    ("The Beatles", ("Beatles",), True),
    # "and", "&" and "+" are one connector.
    ("Belle and Sebastian", ("Belle & Sebastian",), True),
    ("Simon and Garfunkel", ("Simon & Garfunkel",), True),
    ("Earth, Wind & Fire", ("Earth Wind and Fire",), True),
    ("Florence + the Machine", ("Florence and the Machine",), True),
    # A parenthetical alias, on either side.
    ("BTS (방탄소년단)", ("BTS",), True),
    ("BTS (방탄소년단)", ("방탄소년단",), True),
    ("BTS", ("BTS (방탄소년단)",), True),
    ("!!! (Chk Chk Chk)", ("Chk Chk Chk",), True),
    ("!!!", ("!!!",), True),
    # Collaborations: every credited artist is on the album, a duo's want
    # needs the whole duo.
    ("Tony Bennett & Lady Gaga", ("Tony Bennett",), False),
    ("Lady Gaga", ("Tony Bennett", "Lady Gaga"), True),
    ("Drake", ("Drake", "Future"), True),
    ("Future", ("Drake", "Future"), True),
    ("Drake ft. Future", ("Drake", "Future"), True),
    ("Calvin Harris x Dua Lipa", ("Calvin Harris", "Dua Lipa"), True),
    # Featured artists.
    ("Calvin Harris feat. Rihanna", ("Calvin Harris",), True),
    ("Calvin Harris", ("Calvin Harris feat. Rihanna",), True),
    ("The The feat. Neneh Cherry", ("The The",), True),
    ("Drake feat. Rihanna", ("Rihanna",), False),
]

# Credit shapes ytmusicapi returned live (review R1, 2026-12-05): (wanted
# artist, YouTube Music credits, same artist?). Out of scope, because only
# MusicBrainz ids or aliases can tell them apart: "Hall & Oates" credited as
# "Daryl Hall & John Oates", "Prince" credited as "Prince & The Revolution"
# (and the reverse), and transliterations ("宇多田ヒカル" as "Hikaru Utada",
# "Мумий Тролль" as "Mumiy Troll").
LIVE_CREDIT_SHAPES = [
    ("Earth", ("Earth, Wind & Fire",), False),
    ("Tyler", ("Tyler, The Creator",), False),
    ("Simon", ("Simon & Garfunkel",), False),
    ("Emerson", ("Emerson, Lake & Palmer",), False),
    ("Crosby", ("Crosby, Stills, Nash & Young",), False),
    ("Tina Turner", ("Ike & Tina Turner",), False),
    ("Diana Ross", ("Diana Ross & The Supremes",), False),
    ("Julia Stone", ("Angus & Julia Stone",), False),
    ("Angus Stone", ("Angus & Julia Stone",), False),
    ("Kool", ("Kool & The Gang",), False),
    ("Belle", ("Belle and Sebastian",), False),
    ("Air", ("Air Supply",), False),
    ("Prince", ("Prince Buster",), False),
    ("The Band", ("The Band Perry",), False),
    ("X", ("X Ambassadors",), False),
    ("Drake", ("Various Artists",), False),
    ("Various Artists", ("Drake",), False),
    ("Crosby, Stills & Nash", ("Crosby, Stills, Nash & Young",), False),
    ("Tony Bennett & Lady Gaga", ("Tony Bennett",), False),
    ("Earth, Wind & Fire", ("Earth",), False),
    ("Little Feat", ("Little",), False),
    ("Earth, Wind & Fire", ("Earth, Wind & Fire",), True),
    ("Earth Wind and Fire", ("Earth, Wind & Fire",), True),
    ("Tyler, the Creator", ("Tyler, The Creator",), True),
    ("Tyler the Creator", ("Tyler, The Creator",), True),
    ("Simon and Garfunkel", ("Simon & Garfunkel",), True),
    ("Belle and Sebastian", ("Belle & Sebastian",), True),
    ("Mumford and Sons", ("Mumford & Sons",), True),
    ("Florence + the Machine", ("Florence and the Machine",), True),
    ("Emerson, Lake and Palmer", ("Emerson, Lake & Palmer",), True),
    ("Crosby Stills Nash & Young", ("Crosby, Stills, Nash & Young",), True),
    ("Daryl Hall & John Oates", ("Daryl Hall", "John Oates"), True),
    ("Daryl Hall and John Oates", ("Daryl Hall & John Oates",), True),
    ("Tony Bennett", ("Tony Bennett", "Lady Gaga"), True),
    ("Lady Gaga", ("Tony Bennett", "Lady Gaga"), True),
    ("Tony Bennett & Lady Gaga", ("Tony Bennett", "Lady Gaga"), True),
    ("Drake", ("Drake", "Future"), True),
    ("Future", ("Drake", "Future"), True),
    ("Drake & Future", ("Drake", "Future"), True),
    ("Jay-Z", ("JAŸ-Z", "Kanye West"), True),
    ("Kanye West", ("JAŸ-Z", "Kanye West"), True),
    ("JAY-Z & Kanye West", ("JAŸ-Z", "Kanye West"), True),
    ("Silk Sonic", ("Bruno Mars", "Anderson .Paak", "Silk Sonic"), True),
    ("Bruno Mars", ("Bruno Mars", "Anderson .Paak", "Silk Sonic"), True),
    ("Dua Lipa", ("Calvin Harris", "Dua Lipa"), True),
    ("Calvin Harris & Dua Lipa", ("Calvin Harris", "Dua Lipa"), True),
    ("Bob Marley & The Wailers", ("Bob Marley & The Wailers",), True),
    ("Selena Gomez & the Scene", ("Selena Gomez & The Scene",), True),
    ("Rosalía", ("ROSALÍA",), True),
    ("Beyoncé", ("Beyonce",), True),
    ("R.E.M.", ("REM",), True),
    ("REM", ("R.E.M.",), True),
    ("BTS (방탄소년단)", ("BTS",), True),
    ("BTS", ("BTS (방탄소년단)",), True),
    ("Various Artists", ("Various Artists",), True),
    ("X", ("X",), True),
    ("!!!", ("!!!",), True),
    ("The The", ("The The",), True),
    ("The The", ("The",), False),
    ("Little Feat", ("Little Feat",), True),
    ("Drake feat. Rihanna", ("Drake",), True),
    ("Drake", ("Drake", "Rihanna"), True),
    ("...And You Will Know Us by the Trail of Dead", ("...And You Will Know Us by the Trail of Dead",), True),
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


class _FakeYtm:
    """ytmusicapi's search and get_album, over a fixed list of album hits."""

    def __init__(self, hits: list[dict]) -> None:
        self._hits = hits

    def search(self, query: str, filter: str = "albums", limit: int = 8) -> list[dict]:
        return self._hits if filter == "albums" else []

    def get_album(self, browse_id: str) -> dict:
        hit = next(h for h in self._hits if h["browseId"] == browse_id)
        return {**hit, "audioPlaylistId": f"OLAK5uy_{browse_id}", "trackCount": 12, "tracks": []}


# Albums YouTube Music returned for "Tina Turner Greatest Hits" (review R1).
TINA_HITS = [
    {"browseId": "MPREb_tina07", "title": "Tina Turner Greatest Hits", "artists": [{"name": "Tina Turner"}], "year": "2007"},
    {"browseId": "MPREb_tina05", "title": "All the Best - the Hits", "artists": [{"name": "Tina Turner"}], "year": "2005"},
    {"browseId": "MPREb_ike90", "title": "Greatest Hits", "artists": [{"name": "Ike & Tina Turner"}], "year": "1990"},
]


class CreditMatchTests(unittest.TestCase):
    def test_credit_table(self) -> None:
        """D-2: the credit rule over the reviewer's table."""
        for want, credits, expected in CREDIT_TABLE:
            with self.subTest(want=want, credits=credits):
                self.assertIs(matching.credit_match(want, credits) is not None, expected)

    def test_live_youtube_music_credit_shapes(self) -> None:
        """D-2: the credit shapes YouTube Music really returns, less the five
        that need MusicBrainz ids (listed above LIVE_CREDIT_SHAPES)."""
        self.assertEqual(len(LIVE_CREDIT_SHAPES), 63)
        for want, credits, expected in LIVE_CREDIT_SHAPES:
            with self.subTest(want=want, credits=credits):
                self.assertIs(matching.credit_match(want, credits) is not None, expected)

    def test_a_sole_credit_is_the_artist_and_a_shared_one_a_collaboration(self) -> None:
        """D-24: one credited name equal to the want is "same"; the want among
        several credited names, or the want's own collaborators, is "collab"."""
        self.assertEqual(matching.credit_match("R.E.M.", ("REM",)), "same")
        self.assertEqual(matching.credit_match("Calvin Harris feat. Rihanna", ("Calvin Harris",)), "same")
        self.assertEqual(matching.credit_match("Drake", ("Drake", "Future")), "collab")
        self.assertEqual(matching.credit_match("Drake & Future", ("Drake", "Future")), "collab")
        self.assertIsNone(matching.credit_match("Tina Turner", ("Ike & Tina Turner",)))
        self.assertIsNone(matching.credit_match("Tina Turner", ()))

    def test_and_ampersand_and_plus_are_one_connector(self) -> None:
        """D-24: "&", "and" and "+" between words name the same act."""
        spellings = ("Simon & Garfunkel", "Simon and Garfunkel", "Simon + Garfunkel")
        for want in spellings:
            for credit in spellings:
                with self.subTest(want=want, credit=credit):
                    self.assertEqual(matching.credit_match(want, (credit,)), "same")

    def test_credits_are_a_tuple_of_names_not_one_string(self) -> None:
        """D-2: a joined credit string would be read one character at a time."""
        with self.assertRaises(TypeError):
            matching.credit_match("Air", "Air")  # type: ignore[arg-type]  # the runtime guard


class YtMusicCreditScoringTests(unittest.TestCase):
    def test_youtube_music_scoring_uses_the_credit_rule(self) -> None:
        """D-2: a YouTube Music album is accepted exactly when its credits name the want."""
        for want, credits, expected in CREDIT_TABLE:
            with self.subTest(want=want, credits=credits):
                score = ytmusic_search.score_album_match(want, "Moon Safari", credits, "Moon Safari")
                if expected:
                    self.assertGreaterEqual(score, 60.0, f"D-2: {credits!r} rejected for {want!r}")
                else:
                    self.assertEqual(score, 0.0, f"D-2: {credits!r} accepted for {want!r}")

    def test_the_artist_alone_outscores_a_collaboration(self) -> None:
        """D-24: 40 artist points for the same artist, 32 for a collaboration,
        whatever the spelling ("REM" for "R.E.M.")."""
        self.assertEqual(ytmusic_search.score_album_match("R.E.M.", "Murmur", ("REM",), "Murmur"), 85.0)
        self.assertEqual(ytmusic_search.score_album_match("Drake", "Views", ("Drake", "Future"), "Views"), 77.0)

    def _search(self, hits: list[dict], artist: str, album: str) -> list[ytmusic_search.YtAlbumCandidate]:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": td}, clear=True):
                cfg = MusicScoutConfig.from_env()
            return ytmusic_search.search_albums(cfg, artist, album, ytm_client=_FakeYtm(hits))

    def test_search_never_offers_a_band_that_contains_the_artist(self) -> None:
        """D-2: "Tina Turner / Greatest Hits" is Tina Turner's album, not Ike & Tina Turner's."""
        cands = self._search(TINA_HITS, "Tina Turner", "Greatest Hits")
        self.assertEqual([(c.credits, c.title) for c in cands], [(("Tina Turner",), "Tina Turner Greatest Hits")])
        cands = self._search(TINA_HITS, "Ike & Tina Turner", "Greatest Hits")
        self.assertEqual([(c.credits, c.title) for c in cands], [(("Ike & Tina Turner",), "Greatest Hits")])

    def test_a_candidate_shows_its_credits_joined(self) -> None:
        """D-2: the candidate keeps each credited name and shows them joined."""
        hits = [{
            "browseId": "MPREb_cheek",
            "title": "Cheek to Cheek",
            "artists": [{"name": "Tony Bennett"}, {"name": "Lady Gaga"}],
            "year": "2014",
        }]
        (cand,) = self._search(hits, "Lady Gaga", "Cheek to Cheek")
        self.assertEqual(cand.credits, ("Tony Bennett", "Lady Gaga"))
        self.assertEqual(cand.artist, "Tony Bennett, Lady Gaga")
        self.assertEqual(cand.to_dict()["artist"], "Tony Bennett, Lady Gaga")

    def test_a_hit_without_an_artist_list_is_credited_as_a_whole(self) -> None:
        """D-2: a result carrying only an "artist" string is one credited name."""
        hits = [{"browseId": "MPREb_ewf", "title": "That's the Way of the World", "artist": "Earth, Wind & Fire"}]
        (cand,) = self._search(hits, "Earth, Wind & Fire", "That's the Way of the World")
        self.assertEqual(cand.credits, ("Earth, Wind & Fire",))
        self.assertEqual(self._search(hits, "Earth", "That's the Way of the World"), [])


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
                    with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": td}, clear=True):
                        cfg = MusicScoutConfig.from_env()
                    slskd = mock.MagicMock()
                    files = [
                        {"filename": f"Music\\{folder}\\{i:02d} - Song.flac", "size": 30_000_000}
                        for i in range(1, 4)
                    ]
                    peer = {"username": "peer", "hasFreeUploadSlot": True, "files": files}
                    slskd.search.side_effect = lambda text, _t, a=album, p=peer: [p] if text == a.lower() else []
                    with MusicScoutState(cfg.state_db) as st:
                        st.wants.upsert_want("req:1", want_artist, album, 2000, 3, "request", cfg=cfg)
                        stats = hunting.hunt(cfg, st, slskd, None, False, 1, time.time() + 60)
                self.assertEqual(stats["would_grab"], 1)


if __name__ == "__main__":
    unittest.main()
