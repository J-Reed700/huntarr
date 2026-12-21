"""Every HTTP client takes its identity and proxy from the config alone.

``default_user_agent`` read ``MUSIC_SCOUT_APP_NAME`` and the contact from the
environment wherever ``cfg`` was missing or blank, and most clients passed no
``cfg`` at all, so the environment was a second config source. ``SpotifyClient``
read ``SPOTIFY_PROXY`` the same way. Each client now takes ``cfg`` (the
notifier, like ``HttpSession``, its User-Agent), and the environment is read
once, by ``MusicScoutConfig``.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from music_scout import __version__
from music_scout.clients.prowlarr import ProwlarrClient
from music_scout.clients.slskd_client import SlskdClient
from music_scout.clients.spotify import SpotifyClient
from music_scout.clients.subsonic import SubsonicClient
from music_scout.infra import http_client
from music_scout.infra.notify import Notifier
from tests.scheduler_harness import make_cfg

_ENV = {
    "MUSIC_SCOUT_APP_NAME": "EnvApp",
    "MUSIC_SCOUT_USER_AGENT_CONTACT": "env@example.org",
    "SPOTIFY_PROXY": "http://env-proxy:1234",
}


class ClientsNameThemselvesFromCfg(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg = make_cfg(self.tmp, app_name="CfgApp", user_agent_contact="ops@cfg.example")
        env = mock.patch.dict(os.environ, _ENV)
        env.start()
        self.addCleanup(env.stop)

    def _ua(self, component: str) -> str:
        return f"CfgApp-{component}/{__version__} (ops@cfg.example)"

    def test_the_user_agent_comes_from_cfg_alone(self) -> None:
        """A config with no contact sends none, whatever the environment says."""
        cfg = make_cfg(self.tmp, app_name="CfgApp", user_agent_contact="")
        self.assertEqual(http_client.default_user_agent(cfg, "mb"), f"CfgApp-mb/{__version__}")

    def test_every_service_client_sends_cfgs_user_agent(self) -> None:
        token_file = self.tmp / "spotify_token.json"
        for component, client in (
            ("slskd", SlskdClient("http://slskd:5030", "k", cfg=self.cfg)),
            ("prowlarr", ProwlarrClient("http://prowlarr:9696", "k", cfg=self.cfg)),
            ("subsonic", SubsonicClient("http://nd:4533", "u", "p", cfg=self.cfg)),
            ("spotify", SpotifyClient("id", "secret", token_file, cfg=self.cfg)),
        ):
            with self.subTest(component), client:
                self.assertEqual(client._http.headers["User-Agent"], self._ua(component))

    def test_the_notifier_sends_the_user_agent_it_is_given(self) -> None:
        sent: list[requests.PreparedRequest] = []

        def send(_session, prepared, **_kw):
            sent.append(prepared)
            resp = requests.Response()
            resp.status_code = 200
            return resp

        notifier = Notifier("http://ntfy.local/topic", 0, self.tmp,
                            user_agent=http_client.default_user_agent(self.cfg))
        with mock.patch.object(requests.Session, "send", send):
            self.assertTrue(notifier.send("hi", force=True))
        self.assertEqual([p.headers["User-Agent"] for p in sent], [self._ua("music-scout")])

    def test_spotify_takes_its_proxy_from_cfg_alone(self) -> None:
        token_file = self.tmp / "spotify_token.json"
        with SpotifyClient("id", "secret", token_file, cfg=self.cfg) as sp:
            self.assertEqual(sp.proxies, {}, "SPOTIFY_PROXY was read from the environment")
        cfg = make_cfg(self.tmp, spotify_proxy="http://cfg-proxy:8888")
        with SpotifyClient("id", "secret", token_file, cfg=cfg) as sp:
            self.assertEqual(sp.proxies["https"], "http://cfg-proxy:8888")


if __name__ == "__main__":
    unittest.main()
