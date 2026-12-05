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

from huntarr import ytmusic
from huntarr.config import HuntarrConfig
from tests.fake_ytdlp import WRITE_ONE_TRACK, install_fake_ytdlp

ROOT = Path(__file__).resolve().parent.parent
SOLVER_HINT = "WARNING: [youtube] No supported JavaScript runtime could be found; challenge solving will fail"

WARN_AND_RECORD_ARGV = f"""
import json, os, pathlib, sys
pathlib.Path(os.environ["FAKE_YTDLP_RECORD"]).write_text(json.dumps(sys.argv[1:]))
for _ in range(3):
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

    def test_ytdlp_warnings_are_logged_not_suppressed(self) -> None:
        """ACQ-2: no ``--no-warnings``; each distinct yt-dlp warning is logged once."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop = tmp / "incoming"
            drop.mkdir()
            record = tmp / "argv.json"
            with mock.patch.dict(
                os.environ,
                {
                    "HUNTARR_STATE_DIR": str(tmp),
                    "HUNTARR_YTMUSIC_DROP_DIR": str(drop),
                    "HUNTARR_YTMUSIC_SLEEP_SECONDS": "0",
                },
                clear=True,
            ):
                cfg = HuntarrConfig.from_env()
            cand = ytmusic.YtAlbumCandidate(
                browse_id="MPREb_w",
                playlist_id="OLAK5uy_warn01",
                title="Album",
                artist="Artist",
                year=2024,
                track_count=1,
                kind="album",
                url="https://music.youtube.com/playlist?list=OLAK5uy_warn01",
                score=95.0,
            )
            env = {
                **install_fake_ytdlp(tmp / "bin", WARN_AND_RECORD_ARGV),
                "FAKE_YTDLP_RECORD": str(record),
            }
            with mock.patch.dict(os.environ, env), self.assertLogs("huntarr.ytmusic", "WARNING") as logs:
                ytmusic.download_album(cfg, cand)
            self.assertNotIn("--no-warnings", json.loads(record.read_text()), "ACQ-2: warnings suppressed")
            hits = [line for line in logs.output if "No supported JavaScript runtime" in line]
            self.assertEqual(len(hits), 1, f"ACQ-2: expected the solver hint logged once, got {logs.output}")


if __name__ == "__main__":
    unittest.main()
