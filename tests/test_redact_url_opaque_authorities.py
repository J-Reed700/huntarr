"""redact_url keeps a URL's authority only when it is a plain host: other
schemes (Apprise-style, whose "host" may be a bot token or a topic) and http(s)
authorities that do not parse as host[:port] become ``scheme://…``, and a
transport error about such a URL quotes none of it (R1 A-14, G2)."""
from __future__ import annotations

import socket
import unittest
from unittest import mock

from music_scout.infra.http_client import HttpError, HttpSession, redact_url

_SECRETS = ("SeCrEt", "TOPIC9", "p4ss")


class OpaqueAuthorityRedactionTests(unittest.TestCase):
    def test_non_http_schemes_keep_only_the_scheme(self) -> None:
        """A-14: tgram://<bot token>/…, ntfys://<topic> and friends expose no authority."""
        for url, expected in (
            ("tgram://SeCrEt/12345", "tgram://…"),
            ("ntfys://TOPIC9", "ntfys://…"),
            ("discord://123/SeCrEt", "discord://…"),
            ("mailto://user:p4ss@gmail.com", "mailto://…"),
        ):
            with self.subTest(url=url):
                self.assertEqual(redact_url(url), expected, f"A-14: {url!r} leaked its authority")
                text = str(HttpError(f"POST {url}: boom")).lower()
                self.assertFalse([s for s in _SECRETS if s.lower() in text], text)

    def test_http_authorities_that_are_not_a_host_are_withheld(self) -> None:
        """A-14: a password with an unencoded '/' or '?', or a host with ';',
        never reaches the text."""
        for url in (
            "https://user:pa/p4ss@host/x",
            "https://user:pa?p4ss@host/x",
            "https://host;SeCrEt/TOPIC9",
            "https://host:SeCrEt/x",
            "http://[not-an-ip]/x",
        ):
            with self.subTest(url=url):
                out = redact_url(url)
                self.assertEqual(out, url.split("://", 1)[0] + "://…", f"A-14: {url!r} → {out!r}")

    def test_an_at_sign_after_the_authority_withholds_it(self) -> None:
        """A-14: a password holding '/', '?' or '#' cuts user:pass@ short, so a
        numeric password makes the user name look like host:port; an '@' after
        the authority withholds it."""
        for url in (
            "http://admin:1234/abcd@host/x",
            "http://admin:1234?abcd@host/x",
            "http://admin:1234#abcd@host",
        ):
            with self.subTest(url=url):
                out = redact_url(url)
                self.assertEqual(out, "http://…", f"A-14: {url!r} leaked its user name as {out!r}")

    def test_plain_hosts_are_still_shown(self) -> None:
        """A-14: ordinary http(s) hosts, ports and IP literals stay readable."""
        for url, expected in (
            ("https://alice:p4ss@ntfy.example/TOPIC9", "https://ntfy.example/…"),
            ("HTTPS://NTFY.EXAMPLE:8443/TOPIC9?x=1", "https://NTFY.EXAMPLE:8443/…"),
            ("http://[2001:db8::1]:8080/TOPIC9", "http://[2001:db8::1]:8080/…"),
            ("http://slskd_1:5030", "http://slskd_1:5030"),
            ("http://192.168.1.5/", "http://192.168.1.5"),
        ):
            with self.subTest(url=url):
                self.assertEqual(redact_url(url), expected)


class TransportErrorTextTests(unittest.TestCase):
    def test_a_colon_after_a_url_is_not_part_of_it(self) -> None:
        """G2: errors read "GET <url>: <detail>"; the colon ends the URL, so one
        with a port and no path keeps its host, and one with a path keeps the
        colon."""
        for text, expected in (
            ("GET http://slskd_1:5030: refused", "GET http://slskd_1:5030: refused"),
            ("GET http://[2001:db8::1]:8080: refused", "GET http://[2001:db8::1]:8080: refused"),
            ("GET https://lidarr:8686/api?apikey=x: refused", "GET https://lidarr:8686/…: refused"),
            ("GET http://admin:1234/abcd@lidarr:8686/api: refused", "GET http://…: refused"),
        ):
            with self.subTest(text=text):
                self.assertEqual(str(HttpError(text)), expected, "G2: the colon after a URL was misread")

    def test_a_transport_error_quotes_no_part_of_a_withheld_authority(self) -> None:
        """A-14: urllib3 splits these URLs at the '/', '?' or '\\' in the
        password, so its error names user and password as host and port; the
        error text keeps none of it. DNS is stubbed: nothing leaves the host."""

        def no_dns(*_args: object, **_kwargs: object) -> None:
            raise socket.gaierror(socket.EAI_NONAME, "name not known")

        with HttpSession(user_agent="music-scout-tests") as http, mock.patch("socket.getaddrinfo", side_effect=no_dns):
            for url in (
                "http://admin:1234/abcd@lidarr:8686/api/v1/system/status",
                "http://admin:pa?ss@lidarr:8686/api",
                "https://tkSeCrEt/ghij@ntfy.example/topic",
                "http://admin:1234\\@lidarr:8686/api",
            ):
                with self.subTest(url=url):
                    with self.assertRaises(HttpError) as caught:
                        http.request("GET", url, retries=0, timeout=2)
                    text = str(caught.exception).lower()
                    leaked = [s for s in ("admin", "1234", "abcd", "tksecret", "ghij") if s in text]
                    self.assertEqual(leaked, [], f"A-14: the error text {text!r} quotes the URL's userinfo")

    def test_status_errors_show_the_url_only_as_redacted(self) -> None:
        """A-14: a 401, a 429 and a body that is not JSON name the URL as
        redact_url shows it, also where a space or a quote in the password or
        the query would end the URL that free-text redaction finds."""
        answers = (
            ("401", mock.Mock(status_code=401, headers={}), "request"),
            ("429", mock.Mock(status_code=429, headers={}), "request"),
            ("bad JSON", mock.Mock(status_code=200, headers={}), "request_json"),
        )
        answers[2][1].json.side_effect = ValueError("Expecting value")
        with HttpSession(user_agent="music-scout-tests") as http:
            for url in (
                "http://admin:pa ssw0rd@lidarr:8686/api",
                "http://admin:pa'ssw0rd@lidarr:8686/api",
                "http://lidarr:8686/api?apikey=abc d3f",
                'http://lidarr:8686/api?apikey=abc"d3f',
            ):
                for name, resp, call in answers:
                    with self.subTest(url=url, answer=name):
                        with (
                            mock.patch.object(http._session, "request", return_value=resp),
                            self.assertRaises(HttpError) as caught,
                        ):
                            getattr(http, call)("GET", url, retries=0)
                        text = str(caught.exception)
                        leaked = [s for s in ("ssw0rd", "d3f") if s in text]
                        self.assertEqual(leaked, [], f"A-14: the error text {text!r} quotes the URL")


if __name__ == "__main__":
    unittest.main()
