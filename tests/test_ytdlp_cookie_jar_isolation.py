"""DATA-9: yt-dlp rewrites its ``--cookies`` jar on exit. Every run must use a
private 0600 copy that is deleted afterwards, so the user's canonical cookie
file is never rewritten, and a cookie save during a download is never lost.

The fake yt-dlp drives the real ``yt_dlp`` library's cookie jar (local file
I/O only), so the write-back is the genuine one."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from huntarr import ytmusic
from huntarr.config import HuntarrConfig
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp

OLD_JAR = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2000000000\tSAPISID\told-sapisid\n"
NEW_HEADER = "Cookie: SAPISID=new-sapisid; LOGIN_INFO=new-login"

# Loads the jar the way any yt-dlp extraction does, optionally waits for the
# test, then lets YoutubeDL.close() write the jar back.
REAL_JAR_ROUNDTRIP = """
import json, os, pathlib, stat, sys, time
import yt_dlp
_args = sys.argv[1:]
_jar = _args[_args.index("--cookies") + 1]
_ydl = yt_dlp.YoutubeDL({"cookiefile": _jar, "quiet": True})
_ydl.cookiejar
pathlib.Path(os.environ["FAKE_YTDLP_RECORD"]).write_text(json.dumps(
    {"jar": _jar, "mode": stat.S_IMODE(os.stat(_jar).st_mode)}))
_go = os.environ.get("FAKE_YTDLP_GO")
if _go:
    _end = time.monotonic() + 10
    while not pathlib.Path(_go).exists() and time.monotonic() < _end:
        time.sleep(0.01)
_ydl.close()
if "--dump-single-json" in _args:
    print(json.dumps({"formats": []}))
    raise SystemExit(0)
""" + WRITE_ONE_TRACK


def _candidate() -> ytmusic.YtAlbumCandidate:
    return ytmusic.YtAlbumCandidate(
        browse_id="MPREb_c",
        playlist_id="OLAK5uy_cookie01",
        title="Album",
        artist="Artist",
        year=2024,
        track_count=1,
        kind="album",
        url="https://music.youtube.com/playlist?list=OLAK5uy_cookie01",
        score=95.0,
    )


class YtDlpCookieJarIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.drop = self.tmp / "incoming"
        self.drop.mkdir()
        self.record = self.tmp / "record.json"
        with mock.patch.dict(
            os.environ,
            {
                "HUNTARR_STATE_DIR": str(self.tmp),
                "HUNTARR_YTMUSIC_DROP_DIR": str(self.drop),
                "HUNTARR_YTMUSIC_SLEEP_SECONDS": "0",
            },
            clear=True,
        ):
            self.cfg = HuntarrConfig.from_env()
        self.jar = self.cfg.ytmusic_cookies_file
        assert self.jar is not None
        ytmusic.save_cookies(self.jar, OLD_JAR)
        self.env = {
            **install_fake_ytdlp(self.tmp / "bin", REAL_JAR_ROUNDTRIP),
            "FAKE_YTDLP_RECORD": str(self.record),
        }

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_run_leaves_canonical_cookie_file_untouched(self) -> None:
        """DATA-9: a download never rewrites the canonical jar's bytes or mode."""
        before = (self.jar.read_bytes(), stat.S_IMODE(self.jar.stat().st_mode))
        with mock.patch.dict(os.environ, self.env):
            ytmusic.download_album(self.cfg, _candidate())
        after = (self.jar.read_bytes(), stat.S_IMODE(self.jar.stat().st_mode))
        self.assertEqual(after, before, "DATA-9: yt-dlp rewrote the canonical cookie file")

    def test_each_run_uses_a_private_0600_copy_that_is_deleted(self) -> None:
        """DATA-9: yt-dlp gets a 0600 temp copy, removed once the run ends."""
        with mock.patch.dict(os.environ, self.env):
            ytmusic.probe_account(self.cfg)
        seen = json.loads(self.record.read_text())
        self.assertNotEqual(Path(seen["jar"]), self.jar, "DATA-9: yt-dlp got the canonical jar")
        self.assertEqual(seen["mode"], 0o600)
        self.assertFalse(Path(seen["jar"]).exists(), "DATA-9: the temp cookie copy was left behind")

    def test_cookies_saved_during_a_download_survive_it(self) -> None:
        """DATA-9: a cookie save racing a download is not clobbered when yt-dlp exits."""
        go = self.tmp / "go"
        errors: list[BaseException] = []

        def run() -> None:
            try:
                ytmusic.download_album(self.cfg, _candidate())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.dict(os.environ, {**self.env, "FAKE_YTDLP_GO": str(go)}):
            worker = threading.Thread(target=run)
            worker.start()
            end = time.monotonic() + 10
            while not self.record.exists() and time.monotonic() < end:
                time.sleep(0.01)
            ytmusic.save_cookies(self.jar, NEW_HEADER)
            go.write_text("go")
            worker.join(timeout=20)
        self.assertEqual(errors, [])
        jar_text = self.jar.read_text()
        self.assertIn("new-sapisid", jar_text, "DATA-9: yt-dlp's exit clobbered freshly saved cookies")
        self.assertNotIn("old-sapisid", jar_text)


if __name__ == "__main__":
    unittest.main()
