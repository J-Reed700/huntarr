"""X-Forwarded-Proto and X-Forwarded-Host are read from the hop a trusted
proxy added, as X-Forwarded-For is, not from the left end, which the client
writes: a client sending "X-Forwarded-Proto: http" to a proxy that appends
its own value turned the request into plain HTTP (no Secure cookie, and an
https Origin no longer same-origin)."""
from __future__ import annotations

import os
import tempfile
import unittest
from email.message import Message
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.web.identity import RequestIdentity

PROXY = "10.0.0.3"


def _headers(**values: str) -> Message:
    msg = Message()
    msg["Host"] = "music-scout.internal:8080"
    for name, value in values.items():
        msg[name.replace("_", "-")] = value
    return msg


class ForwardedProtoHostTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = {"MUSIC_SCOUT_STATE_DIR": td.name, "MUSIC_SCOUT_TRUSTED_PROXIES": "10.0.0.0/24"}
        with mock.patch.dict(os.environ, env, clear=True):
            clear_config_cache()
            self.cfg = MusicScoutConfig.from_env()
        self.addCleanup(clear_config_cache)

    def _who(self, **values: str) -> RequestIdentity:
        return RequestIdentity.resolve(_headers(**values), PROXY, tls=False, cfg=self.cfg)

    def test_a_proto_the_client_sent_ahead_of_the_proxys_is_ignored(self) -> None:
        who = self._who(X_Forwarded_For="203.0.113.9", X_Forwarded_Proto="http, https")
        self.assertTrue(who.https)

    def test_a_host_the_client_sent_ahead_of_the_proxys_is_ignored(self) -> None:
        who = self._who(X_Forwarded_For="203.0.113.9", X_Forwarded_Host="evil.example, music.example")
        self.assertEqual(who.host, "music.example")

    def test_two_appending_proxies_give_the_outer_proxys_view(self) -> None:
        who = self._who(
            X_Forwarded_For="203.0.113.9, 10.0.0.2",
            X_Forwarded_Proto="http, https, http",
            X_Forwarded_Host="evil.example, music.example, music-scout.internal",
        )
        self.assertTrue(who.https)
        self.assertEqual(who.host, "music.example")

    def test_an_overwriting_proxy_chain_keeps_its_one_value(self) -> None:
        who = self._who(X_Forwarded_For="203.0.113.9, 10.0.0.2", X_Forwarded_Proto="https")
        self.assertTrue(who.https)

    def test_an_untrusted_peer_is_not_believed(self) -> None:
        who = RequestIdentity.resolve(
            _headers(X_Forwarded_Proto="https", X_Forwarded_Host="evil.example"),
            "198.51.100.1", tls=False, cfg=self.cfg,
        )
        self.assertFalse(who.https)
        self.assertEqual(who.host, "music-scout.internal:8080")


if __name__ == "__main__":
    unittest.main()
