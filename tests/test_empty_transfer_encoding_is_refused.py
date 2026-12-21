"""A request with a Transfer-Encoding header is refused whatever its value.
An empty one ("Transfer-Encoding: ") beside a Content-Length passed as
absent, while a proxy in front may frame that request differently (RFC 9112
gives Transfer-Encoding precedence over Content-Length)."""
from __future__ import annotations

import http.client
import io
import unittest
from types import SimpleNamespace

from music_scout.web import framing


def _headers(raw: bytes) -> http.client.HTTPMessage:
    return http.client.parse_headers(io.BytesIO(raw + b"\r\n"))


READER = SimpleNamespace(bare_cr=False, folded=False)


class EmptyTransferEncodingTest(unittest.TestCase):
    def test_empty_transfer_encoding_with_a_length_is_refused(self) -> None:
        headers = _headers(b"Transfer-Encoding: \r\nContent-Length: 2\r\n")
        with self.assertRaises(framing.BodyError) as caught:
            framing.declared_length(headers, READER, "POST", 1024)
        self.assertEqual(caught.exception.code, 411)
        self.assertTrue(caught.exception.close)

    def test_a_plain_length_is_still_read(self) -> None:
        headers = _headers(b"Content-Length: 2\r\n")
        self.assertEqual(framing.declared_length(headers, READER, "POST", 1024), 2)


if __name__ == "__main__":
    unittest.main()
