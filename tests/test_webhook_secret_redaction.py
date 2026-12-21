"""Webhook / service secrets never reach HttpError text or logs (SEC-6)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from music_scout.clients.subsonic import SubsonicClient, SubsonicError
from music_scout.infra.http_client import HttpError, HttpSession
from music_scout.infra.notify import Notifier
from tests.support.clients import client_cfg

# (webhook URL, the secret parts it carries)
_WEBHOOKS = (
    ("https://discord.com/api/webhooks/123456789/DiScOrDtOkEn-abc_XYZ", ("123456789", "DiScOrDtOkEn")),
    ("https://gotify.example/message?token=GoTiFyToKeN42", ("GoTiFyToKeN42",)),
    ("https://ntfy.sh/my-private-topic-77", ("my-private-topic-77",)),
    ("https://alice:NtFyPaSsWoRd@ntfy.example/alerts-topic", ("alice", "NtFyPaSsWoRd", "alerts-topic")),
)


def _transport_error(url: str) -> requests.ConnectionError:
    """What requests/urllib3 really raise: path and query echoed after ``url:``."""
    parts = requests.utils.urlparse(url)
    tail = parts.path + (f"?{parts.query}" if parts.query else "")
    return requests.ConnectionError(
        f"HTTPSConnectionPool(host='{parts.hostname}', port=443): Max retries exceeded"
        f" with url: {tail} (Caused by NewConnectionError('<urllib3.connection."
        f"HTTPSConnection object at 0x10>: Failed to establish a new connection'))"
    )


class WebhookRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)

    def _assert_clean(self, text: str, secrets: tuple[str, ...], url: str) -> None:
        for secret in secrets:
            self.assertNotIn(secret, text, f"SEC-6: secret of {url} leaked: {text}")

    def test_transport_errors_are_logged_without_secrets(self) -> None:
        """SEC-6: notifier failure logs hold none of the webhook's secret parts."""
        for url, secrets in _WEBHOOKS:
            with self.subTest(url=url):
                with (
                    mock.patch("requests.Session.request", side_effect=_transport_error(url)),
                    self.assertLogs("music_scout.infra.notify", level="WARNING") as logs,
                ):
                    self.assertFalse(Notifier(url, 0, self.state_dir, user_agent="music-scout-tests").send("hi", force=True))
                self._assert_clean("\n".join(logs.output), secrets, url)
                self.assertIn("notification failed", logs.output[0])

    def test_http_status_errors_hold_no_secrets(self) -> None:
        """SEC-6: 'HTTP <status> on <url>' keeps only scheme://host[:port]."""
        for url, secrets in _WEBHOOKS:
            with self.subTest(url=url):
                resp = mock.Mock(status_code=401, headers={})
                with (
                    mock.patch("requests.Session.request", return_value=resp),
                    HttpSession(user_agent="music-scout-tests") as http,
                    self.assertRaises(HttpError) as caught,
                ):
                    http.post(url, json={})
                self._assert_clean(str(caught.exception), secrets, url)
                self.assertEqual(caught.exception.status, 401)
                host = requests.utils.urlparse(url).hostname
                self.assertIn(host, str(caught.exception))

    def test_wrapped_exception_text_is_not_chained_verbatim(self) -> None:
        """SEC-6: the raw requests exception (full path) is not attached for tracebacks."""
        url, secrets = _WEBHOOKS[0]
        with (
            mock.patch("requests.Session.request", side_effect=_transport_error(url)),
            HttpSession(user_agent="music-scout-tests") as http,
            self.assertRaises(HttpError) as caught,
        ):
            http.post(url, json={})
        exc = caught.exception
        self._assert_clean(str(exc), secrets, url)
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__suppress_context__)

    def test_schemeless_url_echo_is_redacted(self) -> None:
        """SEC-6: requests echoes a URL without a scheme verbatim (MissingSchema)."""
        with HttpSession(user_agent="music-scout-tests") as http, self.assertRaises(HttpError) as caught:
            http.post("ntfy.sh/my-private-topic-77", data=b"x")
        self.assertNotIn("my-private-topic-77", str(caught.exception))

    def test_schemeless_url_with_whitespace_is_redacted(self) -> None:
        """SEC-6: requests strips the URL before echoing it; redaction must match."""
        with HttpSession(user_agent="music-scout-tests") as http, self.assertRaises(HttpError) as caught:
            http.post("  ntfy.sh/my-private-topic-77\n", data=b"x")
        self.assertNotIn(
            "my-private-topic-77", str(caught.exception), "SEC-6: padded scheme-less URL echoed"
        )

    def test_invalid_header_value_is_not_echoed(self) -> None:
        """SEC-6: requests echoes an invalid header value (e.g. a padded API key)."""
        with HttpSession(user_agent="music-scout-tests") as http, self.assertRaises(HttpError) as caught:
            http.get("http://nd:4533/api", headers={"X-Api-Key": " SECRETKEY123"})
        self.assertNotIn("SECRETKEY123", str(caught.exception), "SEC-6: header value echoed")
        self.assertIn("invalid header value", str(caught.exception))

    def test_subsonic_errors_rely_on_shared_redaction(self) -> None:
        """SEC-6: subsonic auth params stay out of errors via the shared redaction."""
        with (
            SubsonicClient("http://nd:4533", "nd-user", "supersecret", cfg=client_cfg()) as sub,
            mock.patch("requests.Session.request", side_effect=requests.ConnectionError(
                "HTTPConnectionPool(host='nd', port=4533): Max retries exceeded with url: "
                "/rest/getPlaylists?u=nd-user&t=deadbeefcafe&s=salt123&v=1.16.1 (Caused by x)"
            )),
            self.assertRaises(SubsonicError) as caught,
        ):
            sub.playlists()
        text = str(caught.exception)
        for secret in ("deadbeefcafe", "salt123", "nd-user"):
            self.assertNotIn(secret, text)
        self.assertIn("Max retries exceeded", text, "SEC-6: subsonic still hides the cause locally")


if __name__ == "__main__":
    unittest.main()
