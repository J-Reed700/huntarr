"""A request through a proxy whose URL is malformed (a password holding an
unencoded '/') raises an HttpError that quotes no part of that URL: urllib3
splits it at the '/', so its parse error and its proxy error name user and
password as host and port. The error names only its type and the target URL,
redacted (R1 A-14, F2)."""
from __future__ import annotations

import logging
import os
import re
import socket
import unittest
from unittest import mock

from huntarr.http_client import HttpError, HttpSession

_TARGETS = ("http://lidarr:8686/api/v1/system/status", "https://lidarr:8686/api/v1/system/status")
_PROXY_ENV = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy")


def _no_dns(*_args: object, **_kwargs: object) -> None:
    raise socket.gaierror(socket.EAI_NONAME, "name not known")


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.name}: {record.getMessage()}")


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
            HttpSession(proxy=None if from_env else proxy) as http,
        ):
            try:
                http.request("GET", target, retries=0, timeout=2)
            except Exception as exc:  # noqa: BLE001 - what escapes is under test
                raised = exc
        self.assertIsInstance(
            raised, HttpError, f"A-14 (F2): {type(raised).__name__} escaped HttpSession unredacted"
        )
        logging.getLogger("huntarr.test").warning("status check failed: %s", raised)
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
        """A-14 (F2): a numeric password makes 'user:1234' look like host:port,
        so urllib3's ProxyError names the user as the proxy host; the error
        and the caller's log line say ProxyError and the target only. (urllib3's
        own DEBUG line still names the host and port it connects to.)"""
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
                    self.assertTrue(text.endswith("ProxyError"), text)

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
        with mock.patch("socket.getaddrinfo", side_effect=_no_dns), HttpSession() as http:
            try:
                http.request("GET", _TARGETS[0], retries=0, timeout=0)
            except Exception as exc:  # noqa: BLE001 - what escapes is under test
                raised = exc
        self.assertIs(type(raised), ValueError, f"A-14 (F2): a caller's mistake came out as {raised!r}")
        self.assertIn("timeout", str(raised))


if __name__ == "__main__":
    unittest.main()
