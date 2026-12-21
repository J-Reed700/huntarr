"""OPS-9: the MusicBrainz 1 req/s budget is shared by every Music Scout process
(web, pass, jobs) through a flock'd slot file in the state dir, so separate
processes cannot each spend their own budget."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from music_scout.clients import mb
from music_scout.infra import http_client
from tests.support.configs import make_cfg

# One MB request in a fresh process; prints the seconds it was told to wait.
CHILD_REQUEST = textwrap.dedent(
    """
    import json
    from unittest import mock
    from music_scout.clients import mb
    from music_scout.core.config import MusicScoutConfig

    class _Resp:
        status_code = 200
        headers = {}
        text = ""
        def json(self):
            return {"artists": []}

    cfg = MusicScoutConfig.from_env()
    slept = []
    with mock.patch("music_scout.infra.http_client.time.sleep", side_effect=slept.append), \\
         mock.patch("music_scout.infra.http_client.time.monotonic", return_value=1000.0), \\
         mock.patch.object(mb._client(cfg).session(cfg), "get", return_value=_Resp()):
        mb.mb_get("/artist", {"query": "ops9"}, cfg=cfg)
    print(json.dumps(sum(slept)))
    """
)


class _Resp:
    status_code = 200
    headers: ClassVar[dict] = {}
    text = ""

    @staticmethod
    def json() -> dict:
        return {"artists": []}


class MusicBrainzCrossProcessLimiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.limiter = mb._client(make_cfg(state_dir=Path(self._td.name))).limiter
        self.limiter.reset()
        self.addCleanup(self.limiter.reset)

    def _child_wait(self) -> float:
        out = subprocess.run(
            [sys.executable, "-c", CHILD_REQUEST],
            cwd=os.getcwd(),
            env={**os.environ, "MUSIC_SCOUT_STATE_DIR": self._td.name},
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return float(json.loads(out.stdout.strip().splitlines()[-1]))

    def test_another_process_waits_for_this_processes_slot(self) -> None:
        """OPS-9: a request reserved here pushes the next process's request
        back by the MusicBrainz minimum interval."""
        with mock.patch("music_scout.infra.http_client.time.monotonic", return_value=1000.0):
            self.limiter.acquire()
        waited = self._child_wait()
        self.assertAlmostEqual(
            waited, mb._MIN_INTERVAL, places=6, msg="OPS-9: a second process ignored the shared 1 req/s budget"
        )

    def test_retry_after_back_off_is_honoured_by_other_processes(self) -> None:
        """OPS-9: a 503/Retry-After push-back here also holds back other processes."""
        with mock.patch("music_scout.infra.http_client.time.monotonic", return_value=1000.0):
            self.limiter.push_back(20.0)
        waited = self._child_wait()
        self.assertAlmostEqual(waited, 20.0, places=6, msg="OPS-9: another process ignored MusicBrainz's Retry-After")

    def test_slot_far_beyond_any_retry_after_is_stale(self) -> None:
        """Review D-14: MusicBrainz's Retry-After is capped at 30 s, so a slot
        more than a minute ahead was written before a reboot restarted the
        monotonic clock; it is dropped rather than stalling every request."""
        slot = Path(self._td.name) / "mb_rate.slot"
        slot.write_text(repr(time.monotonic() + 120.0), encoding="ascii")
        slept: list[float] = []
        with mock.patch("music_scout.infra.http_client.time.sleep", side_effect=slept.append):
            http_client.SharedRateLimiter(mb._MIN_INTERVAL, slot).acquire()
        self.assertLess(sum(slept), 2.0, "D-14: a stale slot two minutes ahead stalled MusicBrainz")

    def test_the_config_in_use_picks_the_slot_file(self) -> None:
        """Review D-11: the budget lives in ``cfg.state_dir``, the config's
        one state dir, not wherever MUSIC_SCOUT_STATE_DIR points right now."""
        env_slot = Path(self._td.name) / "mb_rate.slot"
        before = env_slot.read_text(encoding="ascii") if env_slot.exists() else None
        with tempfile.TemporaryDirectory() as other, \
                mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": self._td.name}):
            cfg = make_cfg(state_dir=Path(other))
            with (
                mock.patch.object(mb._client(cfg).session(cfg), "get", return_value=_Resp()),
                mock.patch("music_scout.infra.http_client.time.sleep"),
            ):
                mb.mb_get("/artist", {"query": "d11"}, cfg=cfg)
            self.assertTrue((Path(other) / "mb_rate.slot").is_file(), "D-11: the slot file ignored cfg.state_dir")
            after = env_slot.read_text(encoding="ascii") if env_slot.exists() else None
            self.assertEqual(after, before, "D-11: the request was paced through MUSIC_SCOUT_STATE_DIR's slot")


if __name__ == "__main__":
    unittest.main()
