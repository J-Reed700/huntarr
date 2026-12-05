"""Tests for huntarr.config (env parsing, validation, tunables, secrets, cache)."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from huntarr import config as cfg_mod
from huntarr.config import (
    HuntarrConfig,
    clear_config_cache,
    parse_tunable,
    save_apply_override,
    save_spotify_app,
    save_spotify_token,
    save_tunables,
)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        clear_config_cache()

    def tearDown(self):
        clear_config_cache()
        self.tmp.cleanup()

    def _env(self, **extra):
        base = {
            "HUNTARR_STATE_DIR": str(self.state_dir),
        }
        base.update(extra)
        return mock.patch.dict(os.environ, base, clear=True)

    def test_env_str_strips_whitespace_and_reads_new_vars(self):
        with self._env(
            SPOTIFY_PROXY="  http://proxy.local:8888  ",
            HUNTARR_STORAGE_FSTYPE="   ",
            HUNTARR_TRUSTED_PROXIES=" 10.0.0.0/8 , 192.168.0.0/16 ",
            HUNTARR_USER_AGENT_CONTACT=" ops@example.com ",
            HUNTARR_BACKOFF_SECONDS="60, 120, 300",
            HUNTARR_MISS_RETRY_SECONDS="3600",
            HUNTARR_DL_MAX_GB="10",
            HUNTARR_DL_KEEP_GB="20",
            HUNTARR_DL_TTL_HOURS="12",
            HUNTARR_DL_MAX_FILES="500",
        ):
            cfg = HuntarrConfig.from_env()
            self.assertEqual(cfg.spotify_proxy, "http://proxy.local:8888")
            self.assertIsNone(cfg.storage_fstype)
            self.assertEqual(cfg.trusted_proxies, ("10.0.0.0/8", "192.168.0.0/16"))
            self.assertEqual(cfg.user_agent_contact, "ops@example.com")
            self.assertEqual(cfg.backoff_seconds, (60, 120, 300))
            self.assertEqual(cfg.miss_retry_seconds, 3600)
            self.assertEqual(cfg.dl_max_bundle_bytes, 10 * (1 << 30))
            self.assertEqual(cfg.dl_keep_bytes, 20 * (1 << 30))
            self.assertEqual(cfg.dl_ttl_seconds, 12 * 3600)
            self.assertEqual(cfg.dl_max_files, 500)

    def test_non_dict_json_files_do_not_crash(self):
        (self.state_dir / "settings.json").write_text('["not", "a", "dict"]')
        (self.state_dir / "spotify_app.json").write_text('"str"')
        (self.state_dir / "spotify_token.json").write_text("12345")
        with self._env():
            cfg = HuntarrConfig.from_env()
            self.assertEqual(cfg.interval, 1800)
            self.assertEqual(cfg.spotify_client_id, "")
            self.assertFalse(cfg.spotify_configured)

    def test_pair_consistent_spotify_creds(self):
        save_spotify_app(
            HuntarrConfig.from_env() if False else type("C", (), {"state_dir": self.state_dir})(),
            "file_id",
            "file_secret",
        )
        # Incomplete env pair must NOT mix env id with file secret
        with self._env(SPOTIFY_CLIENT_ID="env_only_id"):
            cfg = HuntarrConfig.from_env()
            self.assertEqual((cfg.spotify_client_id, cfg.spotify_client_secret), ("file_id", "file_secret"))
        # Complete env pair wins
        with self._env(SPOTIFY_CLIENT_ID="env_id", SPOTIFY_CLIENT_SECRET="env_secret"):
            cfg = HuntarrConfig.from_env()
            self.assertEqual((cfg.spotify_client_id, cfg.spotify_client_secret), ("env_id", "env_secret"))

    def test_parse_tunable_rejects_bool_and_non_int_float(self):
        self.assertEqual(parse_tunable("max_grabs_per_pass", 10), 10)
        self.assertEqual(parse_tunable("prefer_lossless", False), False)
        with self.assertRaises(ValueError):
            parse_tunable("max_grabs_per_pass", True)
        with self.assertRaises(ValueError):
            parse_tunable("max_grabs_per_pass", 3.5)
        with self.assertRaises(ValueError):
            parse_tunable("max_grabs_per_pass", 999)
        with self.assertRaises(ValueError):
            parse_tunable("prefer_lossless", "true")
        with self.assertRaises(ValueError):
            parse_tunable("unknown_key", 1)

    def test_atomic_savers_and_token_merge(self):
        with self._env():
            cfg = HuntarrConfig.from_env()
            applied = save_tunables(cfg, {"interval": 600, "max_grabs_per_pass": True, "bogus": 1})
            self.assertEqual(applied, {"interval": 600})
            save_apply_override(cfg, True)
            save_spotify_app(cfg, "cid", "csec")
            self.assertEqual(stat.S_IMODE((self.state_dir / "spotify_app.json").stat().st_mode), 0o600)

            save_spotify_token(cfg, {"sp_dc": "dc_secret"})
            save_spotify_token(cfg.token_file, {"refresh_token": "rt_secret", "access_token": "acc"})
            tok = json.loads(cfg.token_file.read_text())
            self.assertEqual(tok, {"sp_dc": "dc_secret", "refresh_token": "rt_secret", "access_token": "acc"})
            self.assertEqual(stat.S_IMODE(cfg.token_file.stat().st_mode), 0o600)

            cfg2 = HuntarrConfig.from_env()
            self.assertEqual(cfg2.interval, 600)
            self.assertTrue(cfg2.apply)
            self.assertTrue(cfg2.spotify_configured)

    def test_cache_hits_without_reparsing_until_file_changes(self):
        with self._env():
            cfg1 = HuntarrConfig.from_env()
            with mock.patch("huntarr.config._read_json_dict", side_effect=AssertionError("should hit cache")):
                cfg2 = HuntarrConfig.from_env()
            self.assertIs(cfg1, cfg2)
            save_apply_override(cfg1, True)
            cfg3 = HuntarrConfig.from_env()
            self.assertTrue(cfg3.apply)

    def test_invalid_dl_byte_overrides_use_gb_hours_fallback(self):
        with self._env(
            HUNTARR_DL_MAX_BUNDLE_BYTES="invalid",
            HUNTARR_DL_KEEP_BYTES="bogus",
            HUNTARR_DL_TTL_SECONDS="nope",
            HUNTARR_DL_MAX_GB="12",
            HUNTARR_DL_KEEP_GB="24",
            HUNTARR_DL_TTL_HOURS="6",
        ):
            cfg = HuntarrConfig.from_env()
            self.assertEqual(cfg.dl_max_bundle_bytes, 12 * (1 << 30))
            self.assertEqual(cfg.dl_keep_bytes, 24 * (1 << 30))
            self.assertEqual(cfg.dl_ttl_seconds, 6 * 3600)

    def test_provider_priority_parsing_env_and_tunable_persistence(self):
        # Default ordering
        with self._env():
            cfg = HuntarrConfig.from_env()
            self.assertEqual(cfg.provider_priority, ("slskd", "prowlarr", "ytmusic"))

        # Deduplicates, preserves order, fills omitted providers at end
        self.assertEqual(
            parse_tunable("provider_priority", "ytmusic,slskd"),
            ("ytmusic", "slskd", "prowlarr"),
        )
        self.assertEqual(
            parse_tunable("provider_priority", ["PROWLARR", "ytmusic", "prowlarr"]),
            ("prowlarr", "ytmusic", "slskd"),
        )
        self.assertEqual(
            parse_tunable("provider_priority", "ytmusic"),
            ("ytmusic", "slskd", "prowlarr"),
        )

        # Rejects unknown providers, empty inputs, and invalid types
        for bad in ("", "   ", [], ["spotify"], "ytmusic,bogus", 123, True, [1, "slskd"]):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                parse_tunable("provider_priority", bad)

        # Env var overrides default; invalid env var falls back cleanly
        with self._env(HUNTARR_PROVIDER_PRIORITY="prowlarr, slskd"):
            cfg_env = HuntarrConfig.from_env()
            self.assertEqual(cfg_env.provider_priority, ("prowlarr", "slskd", "ytmusic"))

        with self._env(HUNTARR_PROVIDER_PRIORITY="not_a_provider"):
            cfg_bad_env = HuntarrConfig.from_env()
            self.assertEqual(cfg_bad_env.provider_priority, ("slskd", "prowlarr", "ytmusic"))

        # settings.json tunable overrides env var and persists via save_tunables
        with self._env(HUNTARR_PROVIDER_PRIORITY="prowlarr,slskd,ytmusic"):
            cfg0 = HuntarrConfig.from_env()
            applied = save_tunables(cfg0, {"provider_priority": "ytmusic,slskd,prowlarr"})
            self.assertEqual(applied, {"provider_priority": ["ytmusic", "slskd", "prowlarr"]})
            cfg1 = HuntarrConfig.from_env()
            self.assertEqual(cfg1.provider_priority, ("ytmusic", "slskd", "prowlarr"))


if __name__ == "__main__":
    unittest.main()
