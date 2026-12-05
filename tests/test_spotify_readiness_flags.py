"""Review D-4: Spotify readiness is two flags everywhere the UI reads it.
``sync_ready`` (an sp_dc cookie: library sync can run) and ``api_ready`` (the
Web API can be called: sp_dc, or app creds plus an OAuth refresh token).
``/api/spotify/exchange`` reports both, and Disconnect clears both.

Review D-13: the UI-saved app credentials (``spotify_app.json``) beat the
env pair, so they can be cleared, and the source in use is logged."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr import spsync
from huntarr.config import HuntarrConfig, clear_config_cache
from huntarr.state import HuntarrState
from huntarr.web.context import Ctx
from huntarr.web.routes import core as core_routes
from huntarr.web.routes import spotify as spotify_routes

ENV_PAIR = {"SPOTIFY_CLIENT_ID": "env-id", "SPOTIFY_CLIENT_SECRET": "env-secret"}


class _SpotifyRouteCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(clear_config_cache)
        self.state_dir = Path(self._td.name)
        patcher = mock.patch("huntarr.web.common.spawn_pass")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _cfg(self, **env: str) -> HuntarrConfig:
        clear_config_cache()
        with mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": str(self.state_dir), **env}, clear=True):
            return HuntarrConfig.from_env()

    @staticmethod
    def _call(handler, cfg: HuntarrConfig, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        resp = handler(Ctx(None, cfg, method, path, {}, body or {}))
        return resp.code, json.loads(resp.body)

    def _flags(self, cfg: HuntarrConfig) -> dict[str, dict[str, bool]]:
        """sync_ready/api_ready as /api/settings, /api/status and the Spotify tab report them."""
        _, settings = self._call(core_routes.settings, cfg, "GET", "/api/settings")
        _, status = self._call(core_routes.status, cfg, "GET", "/api/status")
        with HuntarrState(cfg.state_db) as st:
            overview = spsync.overview(st, cfg)
        pick = lambda d: {"sync_ready": d.get("sync_ready"), "api_ready": d.get("api_ready")}  # noqa: E731
        return {
            "settings": pick(settings["spotify"]),
            "status": pick(status["spotify"]),
            "overview": pick(overview),
        }


class SpotifyReadinessFlagTests(_SpotifyRouteCase):
    def test_exchange_then_settings_report_api_ready_but_not_sync_ready(self) -> None:
        """D-4: linking the developer app is reported as such, not as "not connected"."""
        cfg = self._cfg(**ENV_PAIR)
        with mock.patch.object(spotify_routes.spotify_mod, "oauth_exchange_code", return_value={"refresh_token": "rt"}):
            code, body = self._call(
                spotify_routes.exchange, cfg, "POST", "/api/spotify/exchange",
                {"url": "http://127.0.0.1/callback?code=abc"},
            )
        self.assertEqual((code, body), (200, {"api_ready": True, "sync_ready": False}))
        want = {"sync_ready": False, "api_ready": True}
        self.assertEqual(self._flags(self._cfg(**ENV_PAIR)), {"settings": want, "status": want, "overview": want})

    def test_disconnect_clears_both_flags(self) -> None:
        """D-4: Disconnect removes the sp_dc cookie and the OAuth refresh token."""
        cfg = self._cfg(**ENV_PAIR)
        Path(cfg.token_file).write_text(json.dumps({"sp_dc": "cookie", "refresh_token": "rt"}), encoding="utf-8")
        both = {"sync_ready": True, "api_ready": True}
        self.assertEqual(self._flags(cfg), {"settings": both, "status": both, "overview": both})
        code, body = self._call(spotify_routes.disconnect, cfg, "POST", "/api/spotify/disconnect")
        self.assertEqual((code, body), (200, {"api_ready": False, "sync_ready": False}))
        neither = {"sync_ready": False, "api_ready": False}
        self.assertEqual(self._flags(self._cfg(**ENV_PAIR)), {"settings": neither, "status": neither, "overview": neither})


class SavedAppCredentialTests(_SpotifyRouteCase):
    def test_clear_route_removes_the_saved_pair_and_the_env_pair_applies(self) -> None:
        """D-13: a stale UI-saved pair can be cleared, handing back to the env pair."""
        body = {"client_id": "ui-id", "client_secret": "ui-secret"}
        self._call(spotify_routes.creds, self._cfg(**ENV_PAIR), "POST", "/api/spotify/creds", body)
        self.assertEqual(self._cfg(**ENV_PAIR).spotify_client_id, "ui-id")
        code, out = self._call(spotify_routes.clear_creds, self._cfg(**ENV_PAIR), "POST", "/api/spotify/creds/clear")
        self.assertEqual((code, out), (200, {"cleared": True}))
        self.assertFalse((self.state_dir / "spotify_app.json").exists())
        self.assertEqual(self._cfg(**ENV_PAIR).spotify_client_id, "env-id")

    def test_logs_which_source_supplied_the_client_id_when_both_exist(self) -> None:
        """D-13: with a saved pair and an env pair, the log says the saved pair won."""
        body = {"client_id": "ui-id", "client_secret": "ui-secret"}
        self._call(spotify_routes.creds, self._cfg(), "POST", "/api/spotify/creds", body)
        with self.assertLogs("huntarr.config", "INFO") as logs:
            self._cfg(**ENV_PAIR)
        self.assertTrue(
            any("spotify_app.json" in line and "SPOTIFY_CLIENT_ID" in line for line in logs.output),
            logs.output,
        )


if __name__ == "__main__":
    unittest.main()
