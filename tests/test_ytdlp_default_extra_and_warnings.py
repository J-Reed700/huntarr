"""ACQ-2: yt-dlp is installed with its ``[default]`` extra (which brings the
``yt-dlp-ejs`` JS-challenge solver), and its warnings (e.g. "no JS runtime")
are surfaced in our logs instead of being suppressed with ``--no-warnings``."""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.ytmusic import download as ytmusic_download
from music_scout.clients.ytmusic import search as ytmusic_search
from music_scout.core.config import MusicScoutConfig
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp

ROOT = Path(__file__).resolve().parent.parent
SOLVER_HINT = "WARNING: [youtube] No supported JavaScript runtime could be found; challenge solving will fail"

WARN_AND_RECORD_ARGV = f"""
import json, os, pathlib, sys
pathlib.Path(os.environ["FAKE_YTDLP_RECORD"]).write_text(json.dumps(sys.argv[1:]))
for _ in range(3):
    print({SOLVER_HINT!r}, file=sys.stderr)
""" + WRITE_ONE_TRACK

# yt-dlp prints this for every music.youtube.com playlist URL; the redirect
# is expected and keeps the music clients (and Premium format 141).
MUSIC_REDIRECT = (
    "WARNING: [youtube:tab] YouTube Music is not directly supported. "
    "Redirecting to https://www.youtube.com/playlist?list=OLAK5uy_warn01"
)
WARN_REDIRECT_AND_SOLVER = f"""
import json, os, pathlib, sys
pathlib.Path(os.environ["FAKE_YTDLP_RECORD"]).write_text(json.dumps(sys.argv[1:]))
print({MUSIC_REDIRECT!r}, file=sys.stderr)
print({SOLVER_HINT!r}, file=sys.stderr)
""" + WRITE_ONE_TRACK


def _ytdlp_requirements(text: str) -> list[str]:
    return re.findall(r"""(?m)^\s*["']?(yt-dlp[^"',\s]*)""", text)


class YtDlpPackagingAndWarningsTests(unittest.TestCase):
    def test_requirements_and_pyproject_install_the_default_extra(self) -> None:
        """ACQ-2: both dependency manifests pin ``yt-dlp[default]``."""
        for manifest in ("requirements.txt", "pyproject.toml"):
            reqs = _ytdlp_requirements((ROOT / manifest).read_text(encoding="utf-8"))
            self.assertEqual(len(reqs), 1, f"{manifest}: expected one yt-dlp requirement, got {reqs}")
            self.assertTrue(
                reqs[0].startswith("yt-dlp[default]"),
                f"ACQ-2: {manifest} installs {reqs[0]!r} without the [default] extra",
            )

    def _download(self, body: str) -> tuple[list[str], list[str]]:
        """Run ``download_album`` against a fake yt-dlp running *body*; return
        the argv it got and the music_scout.ytmusic WARNING log lines."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            record = tmp / "argv.json"
            with mock.patch.dict(
                os.environ,
                {
                    "MUSIC_SCOUT_STATE_DIR": str(tmp),
                    "MUSIC_SCOUT_YTMUSIC_DROP_DIR": str(drop),
                    "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS": "0",
                },
                clear=True,
            ):
                cfg = MusicScoutConfig.from_env()
            cand = ytmusic_search.YtAlbumCandidate(
                browse_id="MPREb_w",
                playlist_id="OLAK5uy_warn01",
                title="Album",
                credits=("Artist",),
                year=2024,
                track_count=1,
                kind="album",
                url="https://music.youtube.com/playlist?list=OLAK5uy_warn01",
                score=95.0,
            )
            env = {
                **install_fake_ytdlp(tmp / "bin", body),
                "FAKE_YTDLP_RECORD": str(record),
            }
            with mock.patch.dict(os.environ, env), self.assertLogs("music_scout.ytmusic", "WARNING") as logs:
                ytmusic_download.download_album(cfg, cand)
            return json.loads(record.read_text()), logs.output

    def test_ytdlp_warnings_are_logged_not_suppressed(self) -> None:
        """ACQ-2: no ``--no-warnings``; each distinct yt-dlp warning is logged once."""
        argv, logs = self._download(WARN_AND_RECORD_ARGV)
        self.assertNotIn("--no-warnings", argv, "ACQ-2: warnings suppressed")
        hits = [line for line in logs if "No supported JavaScript runtime" in line]
        self.assertEqual(len(hits), 1, f"ACQ-2: expected the solver hint logged once, got {logs}")

    def test_youtube_music_redirect_notice_is_not_logged(self) -> None:
        """Review D-9: the "YouTube Music is not directly supported.
        Redirecting to ..." line yt-dlp prints for every grab is expected,
        so it is not logged as a WARNING; other warnings still are."""
        _argv, logs = self._download(WARN_REDIRECT_AND_SOLVER)
        self.assertEqual([line for line in logs if "not directly supported" in line], [], logs)
        self.assertEqual(len([line for line in logs if "No supported JavaScript runtime" in line]), 1, logs)


if __name__ == "__main__":
    unittest.main()
