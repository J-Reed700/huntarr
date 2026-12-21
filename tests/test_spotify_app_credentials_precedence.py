"""CI-3: Spotify app credentials saved from the UI take effect. The saved
file pair beats the environment pair; the env pair applies only when no
complete pair was saved; the two sources are never mixed."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.core.spotify_creds import save_spotify_app
from music_scout.data.audit import RefusalTally
from music_scout.infra.throttle import Throttle
from music_scout.web.context import Ctx
from music_scout.web.routes import spotify as spotify_routes


class SpotifyAppCredentialPrecedenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(clear_config_cache)
        self.state_dir = Path(self._td.name)

    def _cfg(self, **env: str) -> MusicScoutConfig:
        clear_config_cache()
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(self.state_dir), **env}, clear=True):
            return MusicScoutConfig.from_env()

    def _creds(self, cfg: MusicScoutConfig) -> tuple[str, str]:
        return cfg.spotify_client_id, cfg.spotify_client_secret

    def test_ui_saved_credentials_take_effect_over_env(self) -> None:
        """CI-3: saving creds in the UI is not a silent no-op when env creds exist."""
        env = {"SPOTIFY_CLIENT_ID": "env-id", "SPOTIFY_CLIENT_SECRET": "env-secret"}
        body = {"client_id": "ui-id", "client_secret": "ui-secret"}
        resp = spotify_routes.creds(Ctx(None, self._cfg(**env), "POST", "/api/spotify/creds", {}, body, throttle=Throttle(), refusals=RefusalTally()))
        self.assertEqual((resp.code, json.loads(resp.body)), (200, {"saved": True}))
        self.assertEqual(
            self._creds(self._cfg(**env)),
            ("ui-id", "ui-secret"),
            "CI-3: env credentials silently override the pair just saved in the UI",
        )

    def test_env_pair_applies_when_nothing_was_saved(self) -> None:
        """CI-3: a complete env pair is used when no file pair exists."""
        cfg = self._cfg(SPOTIFY_CLIENT_ID="env-id", SPOTIFY_CLIENT_SECRET="env-secret")
        self.assertEqual(self._creds(cfg), ("env-id", "env-secret"))

    def test_sources_are_never_mixed(self) -> None:
        """CI-3: an incomplete env pair never pairs with the file secret."""
        save_spotify_app(self._cfg(), "file-id", "file-secret")
        self.assertEqual(self._creds(self._cfg(SPOTIFY_CLIENT_ID="env-only")), ("file-id", "file-secret"))
        self.assertEqual(self._creds(self._cfg(SPOTIFY_CLIENT_SECRET="env-only")), ("file-id", "file-secret"))


if __name__ == "__main__":
    unittest.main()
