"""A request through a proxy whose URL is malformed (a password holding an
unencoded '/') raises an HttpError that quotes no part of that URL: urllib3
splits it at the '/', so its parse error and its proxy error name user and
password as host and port. The error names its type, the target URL redacted,
and what went wrong in words the proxy URL never holds: the innermost cause's
type, or the status a proxy refused the tunnel with (R1 A-14, F2; A-30)."""
from __future__ import annotations

import http.server
import ipaddress
import logging
import os
import re
import socket
import threading
import unittest
from unittest import mock

from music_scout.infra.http_client import HttpError, HttpSession

_TARGETS = ("http://lidarr:8686/api/v1/system/status", "https://lidarr:8686/api/v1/system/status")
_PROXY_ENV = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy")


_real_getaddrinfo = socket.getaddrinfo


def _no_dns(*_args: object, **_kwargs: object) -> None:
    raise socket.gaierror(socket.EAI_NONAME, "name not known")


def _ip_literals_only(host: object, *args: object, **kwargs: object) -> object:
    """getaddrinfo for IP literals (no lookup); every name fails to resolve."""
    try:
        ipaddress.ip_address(str(host))
    except ValueError:
        _no_dns()
    return _real_getaddrinfo(host, *args, **kwargs)


class _FakeProxy(http.server.BaseHTTPRequestHandler):
    """Answers CONNECT with the server's ``connect_status`` and, if set, its
    ``connect_reason`` phrase; anything else 502."""

    def do_CONNECT(self) -> None:
        status = self.server.connect_status  # type: ignore[attr-defined]
        self.send_response(status, getattr(self.server, "connect_reason", None))
        if status == 407:
            self.send_header("Proxy-Authenticate", 'Basic realm="proxy"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        pass


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.name}: {record.getMessage()}")


class ProxyFailureReasonTests(unittest.TestCase):
    """A-30: what went wrong at a proxy, told apart without its credentials."""

    def setUp(self) -> None:
        self.proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeProxy)
        self.proxy.connect_status = 502  # type: ignore[attr-defined]
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.addCleanup(self.proxy.server_close)
        self.addCleanup(self.proxy.shutdown)
        for patch in (
            mock.patch.dict(os.environ, dict.fromkeys(_PROXY_ENV, "")),
            mock.patch("socket.getaddrinfo", side_effect=_ip_literals_only),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _error(self, proxy: str, target: str = _TARGETS[1]) -> str:
        """The HttpError text of a GET *target* through *proxy* ("" if none)."""
        with HttpSession(user_agent="music-scout-tests", proxy=proxy) as http:
            try:
                http.request("GET", target, retries=0, timeout=2)
            except HttpError as exc:
                return str(exc)
        return ""

    def test_a_tunnel_refusal_quotes_its_reason_only_up_to_punctuation(self) -> None:
        """A-37: a proxy's reason phrase is quoted only up to its first
        character that is not a letter, space or hyphen, so a phrase holding
        credentials or an address gives no more than its leading words."""
        self.proxy.connect_status = 407  # type: ignore[attr-defined]
        self.proxy.connect_reason = "Denied alice:s3cr3t@proxy.internal:8443"  # type: ignore[attr-defined]
        text = self._error(f"http://puser:ppass@127.0.0.1:{self.proxy.server_address[1]}")
        self.assertTrue(text.endswith(": ProxyError (407 Denied alice)"), f"A-37: {text!r}")
        leaked = [s for s in ("s3cr3t", "proxy.internal", "8443") if s in text]
        self.assertEqual(leaked, [], f"A-37: the proxy's reason phrase leaked {leaked}: {text!r}")

    def test_each_proxy_failure_says_what_went_wrong(self) -> None:
        """A-30: a refused tunnel (407, 502, 403), a proxy refusing connections
        and a proxy name that does not resolve each read differently."""
        port = self.proxy.server_address[1]
        good = f"http://puser:ppass@127.0.0.1:{port}"
        texts = {}
        for status in (407, 502, 403):
            self.proxy.connect_status = status  # type: ignore[attr-defined]
            texts[status] = self._error(good)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        closed_port = closed.getsockname()[1]
        closed.close()
        texts["refused"] = self._error(f"http://puser:ppass@127.0.0.1:{closed_port}")
        texts["unresolved"] = self._error("http://puser:ppass@proxy.invalid:3128")
        shown = "GET https://lidarr:8686/…: ProxyError"
        self.assertEqual(
            texts,
            {
                407: f"{shown} (407 Proxy Authentication Required)",
                502: f"{shown} (502 Bad Gateway)",
                403: f"{shown} (403 Forbidden)",
                "refused": f"{shown} (NewConnectionError)",
                "unresolved": f"{shown} (NameResolutionError)",
            },
            "A-30: proxy failures cannot be told apart",
        )

    def test_malformed_proxy_urls_still_quote_nothing(self) -> None:
        """A-14 (F2), A-30: none of 64 malformed proxy URLs, through a proxy
        that answers or one that does not resolve, is quoted in the error."""
        port = self.proxy.server_address[1]
        fragments = ("proxyuser", "s3cr", "1234", "pa", "9999", "zz", "ä", "p\\")
        leaks = []
        for password in ("s3cr/et", "1234/zz", "pa?ss", "pa#ss", "p@ss/w", "9999", "pä/ss", "p\\ss"):
            for host in ("proxy.invalid:3128", f"127.0.0.1:{port}"):
                for proxy in (f"http://proxyuser:{password}@{host}", f"http://{password}@{host}"):
                    for target in ("http://example.invalid/p", "https://example.invalid/p"):
                        text = self._error(proxy, target).replace("example.invalid/", "")
                        if any(f in text for f in fragments):
                            leaks.append((proxy, target, text))
        self.assertEqual(leaks, [], "A-30: a malformed proxy URL is quoted")


class ProxyErrorTextTests(unittest.TestCase):
    def _fail_through(self, proxy: str, target: str, *, from_env: bool) -> tuple[str, list[str]]:
        """The error of a GET *target* through *proxy*, given to HttpSession or
        set in the environment, and every log line written meanwhile, the
        caller's report of the error last. DNS is stubbed: nothing leaves the
        host."""
        records = _Records()
        root = logging.getLogger()
        root.addHandler(records)
        self.addCleanup(root.removeHandler, records)
        self.addCleanup(root.setLevel, root.level)
        root.setLevel(logging.DEBUG)
        env = dict.fromkeys(_PROXY_ENV, "")
        if from_env:
            env.update(HTTP_PROXY=proxy, http_proxy=proxy, HTTPS_PROXY=proxy, https_proxy=proxy)
        raised: Exception | None = None
        with (
            mock.patch.dict(os.environ, env),
            mock.patch("socket.getaddrinfo", side_effect=_no_dns),
            HttpSession(user_agent="music-scout-tests", proxy=None if from_env else proxy) as http,
        ):
            try:
                http.request("GET", target, retries=0, timeout=2)
            except Exception as exc:  # noqa: BLE001 - what escapes is under test
                raised = exc
        self.assertIsInstance(
            raised, HttpError, f"A-14 (F2): {type(raised).__name__} escaped HttpSession unredacted"
        )
        logging.getLogger("music-scout.test").warning("status check failed: %s", raised)
        return str(raised), records.lines

    def test_a_proxy_url_that_fails_to_parse_is_quoted_nowhere(self) -> None:
        """A-14 (F2): urllib3 cannot parse 'user:pa' as host:port; neither the
        error nor any log line names user or password."""
        for target in _TARGETS:
            for from_env in (False, True):
                with self.subTest(target=target, from_env=from_env):
                    text, lines = self._fail_through(
                        "http://user:pa/ss@proxy:3128", target, from_env=from_env
                    )
                    for where in (text, *lines):
                        self.assertEqual(
                            re.findall(r"\b(?:user|pa|ss)\b", where),
                            [],
                            f"A-14 (F2): {where!r} quotes the proxy URL's userinfo",
                        )
                    self.assertIn("lidarr:8686/…", text)

    def test_a_proxy_that_cannot_be_reached_is_named_only_by_type(self) -> None:
        """A-14 (F2), A-30: a numeric password makes 'user:1234' look like
        host:port, so urllib3's ProxyError names the user as the proxy host;
        the error and the caller's log line give the types of the error and of
        its cause, and the target only. (urllib3's own DEBUG line still names
        the host and port it connects to.)"""
        for target in _TARGETS:
            for from_env in (False, True):
                with self.subTest(target=target, from_env=from_env):
                    text, lines = self._fail_through(
                        "http://user:1234/ss@proxy:3128", target, from_env=from_env
                    )
                    for where in (text, lines[-1]):
                        self.assertEqual(
                            re.findall(r"\buser\b|1234|\bss\b", where),
                            [],
                            f"A-14 (F2): {where!r} quotes the proxy URL's userinfo",
                        )
                    self.assertIn("lidarr:8686/…", text)
                    self.assertTrue(text.endswith(": ProxyError (NameResolutionError)"), text)

    def test_what_requests_leaves_unwrapped_is_an_http_error_too(self) -> None:
        """A-14 (F2): urllib3 refuses a proxy host with an empty or overlong
        label in its own connect, and requests encodes the proxy's credentials
        as Latin-1, neither wrapped by requests; each is an HttpError naming
        only its type."""
        overlong = "u" * 70
        for proxy, secrets in (
            ("http://first..last:1234/ss@proxy:3128", ("first", "last", "1234")),
            (f"http://{overlong}:1234/ss@proxy:3128", (overlong[:20], "1234")),
            ("http://usār:paāss@proxy:3128", ("ā", "\\u0101", "position")),
        ):
            for target in _TARGETS:
                with self.subTest(proxy=proxy[:40], target=target):
                    text, lines = self._fail_through(proxy, target, from_env=False)
                    leaked = [s for s in secrets if s in text or s in lines[-1]]
                    self.assertEqual(leaked, [], f"A-14 (F2): {text!r} quotes the proxy URL")
                    self.assertIn("lidarr:8686/…", text)

    def test_a_callers_own_value_error_still_propagates(self) -> None:
        """A-14 (F2): only URL and encoding failures are wrapped; a caller's
        mistake (a zero timeout) stays a ValueError with its message, not a
        transport error to retry."""
        raised: Exception | None = None
        with mock.patch("socket.getaddrinfo", side_effect=_no_dns), HttpSession(user_agent="music-scout-tests") as http:
            try:
                http.request("GET", _TARGETS[0], retries=0, timeout=0)
            except Exception as exc:  # noqa: BLE001 - what escapes is under test
                raised = exc
        self.assertIs(type(raised), ValueError, f"A-14 (F2): a caller's mistake came out as {raised!r}")
        self.assertIn("timeout", str(raised))


if __name__ == "__main__":
    unittest.main()
