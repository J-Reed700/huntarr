"""MUSIC_SCOUT_UI_TOKEN checks: one atomic verify, a global failure bucket across
all clients for a short token (and none for a long one, which it could only
lock out), and a startup warning for short tokens (R1 A-09)."""
from __future__ import annotations

import collections
import http.client
import json
import logging
import os
import tempfile
import threading
import unittest
from typing import ClassVar
from unittest import mock

from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.web.server import start_ui
from tests.test_web_request_gating import _http_req, _WithUsers

_TOKEN = "ops-token-0123456789"


class UiTokenVerificationTests(_WithUsers):
    def test_concurrent_correct_tokens_are_never_refused(self) -> None:
        """A-09: correct tokens sent concurrently are all accepted (no 429)."""
        codes: collections.Counter[int] = collections.Counter()
        lock = threading.Lock()
        barrier = threading.Barrier(14)

        def client() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                barrier.wait()
                for _ in range(20):
                    conn.request("GET", "/api/auth/me", headers={"X-Music-Scout-Token": _TOKEN})
                    resp = conn.getresponse()
                    resp.read()
                    with lock:
                        codes[resp.status] += 1
            finally:
                conn.close()

        threads = [threading.Thread(target=client) for _ in range(14)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(dict(codes), {200: 280}, "A-09: a correct UI token was refused")

    def test_token_failures_across_many_clients_lock_the_token(self) -> None:
        """A-09: wrong tokens from many addresses trip one global bucket (about 60
        failures per 5 minutes), so rotating addresses buys no extra guesses."""
        codes = []
        for i in range(70):
            st, _h, _d = _http_req(
                self.port,
                "GET",
                "/api/transfers",
                headers={"X-Music-Scout-Token": "wrong-token-00", "X-Forwarded-For": f"198.51.100.{i}"},
            )
            codes.append(st)
        self.assertIn(429, codes, "A-09: 70 wrong tokens from 70 addresses were never throttled")
        first = codes.index(429)
        self.assertGreaterEqual(first, 50, f"A-09: global bucket tripped after only {first} failures")
        self.assertEqual(set(codes[first:]), {429})


class LongUiTokenTests(_WithUsers):
    extra_env: ClassVar[dict[str, str]] = {"MUSIC_SCOUT_UI_TOKEN": "L" * 40}

    def _sign_in_with(self, token: str, client: str) -> str:
        """``signed in``, ``anonymous`` (token refused) or ``locked`` (429)."""
        st, _h, data = _http_req(
            self.port,
            "GET",
            "/api/auth/me",
            headers={"X-Music-Scout-Token": token, "X-Forwarded-For": client},
        )
        if st == 429:
            return "locked"
        self.assertEqual(st, 200, data)
        return "signed in" if json.loads(data)["user"] else "anonymous"

    def test_wrong_tokens_from_many_clients_cannot_lock_out_a_long_token(self) -> None:
        """A-09: a token of 32+ characters has no all-clients bucket, so wrong
        guesses spread over many addresses cannot refuse the right token."""
        outcomes = {self._sign_in_with("wrong-token-00", f"198.51.100.{i}") for i in range(70)}
        self.assertEqual(outcomes, {"anonymous"})
        self.assertEqual(
            self._sign_in_with("L" * 40, "203.0.113.5"),
            "signed in",
            "A-09: wrong guesses from other clients locked out the correct long token",
        )

    def test_one_client_is_still_locked_out_of_a_long_token(self) -> None:
        """A-09: the client's own bucket still binds a long token."""
        outcomes = [self._sign_in_with("wrong-token-00", "198.51.100.9") for _ in range(8)]
        self.assertIn("locked", outcomes)
        self.assertEqual(self._sign_in_with("L" * 40, "198.51.100.9"), "locked")
        self.assertEqual(self._sign_in_with("L" * 40, "198.51.100.10"), "signed in")


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class ShortTokenWarningTests(unittest.TestCase):
    def _startup_messages(self, token: str) -> list[str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        handler = _ListHandler()
        logger = logging.getLogger("music_scout")
        logger.addHandler(handler)
        try:
            env = {"MUSIC_SCOUT_STATE_DIR": tmp.name, "MUSIC_SCOUT_UI_TOKEN": token}
            with mock.patch.dict(os.environ, env, clear=True):
                clear_config_cache()
                srv = start_ui(MusicScoutConfig.from_env, host="127.0.0.1", port=0)
                assert srv is not None
                srv.shutdown()
                srv.server_close()
        finally:
            logger.removeHandler(handler)
            clear_config_cache()
        return [m for m in handler.messages if "MUSIC_SCOUT_UI_TOKEN" in m]

    def test_a_short_ui_token_is_warned_at_startup(self) -> None:
        """A-09: a UI token under 32 characters is warned about (the server still starts)."""
        messages = self._startup_messages("short-token-1234")
        self.assertTrue(messages, "A-09: no warning for a 16-character UI token")
        self.assertIn("32", messages[0])
        self.assertIn("one lockout", messages[0], "A-09: the warning hides that all clients share a lockout")
        self.assertNotIn("short-token-1234", messages[0], "the warning must not echo the token")

    def test_a_long_ui_token_is_not_warned(self) -> None:
        """A-09: a 32-character token is not warned about."""
        self.assertEqual(self._startup_messages("t" * 32), [])


if __name__ == "__main__":
    unittest.main()
