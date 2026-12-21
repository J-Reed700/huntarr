"""ACQ-8: Spotify sync needs an sp_dc cookie (classic OAuth tokens cannot query
the web-player GraphQL). With only OAuth credentials, config, status and the
Spotify tab all say "not configured" and no pass records a sync error."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.spotify import SpAlbum
from music_scout.core.config import MusicScoutConfig
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.throttle import Throttle
from music_scout.services import spsync
from music_scout.web.context import Ctx
from music_scout.web.routes import core as core_routes
from music_scout.web.routes import wants as wants_routes


class SpotifyOAuthOnlyContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        env = {
            "MUSIC_SCOUT_STATE_DIR": self._td.name,
            "SPOTIFY_CLIENT_ID": "app-id",
            "SPOTIFY_CLIENT_SECRET": "app-secret",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.cfg = MusicScoutConfig.from_env()

    def _token(self, **fields: str) -> None:
        Path(self.cfg.token_file).write_text(json.dumps(fields), encoding="utf-8")

    def test_oauth_only_is_not_configured(self) -> None:
        """ACQ-8: app creds + refresh token cannot sync, so Spotify is not configured."""
        self._token(refresh_token="rt")
        self.assertFalse(self.cfg.spotify_configured, "ACQ-8: OAuth-only reported as configured")

    def test_sp_dc_is_configured(self) -> None:
        """ACQ-8: an sp_dc cookie alone (no app creds needed) is configured."""
        self._token(sp_dc="cookie")
        self.assertTrue(self.cfg.spotify_configured)

    def test_spotify_tab_reports_not_connected_for_oauth_only(self) -> None:
        """ACQ-8: the Spotify overview shows "not connected" for OAuth-only."""
        self._token(refresh_token="rt")
        with MusicScoutState(self.cfg.state_db) as st:
            self.assertFalse(spsync.overview(st, self.cfg)["sync_ready"], "ACQ-8: OAuth-only shown as connected")

    def test_spotify_readiness_has_no_connected_alias(self) -> None:
        """Spotify readiness is ``sync_ready``; ``connected`` was a copy of it.
        (YouTube Music's own ``connected``, its cookie state, stays.)"""
        self._token(sp_dc="cookie")
        with MusicScoutState(self.cfg.state_db) as st:
            overview = spsync.overview(st, self.cfg)
        resp = core_routes.settings(Ctx(None, self.cfg, "GET", "/api/settings", {}, {}, throttle=Throttle(), refusals=RefusalTally()))
        settings = json.loads(resp.body)
        for name, answer in (("overview", overview), ("settings.spotify", settings["spotify"])):
            with self.subTest(answer=name):
                self.assertTrue(answer["sync_ready"])
                self.assertNotIn("connected", answer, f"{name} still sends the connected alias")
        self.assertIn("connected", settings["ytmusic"])

    def test_oauth_only_sync_does_not_record_an_error_job(self) -> None:
        """ACQ-8: a sync attempt with OAuth only explains sp_dc is needed and
        leaves no error job behind for every later pass to report."""
        self._token(refresh_token="rt")
        job = spsync.run_sync_job(self.cfg, scope="all")
        self.assertEqual(job["status"], "error")
        self.assertIn("sp_dc", job["detail"])
        with MusicScoutState(self.cfg.state_db) as st:
            self.assertIsNone(spsync.get_job(st), "ACQ-8: OAuth-only sync persisted an error job")

    def test_oauth_only_still_resolves_spotify_album_links(self) -> None:
        """ACQ-8 guard: OAuth tokens still reach the Web API, so pasting a
        Spotify album link keeps working without sp_dc."""
        self._token(refresh_token="rt")
        client = mock.MagicMock()
        client.__enter__.return_value = client
        client.album.return_value = SpAlbum("alb1", "Band", "Record", 2024, 10)
        body = {"url": "https://open.spotify.com/album/alb1"}
        with mock.patch("music_scout.clients.spotify.SpotifyClient", return_value=client), \
             mock.patch("music_scout.clients.mb.search", return_value=[]), \
             mock.patch("music_scout.services.album_requests.already_have", return_value=None), \
             mock.patch.object(wants_routes.common, "request_pass"):
            resp = wants_routes.resolve_url(Ctx(None, self.cfg, "POST", "/api/resolve_url", {}, body, throttle=Throttle(), refusals=RefusalTally()))
        self.assertEqual(resp.code, 200, resp.body)
        client.album.assert_called_once_with("alb1")


if __name__ == "__main__":
    unittest.main()
