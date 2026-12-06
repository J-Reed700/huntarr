"""A request through a proxy whose URL is malformed (a password holding an
unencoded '/') quotes no part of that URL: urllib3 splits it at the '/', so
its parse error and its proxy error name user and password as host and port.
The error names only its type and the target URL, redacted (R1 A-14, F2)."""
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


def _no_connection(*_args: object, **_kwargs: object) -> None:
    raise ConnectionRefusedError(61, "Connection refused")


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
        caller's report of the error included. DNS and connections are stubbed:
        nothing leaves the host."""
        records = _Records()
        root = logging.getLogger()
        root.addHandler(records)
        self.addCleanup(root.removeHandler, records)
        self.addCleanup(root.setLevel, root.level)
        root.setLevel(logging.DEBUG)
        env = dict.fromkeys(_PROXY_ENV, "")
        if from_env:
            env.update(HTTP_PROXY=proxy, http_proxy=proxy, HTTPS_PROXY=proxy, https_proxy=proxy)
        with (
            mock.patch.dict(os.environ, env),
            mock.patch("socket.getaddrinfo", side_effect=_no_dns),
            mock.patch("socket.create_connection", side_effect=_no_connection),
            HttpSession(proxy=None if from_env else proxy) as http,
            self.assertRaises(HttpError) as caught,
        ):
            http.request("GET", target, retries=0, timeout=2)
        logging.getLogger("huntarr.test").warning("status check failed: %s", caught.exception)
        return str(caught.exception), records.lines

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
        and the caller's log line say ProxyError and the target only."""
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


if __name__ == "__main__":
    unittest.main()
