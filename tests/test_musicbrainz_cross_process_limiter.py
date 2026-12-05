"""OPS-9: the MusicBrainz 1 req/s budget is shared by every huntarr process
(web, pass, jobs) through a flock'd slot file in the state dir, so separate
processes cannot each spend their own budget."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from huntarr import mb
from huntarr.config import clear_config_cache

# One MB request in a fresh process; prints the seconds it was told to wait.
CHILD_REQUEST = textwrap.dedent(
    """
    import json
    from unittest import mock
    from huntarr import mb

    class _Resp:
        status_code = 200
        headers = {}
        text = ""
        def json(self):
            return {"artists": []}

    slept = []
    with mock.patch("huntarr.http_client.time.sleep", side_effect=slept.append), \\
         mock.patch.object(mb._session(), "get", return_value=_Resp()):
        mb.mb_get("/artist", {"query": "ops9"})
    print(json.dumps(sum(slept)))
    """
)


class MusicBrainzCrossProcessLimiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        env = mock.patch.dict(os.environ, {"HUNTARR_STATE_DIR": self._td.name})
        env.start()
        self.addCleanup(env.stop)
        clear_config_cache()
        self.addCleanup(clear_config_cache)
        mb._client.limiter.reset()
        self.addCleanup(mb._client.limiter.reset)

    def _child_wait(self) -> float:
        out = subprocess.run(
            [sys.executable, "-c", CHILD_REQUEST],
            cwd=os.getcwd(),
            env=dict(os.environ),
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return float(json.loads(out.stdout.strip().splitlines()[-1]))

    def test_another_process_waits_for_this_processes_slot(self) -> None:
        """OPS-9: a request reserved here pushes the next process's request
        back by the MusicBrainz minimum interval."""
        mb._client.limiter.acquire()
        waited = self._child_wait()
        self.assertGreaterEqual(
            waited, mb._MIN_INTERVAL - 0.3, "OPS-9: a second process ignored the shared 1 req/s budget"
        )

    def test_retry_after_back_off_is_honoured_by_other_processes(self) -> None:
        """OPS-9: a 503/Retry-After push-back here also holds back other processes."""
        mb._client.limiter.push_back(20.0)
        waited = self._child_wait()
        self.assertGreaterEqual(waited, 19.0, "OPS-9: another process ignored MusicBrainz's Retry-After")


if __name__ == "__main__":
    unittest.main()
