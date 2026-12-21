"""Two processes never spend the same Spotify refresh token at once.

The OAuth refresh read the token file, posted, and wrote back outside the
token-file lock. When Spotify rotates refresh tokens, a second process
refreshing at the same time posts the token the first one just replaced,
and is refused.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from music_scout.clients.spotify import SpotifyClient
from tests.support.clients import client_cfg


class _RotatingSpotify:
    """A token endpoint that issues a new refresh token and revokes the old one."""

    def __init__(self, first: str) -> None:
        self._valid = {first}
        self._n = 0
        self._lock = threading.Lock()

    def post(self, url, *, data, auth, timeout, raise_for_status):
        time.sleep(0.2)  # both callers are in flight together
        with self._lock:
            rt = data["refresh_token"]
            if rt not in self._valid:
                return SimpleNamespace(status_code=400, text='{"error":"invalid_grant"}', json=dict)
            self._valid.discard(rt)
            self._n += 1
            new = f"rt{self._n + 1}"
            self._valid.add(new)
        body = {"access_token": f"at{self._n}", "expires_in": 3600, "refresh_token": new}
        return SimpleNamespace(status_code=200, text="", json=lambda: body)


class RefreshLockTest(unittest.TestCase):
    def test_concurrent_refreshes_both_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            token_file = Path(d) / "spotify_token.json"
            token_file.write_text(json.dumps({"refresh_token": "rt1", "client_id": "cid"}))
            server = _RotatingSpotify("rt1")
            clients = [SpotifyClient("cid", "secret", token_file, cfg=client_cfg()) for _ in range(2)]
            for c in clients:
                c._http.post = server.post
            errors: list[Exception] = []

            def refresh(c: SpotifyClient) -> None:
                try:
                    c.get_access_token()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=refresh, args=(c,)) for c in clients]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(errors, [], "a refresh spent a refresh token another refresh had replaced")
            stored = json.loads(token_file.read_text())["refresh_token"]
            self.assertIn(stored, server._valid, "the stored refresh token was revoked")


if __name__ == "__main__":
    unittest.main()
