"""Review D-4: Spotify readiness is two flags everywhere the UI reads it.
``sync_ready`` (an sp_dc cookie: library sync can run) and ``api_ready`` (the
Web API can be called: sp_dc, or app creds plus an OAuth refresh token).
``/api/spotify/exchange`` reports both, and Disconnect clears both.

Review D-13: the UI-saved app credentials (``spotify_app.json``) beat the
env pair, so they can be cleared, and the source in use is logged.

Review D-31: an OAuth refresh token works only for the app that obtained it,
so the token file records that app's client id and the token is dropped when
the active app pair changes.

Review D-33: a token that records no app (stored before D-31) is never
dropped; the first successful refresh records the app that refreshed it."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from music_scout.clients.spotify import SpotifyClient
from music_scout.core import spotify_creds
from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.throttle import Throttle
from music_scout.services import spsync
from music_scout.web.context import Ctx
from music_scout.web.routes import core as core_routes
from music_scout.web.routes import spotify as spotify_routes
from tests.support.mountinfo import hermetic_from_env

ENV_PAIR = {"SPOTIFY_CLIENT_ID": "env-id", "SPOTIFY_CLIENT_SECRET": "env-secret"}


class _SpotifyRouteCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(clear_config_cache)
        self.state_dir = Path(self._td.name)
        for patcher in (
            mock.patch("music_scout.web.common.request_pass", return_value=True),
            hermetic_from_env(),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _cfg(self, **env: str) -> MusicScoutConfig:
        clear_config_cache()
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(self.state_dir), **env}, clear=True):
            return MusicScoutConfig.from_env()

    @staticmethod
    def _call(handler, cfg: MusicScoutConfig, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        resp = handler(Ctx(None, cfg, method, path, {}, body or {}, throttle=Throttle(), refusals=RefusalTally()))
        return resp.code, json.loads(resp.body)

    def _post(self, handler, path: str, body: dict | None = None, **env: str) -> tuple[int, dict]:
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(self.state_dir), **env}, clear=True):
            return self._call(handler, self._cfg(**env), "POST", path, body)

    def _save_pair(self, client_id: str, **env: str) -> None:
        body = {"client_id": client_id, "client_secret": f"{client_id}-secret"}
        self.assertEqual(self._post(spotify_routes.creds, "/api/spotify/creds", body, **env)[0], 200)

    def _clear_pair(self, **env: str) -> tuple[int, dict]:
        return self._post(spotify_routes.clear_creds, "/api/spotify/creds/clear", **env)

    def _token(self) -> dict:
        path = self.state_dir / "spotify_token.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _write_token(self, **fields: str) -> None:
        (self.state_dir / "spotify_token.json").write_text(json.dumps(fields), encoding="utf-8")

    def _flags(self, cfg: MusicScoutConfig) -> dict[str, dict[str, bool]]:
        """sync_ready/api_ready as /api/settings, /api/status and the Spotify tab report them."""
        _, settings = self._call(core_routes.settings, cfg, "GET", "/api/settings")
        _, status = self._call(core_routes.status, cfg, "GET", "/api/status")
        with MusicScoutState(cfg.state_db) as st:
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
        self.assertEqual((code, body), (200, {"api_ready": True, "sync_ready": False, "pass_request": "queued"}))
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

    def test_status_reports_spotify_readiness_only_as_the_two_flags(self) -> None:
        """Review D-32: /api/status carries no third readiness word beside
        the two flags (``configured`` repeated ``sync_ready``; ``needs_spdc``
        had no reader)."""
        cfg = self._cfg()
        Path(cfg.token_file).write_text(json.dumps({"sp_dc": "cookie"}), encoding="utf-8")
        _, status = self._call(core_routes.status, cfg, "GET", "/api/status")
        self.assertEqual(
            status["spotify"],
            {"sync_ready": True, "api_ready": True, "ok": True, "error": ""},
        )


class SavedAppCredentialTests(_SpotifyRouteCase):
    def test_clear_route_removes_the_saved_pair_and_the_env_pair_applies(self) -> None:
        """D-13: a stale UI-saved pair can be cleared, handing back to the env pair."""
        body = {"client_id": "ui-id", "client_secret": "ui-secret"}
        self._call(spotify_routes.creds, self._cfg(**ENV_PAIR), "POST", "/api/spotify/creds", body)
        self.assertEqual(self._cfg(**ENV_PAIR).spotify_client_id, "ui-id")
        code, out = self._call(spotify_routes.clear_creds, self._cfg(**ENV_PAIR), "POST", "/api/spotify/creds/clear")
        self.assertEqual((code, out), (200, {"sync_ready": False, "api_ready": False}))
        self.assertFalse((self.state_dir / "spotify_app.json").exists())
        self.assertEqual(self._cfg(**ENV_PAIR).spotify_client_id, "env-id")

    def test_logs_which_source_supplied_the_client_id_when_both_exist(self) -> None:
        """D-13: with a saved pair and an env pair, the log says the saved pair won."""
        body = {"client_id": "ui-id", "client_secret": "ui-secret"}
        self._call(spotify_routes.creds, self._cfg(), "POST", "/api/spotify/creds", body)
        with self.assertLogs("music_scout.config", "INFO") as logs:
            self._cfg(**ENV_PAIR)
        self.assertTrue(
            any("spotify_app.json" in line and "SPOTIFY_CLIENT_ID" in line for line in logs.output),
            logs.output,
        )

    def _creds_saved(self, **env: str) -> bool:
        _, settings = self._call(core_routes.settings, self._cfg(**env), "GET", "/api/settings")
        return settings["spotify"]["creds_saved"]

    def test_settings_say_whether_an_app_pair_is_saved_in_the_ui(self) -> None:
        """/api/settings tells the UI when there is a saved pair to clear."""
        self.assertIs(self._creds_saved(**ENV_PAIR), False, "an env-only pair reported as saved")
        self._save_pair("ui-id")
        self.assertIs(self._creds_saved(), True)
        self.assertIs(self._creds_saved(**ENV_PAIR), True, "a saved pair hidden by the env pair")
        self._clear_pair(**ENV_PAIR)
        self.assertIs(self._creds_saved(**ENV_PAIR), False)

    def test_one_config_answers_for_the_saved_pair_however_the_file_changes(self) -> None:
        """Review D-35: a request's config is one snapshot, so the active
        pair, creds_set, creds_saved and readiness agree even when another
        request saves or clears the pair after the config was built."""
        self._write_token(refresh_token="rt", client_id="ui-id")
        self._save_pair("ui-id")
        cfg = self._cfg(**ENV_PAIR)
        (self.state_dir / "spotify_app.json").unlink()  # a concurrent clear
        _, settings = self._call(core_routes.settings, cfg, "GET", "/api/settings")
        self.assertEqual(
            (cfg.spotify_client_id, {k: settings["spotify"][k] for k in ("creds_set", "creds_saved", "api_ready")}),
            ("ui-id", {"creds_set": True, "creds_saved": True, "api_ready": True}),
            "D-35: the saved pair was in use but reported as not saved",
        )
        cfg = self._cfg(**ENV_PAIR)
        self._save_pair("ui-id")  # a concurrent save
        _, settings = self._call(core_routes.settings, cfg, "GET", "/api/settings")
        self.assertEqual(
            (cfg.spotify_client_id, {k: settings["spotify"][k] for k in ("creds_set", "creds_saved", "api_ready")}),
            ("env-id", {"creds_set": True, "creds_saved": False, "api_ready": False}),
            "D-35: the env pair was in use but a saved pair was reported",
        )

    def test_an_incomplete_saved_pair_is_not_reported_as_saved(self) -> None:
        """D-35: creds_saved is true exactly when the saved pair is the one in use."""
        (self.state_dir / "spotify_app.json").write_text(json.dumps({"client_id": "ui-id"}), encoding="utf-8")
        cfg = self._cfg(**ENV_PAIR)
        self.assertEqual((cfg.spotify_client_id, self._creds_saved(**ENV_PAIR)), ("env-id", False))

    def test_a_clear_asks_the_file_whether_a_pair_is_saved(self) -> None:
        """D-35 guard: the clear decides under the token file lock, from the
        file, not from a config built before another request saved a pair."""
        stale = self._cfg(**ENV_PAIR)
        self._save_pair("ui-id")
        self._write_token(refresh_token="rt", client_id="ui-id")
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(self.state_dir), **ENV_PAIR}, clear=True):
            self._call(spotify_routes.clear_creds, stale, "POST", "/api/spotify/creds/clear")
        self.assertEqual(self._token(), {}, "the saved app's token outlived its pair")

    def test_clearing_without_a_saved_pair_changes_nothing(self) -> None:
        """With no saved pair the active pair is already the env pair, so a
        clear leaves the token file alone."""
        self._write_token(refresh_token="rt", client_id="other-id")
        self.assertEqual(self._clear_pair(**ENV_PAIR), (200, {"sync_ready": False, "api_ready": False}))
        self.assertEqual(self._token(), {"refresh_token": "rt", "client_id": "other-id"})


class AppPairGrantTests(_SpotifyRouteCase):
    """D-31: a refresh token belongs to one app pair; changing the pair drops it."""

    EXCHANGE: ClassVar[dict[str, str]] = {"url": "http://127.0.0.1/callback?code=abc"}

    def _link_app(self, client_id: str, **env: str) -> None:
        """Save *client_id*'s pair in the UI and finish the OAuth exchange with it."""
        self._save_pair(client_id, **env)
        with mock.patch.object(spotify_routes.spotify_mod, "oauth_exchange_code", return_value={"refresh_token": "rt"}):
            code, body = self._post(spotify_routes.exchange, "/api/spotify/exchange", self.EXCHANGE, **env)
        self.assertEqual((code, body["api_ready"]), (200, True))

    def _refresh_succeeds(self, **env: str) -> None:
        """Refresh the OAuth token with the active app; Spotify accepts it."""
        cfg = self._cfg(**env)
        ok = mock.Mock(status_code=200)
        ok.json.return_value = {"access_token": "acc", "expires_in": 3600}
        with SpotifyClient(cfg.spotify_client_id, cfg.spotify_client_secret, cfg.token_file, cfg=cfg) as sp, \
                mock.patch.object(sp._http, "post", return_value=ok) as post:
            sp._refresh()
        self.assertEqual(post.call_args.kwargs["auth"], (cfg.spotify_client_id, cfg.spotify_client_secret))

    def test_the_exchange_records_which_app_the_token_belongs_to(self) -> None:
        self._link_app("ui-id")
        self.assertEqual(self._token(), {"refresh_token": "rt", "client_id": "ui-id"})

    def test_clearing_the_saved_pair_drops_its_refresh_token(self) -> None:
        """D-31: after a clear the env pair applies, and it cannot refresh the
        UI app's token, so the token goes and api_ready says so."""
        self._link_app("ui-id", **ENV_PAIR)
        code, body = self._clear_pair(**ENV_PAIR)
        self.assertEqual((code, body), (200, {"sync_ready": False, "api_ready": False}))
        self.assertEqual(self._token(), {}, "D-31: the UI app's refresh token outlived its pair")
        neither = {"sync_ready": False, "api_ready": False}
        self.assertEqual(self._flags(self._cfg(**ENV_PAIR)), {"settings": neither, "status": neither, "overview": neither})

    def test_clearing_a_saved_pair_that_matches_the_env_pair_keeps_the_token(self) -> None:
        self._link_app("env-id", **ENV_PAIR)
        self.assertEqual(self._clear_pair(**ENV_PAIR), (200, {"sync_ready": False, "api_ready": True}))
        self.assertEqual(self._token(), {"refresh_token": "rt", "client_id": "env-id"})

    def test_saving_another_client_id_drops_the_token_and_the_same_one_keeps_it(self) -> None:
        self._link_app("ui-id")
        self._save_pair("ui-id")
        self.assertEqual(self._token(), {"refresh_token": "rt", "client_id": "ui-id"})
        self.assertTrue(self._cfg().spotify_api_ready)
        self._save_pair("other-id")
        self.assertEqual(self._token(), {}, "D-31: a new app pair kept the old app's refresh token")
        self.assertFalse(self._cfg().spotify_api_ready)

    def test_changing_the_pair_keeps_the_sp_dc_cookie(self) -> None:
        """The sp_dc cookie belongs to no app, so it stays."""
        self._link_app("ui-id")
        spotify_creds.save_spotify_token(self.state_dir / "spotify_token.json", {"sp_dc": "cookie"})
        self._save_pair("other-id")
        self.assertEqual(self._token(), {"sp_dc": "cookie"})

    def test_a_token_saved_before_client_ids_were_recorded_is_stamped_by_its_first_refresh(self) -> None:
        """D-33: only the app that obtained a token can refresh it, so a
        successful refresh records that app; saving a pair proves nothing and
        records nothing. Upgrading never forces a reconnect."""
        self._write_token(refresh_token="rt")
        self.assertTrue(self._cfg(**ENV_PAIR).spotify_api_ready, "D-31: an upgrade disconnected the Web API")
        self._save_pair("env-id", **ENV_PAIR)
        self.assertEqual(self._token(), {"refresh_token": "rt"}, "D-33: saving a pair claimed the token")
        self._refresh_succeeds(**ENV_PAIR)
        self.assertEqual(self._token(), {"refresh_token": "rt", "client_id": "env-id"},
                         "D-33: a successful refresh did not record the token's app")
        self.assertTrue(self._cfg(**ENV_PAIR).spotify_api_ready)

    def test_a_token_saved_before_client_ids_were_recorded_survives_a_pair_change(self) -> None:
        self._write_token(refresh_token="rt")
        self._save_pair("ui-id", **ENV_PAIR)
        self.assertEqual(self._token(), {"refresh_token": "rt"}, "D-33: a token of unknown app was dropped")

    def test_clearing_a_stale_saved_pair_after_the_upgrade_keeps_the_env_apps_token(self) -> None:
        """D-33: before the UI pair beat the env pair, a stale spotify_app.json
        sat unused while the env app was linked. Clearing it (the README's
        fix) must hand the env app its token back, not drop it."""
        self._save_pair("stale-id")
        self._write_token(refresh_token="rt")
        self.assertEqual(self._clear_pair(**ENV_PAIR), (200, {"sync_ready": False, "api_ready": True}))
        self.assertEqual(self._token(), {"refresh_token": "rt"}, "D-33: clearing the stale pair dropped the env app's token")
        cfg = self._cfg(**ENV_PAIR)
        self.assertEqual((cfg.spotify_client_id, cfg.spotify_api_ready), ("env-id", True))
        self._refresh_succeeds(**ENV_PAIR)
        self.assertEqual(self._token(), {"refresh_token": "rt", "client_id": "env-id"})

    def test_a_token_recorded_for_another_app_is_dropped_on_save_and_on_clear(self) -> None:
        change_pair = {
            "save": lambda: self._save_pair("ui-id", **ENV_PAIR),
            "clear": lambda: self._clear_pair(**ENV_PAIR),
        }
        for action, change in change_pair.items():
            with self.subTest(action):
                self._save_pair("stale-id")
                self._write_token(refresh_token="rt", client_id="stale-id", sp_dc="cookie")
                change()
                self.assertEqual(self._token(), {"sp_dc": "cookie"})

    def test_a_token_issued_to_another_app_is_not_api_ready(self) -> None:
        """D-31: an env pair changed between restarts cannot refresh the token
        the old app obtained, so the Web API is not reported ready."""
        (self.state_dir / "spotify_token.json").write_text(
            json.dumps({"refresh_token": "rt", "client_id": "old-id"}), encoding="utf-8",
        )
        neither = {"sync_ready": False, "api_ready": False}
        self.assertEqual(self._flags(self._cfg(**ENV_PAIR)), {"settings": neither, "status": neither, "overview": neither})


if __name__ == "__main__":
    unittest.main()
