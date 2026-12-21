"""SEC-12: the YouTube Music proxy URL (which may embed credentials) reaches
yt-dlp through its environment, never its argv, is never bypassed by an
inherited NO_PROXY, and never surfaces in yt-dlp output Music Scout keeps."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.ytmusic import (
    account as ytmusic_account,
)
from music_scout.clients.ytmusic import (
    download as ytmusic_download,
)
from music_scout.clients.ytmusic import (
    errors as ytmusic_errors,
)
from music_scout.clients.ytmusic import (
    search as ytmusic_search,
)
from music_scout.core.config import MusicScoutConfig
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp

PROXY = "socks5://vpnuser:s3cret-pw@gluetun:1080"
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

RECORD_ARGV_AND_PROXY_ENV = """
import json, os, pathlib, sys
pathlib.Path(os.environ["FAKE_YTDLP_RECORD"]).write_text(json.dumps({
    "argv": sys.argv[1:],
    "env": {k: v for k, v in os.environ.items() if k.lower().endswith("_proxy")},
}))
if "--dump-single-json" in sys.argv:
    print(json.dumps({"formats": []}))
    raise SystemExit(0)
""" + WRITE_ONE_TRACK

FAIL_ECHOING_PROXY = """
import os, sys
print(f"ERROR: Unable to connect to proxy {os.environ['HTTPS_PROXY']}", file=sys.stderr)
raise SystemExit(1)
"""

# Echoes the proxy password alone, as written and %-encoded, the way an
# HTTP library's error message may.
FAIL_ECHOING_PASSWORD = """
import os, sys, urllib.parse
_pw = urllib.parse.unquote(urllib.parse.urlsplit(os.environ["HTTPS_PROXY"]).password)
print(f"ERROR: proxy refused user vpnuser password {_pw} (sent {urllib.parse.quote(_pw)})", file=sys.stderr)
raise SystemExit(1)
"""

# Echoes the password inside a video id and in a proxy URL without scheme.
FAIL_ECHOING_PASSWORD_IN_TEXT = """
import os, sys, urllib.parse
_pw = urllib.parse.urlsplit(os.environ["HTTPS_PROXY"]).password
print(f"ERROR: [youtube] {_pw}nd123: unavailable through vpnuser:{_pw}@gluetun", file=sys.stderr)
raise SystemExit(1)
"""


def _candidate() -> ytmusic_search.YtAlbumCandidate:
    return ytmusic_search.YtAlbumCandidate(
        browse_id="MPREb_p",
        playlist_id="OLAK5uy_proxy01",
        title="Album",
        credits=("Artist",),
        year=2024,
        track_count=1,
        kind="album",
        url="https://music.youtube.com/playlist?list=OLAK5uy_proxy01",
        score=95.0,
    )


class YtDlpProxyEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.drop = self.tmp / "incoming"
        self.drop.mkdir()
        self.record = self.tmp / "record.json"
        with mock.patch.dict(
            os.environ,
            {
                "MUSIC_SCOUT_STATE_DIR": str(self.tmp),
                "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(self.drop),
                "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS": "0",
                "MUSIC_SCOUT_YTMUSIC_PROXY": PROXY,
            },
            clear=True,
        ):
            self.cfg = MusicScoutConfig.from_env()
        env = {
            **install_fake_ytdlp(self.tmp / "bin", RECORD_ARGV_AND_PROXY_ENV),
            "FAKE_YTDLP_RECORD": str(self.record),
        }
        self._env = mock.patch.dict(os.environ, env)
        self._env.start()
        for var in _PROXY_VARS:
            os.environ.pop(var, None)

    def tearDown(self) -> None:
        self._env.stop()
        self._td.cleanup()

    def _assert_proxy_only_in_env(self) -> None:
        seen = json.loads(self.record.read_text())
        leaked = [a for a in seen["argv"] if "s3cret-pw" in a]
        self.assertEqual(leaked, [], "SEC-12: proxy credentials leaked into yt-dlp argv")
        self.assertNotIn("--proxy", seen["argv"], "SEC-12: proxy passed on the command line")
        for var in _PROXY_VARS:
            self.assertEqual(seen["env"].get(var), PROXY, f"SEC-12: {var} not set for yt-dlp")

    def test_download_passes_proxy_via_environment_only(self) -> None:
        """SEC-12: download_album hands the proxy to yt-dlp via HTTP(S)_PROXY/ALL_PROXY."""
        ytmusic_download.download_album(self.cfg, _candidate())
        self._assert_proxy_only_in_env()

    def test_probe_passes_proxy_via_environment_only(self) -> None:
        """SEC-12: probe_account hands the proxy to yt-dlp via HTTP(S)_PROXY/ALL_PROXY."""
        ytmusic_account.probe_account(self.cfg)
        self._assert_proxy_only_in_env()

    def test_inherited_no_proxy_cannot_bypass_the_proxy(self) -> None:
        """SEC-12: a NO_PROXY inherited from the container never lets
        YouTube traffic skip the configured proxy."""
        with mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
            ytmusic_account.probe_account(self.cfg)
        seen = json.loads(self.record.read_text())
        for var in ("NO_PROXY", "no_proxy"):
            self.assertNotIn(var, seen["env"], f"SEC-12: inherited {var} lets yt-dlp bypass the proxy")

    def test_proxy_echoed_by_ytdlp_is_redacted(self) -> None:
        """SEC-12: a yt-dlp error line echoing the proxy never carries its
        credentials into the raised error or the probe result."""
        with mock.patch.dict(os.environ, install_fake_ytdlp(self.tmp / "fail-bin", FAIL_ECHOING_PROXY)):
            with self.assertRaises(ytmusic_errors.YtMusicError) as ctx:
                ytmusic_download.download_album(self.cfg, _candidate())
            probe = ytmusic_account.probe_account(self.cfg)
        self.assertNotIn("s3cret-pw", str(ctx.exception), "SEC-12: proxy credentials in a download error")
        self.assertNotIn("s3cret-pw", json.dumps(probe), "SEC-12: proxy credentials in the probe result")


    def test_proxy_password_echoed_alone_is_redacted(self) -> None:
        """Review D-16: the proxy password is hidden even when yt-dlp echoes it
        without the rest of the URL, in plain or %-encoded form."""
        for proxy, plain, encoded in (
            ("http://vpnuser:s3cr@t!@gluetun:8888", "s3cr@t!", "s3cr%40t%21"),
            ("http://vpnuser:pa%3Ass%2Fw0rd@gluetun:8888", "pa:ss/w0rd", "pa%3Ass/w0rd"),
        ):
            with self.subTest(proxy=proxy):
                cfg = dataclasses.replace(self.cfg, ytmusic_proxy=proxy)
                with mock.patch.dict(os.environ, install_fake_ytdlp(self.tmp / "pw-bin", FAIL_ECHOING_PASSWORD)):
                    with self.assertRaises(ytmusic_errors.YtMusicError) as ctx:
                        ytmusic_download.download_album(cfg, _candidate())
                    probe = json.dumps(ytmusic_account.probe_account(cfg))
                self.assertIn("refused user vpnuser", str(ctx.exception))
                for leaked in (plain, encoded):
                    self.assertNotIn(leaked, str(ctx.exception), "D-16: proxy password in a download error")
                    self.assertNotIn(leaked, probe, "D-16: proxy password in the probe result")

    def test_short_proxy_password_is_hidden_only_inside_urls(self) -> None:
        """Review D-28: a password under six characters is hidden where it
        sits in a URL, not in every word that contains it; a longer one is
        hidden everywhere."""
        for password, hidden_everywhere in (("pw", False), ("pw2345", True)):
            with self.subTest(password=password):
                cfg = dataclasses.replace(self.cfg, ytmusic_proxy=f"http://vpnuser:{password}@gluetun:8888")
                with (
                    mock.patch.dict(os.environ, install_fake_ytdlp(self.tmp / "txt-bin", FAIL_ECHOING_PASSWORD_IN_TEXT)),
                    self.assertRaises(ytmusic_errors.YtMusicError) as ctx,
                ):
                    ytmusic_download.download_album(cfg, _candidate())
                error = str(ctx.exception)
                self.assertIn("vpnuser:<redacted>@gluetun", error, "D-28: the password in a URL was not hidden")
                if hidden_everywhere:
                    self.assertNotIn(password, error, "D-28: a long password was left in the error")
                else:
                    self.assertIn(f"[youtube] {password}nd123:", error, "D-28: a short password mangled other text")


if __name__ == "__main__":
    unittest.main()
