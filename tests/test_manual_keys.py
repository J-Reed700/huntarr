"""An album asked for by name gets a want key that tells its editions apart (ACQ-3)."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from music_scout import cli
from music_scout.clients.spotify import SpAlbum
from music_scout.core import config
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import spotify as spotify_routes
from music_scout.web.routes import wants as wants_routes


class ManualKeysTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self._tmp.name}):
            config.clear_config_cache()
            self.cfg = config.MusicScoutConfig.from_env()
        self.st = MusicScoutState(self.cfg.state_db)
        for p in (
            mock.patch.object(common, "request_pass"),
            mock.patch("music_scout.data.library.library.get_cached_library", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _post(self, handler, body: dict) -> dict:
        return json.loads(handler(Ctx(mock.Mock(), self.cfg, "POST", "/", {}, body, throttle=Throttle(), refusals=RefusalTally())).body)

    def _api_add(self, artist: str, album: str, year: int) -> None:
        self._post(wants_routes.add, {"artist": artist, "album": album, "year": year})

    def _cli_add(self, artist: str, album: str, year: int) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_add(self.cfg, argparse.Namespace(artist=artist, album=album, force=True))

    def _spotify_pick(self, artist: str, album: str, year: int) -> None:
        """A Spotify view pick of a track whose album has no Spotify id."""
        self._post(spotify_routes.request, {"items": [{"artist": artist, "album": album, "year": year}], "force": True})

    def _spotify_url(self, artist: str, album: str, year: int) -> None:
        """A pasted Spotify album link MusicBrainz has no match for."""
        client = mock.MagicMock()
        client.__enter__.return_value.album.return_value = SpAlbum("sp1", artist, album, year, 13)
        with (
            mock.patch.object(config.MusicScoutConfig, "spotify_api_ready", new_callable=mock.PropertyMock, return_value=True),
            mock.patch("music_scout.clients.spotify.SpotifyClient", return_value=client),
            mock.patch("music_scout.clients.mb.search", return_value=[]),
        ):
            self._post(wants_routes.resolve_url, {"url": "https://open.spotify.com/album/sp1"})

    def _wants_titled(self, artist: str, album: str) -> list:
        """Every want of ``artist`` stored under the title ``album``."""
        rows = self.st._conn.execute(
            "SELECT spotify_album_id FROM wants WHERE artist = ? AND album = ?", (artist, album)
        ).fetchall()
        return [self.st.wants.want_by_key(r[0]) for r in rows]

    def test_an_edition_asked_for_by_name_is_its_own_want(self) -> None:
        """ACQ-3 (R2-7): after 'Fearless' is done, asking by name for 'Fearless (Taylor's
        Version)' or 'Fearless (Platinum Edition)' queues that edition, from every place
        an album is asked for by name; neither is folded into the finished album and
        dropped."""
        for n, ask in enumerate((self._api_add, self._cli_add, self._spotify_pick, self._spotify_url)):
            artist = f"Taylor Swift {n}"
            with self.subTest(ask.__name__):
                ask(artist, "Fearless", 2008)
                self.st._conn.execute("UPDATE wants SET status='done'")
                self.st._conn.commit()
                for album, year in (("Fearless (Taylor's Version)", 2021), ("Fearless (Platinum Edition)", 2008)):
                    ask(artist, album, year)
                    wants = self._wants_titled(artist, album)
                    self.assertEqual(len(wants), 1, f"R2-7: the request for {album!r} was dropped")
                    self.assertEqual(wants[0].status, "wanted")

    def test_one_album_asked_for_twice_is_one_want(self) -> None:
        """ACQ-3 (R2-7): the same title asked for twice by name, however it is punctuated,
        is one want, with no year for the name match to join them by."""
        self._cli_add("Taylor Swift", "Fearless (Taylor's Version)", 0)
        self._cli_add("taylor swift", "Fearless [Taylors Version]", 0)
        n = self.st._conn.execute("SELECT COUNT(*) FROM wants").fetchone()[0]
        self.assertEqual(n, 1, "R2-7: one album asked for twice is two wants")


if __name__ == "__main__":
    unittest.main()
