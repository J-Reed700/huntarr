"""MUSIC_SCOUT_ALLOWED_HOSTS takes a URL as its host, and names what it ignores.

An entry such as ``https://nas.example.com`` parsed as no host at all, which
matches nothing: every request got 400 and nothing said why. A URL now
gives its host and any explicit port; an entry that is still not a host is
logged, and still matches nothing, so a typo never opens the allowlist.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from music_scout.core import config
from music_scout.core.netaddr import host_allowed, split_host


def _allowed(value: str) -> tuple[tuple[str, str], ...]:
    with mock.patch.dict(os.environ, {"MUSIC_SCOUT_ALLOWED_HOSTS": value}):
        config.clear_config_cache()
        try:
            return config.MusicScoutConfig.from_env().allowed_hosts
        finally:
            config.clear_config_cache()


class AllowedHostsTest(unittest.TestCase):
    def test_a_url_names_its_host(self) -> None:
        allowed = _allowed("https://NAS.example.com/")
        self.assertTrue(host_allowed(split_host("nas.example.com", "https"), allowed),
                        "a URL entry refused its own host")
        self.assertTrue(host_allowed(split_host("nas.example.com:8080", "http"), allowed))

    def test_a_urls_port_is_kept(self) -> None:
        allowed = _allowed("http://nas.lan:8686, [::1]:8686")
        self.assertTrue(host_allowed(split_host("nas.lan:8686", "http"), allowed))
        self.assertFalse(host_allowed(split_host("nas.lan:9000", "http"), allowed))
        self.assertTrue(host_allowed(split_host("[::1]:8686", "http"), allowed))

    def test_a_malformed_entry_is_logged_and_matches_nothing(self) -> None:
        with self.assertLogs("music_scout.config", level="WARNING") as logs:
            allowed = _allowed("nas.lan:http")
        self.assertIn("nas.lan:http", "\n".join(logs.output))
        self.assertFalse(host_allowed(split_host("nas", "http"), allowed))
        self.assertNotEqual(allowed, (), "a malformed allowlist must not allow every host")


if __name__ == "__main__":
    unittest.main()
