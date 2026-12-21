"""An expired download bundle is gone, even before a sweep deletes it (OPS-2)."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.services import downloads
from tests.http_harness import LiveServer
from tests.scheduler_harness import make_cfg, run_scheduler
from tests.support.bundles import seed_bundles


def _ready_bundle(cfg, bid: str, *, expires_ts: int) -> dict:
    dl_dir = downloads._dir(cfg)
    zip_path = dl_dir / f"{bid}.zip"
    zip_path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    b = {"id": bid, "title": "T", "requested_by": "harness-admin", "created_ts": 1,
         "status": "ready", "files": 1, "bytes_total": 22, "bytes_done": 22,
         "path": str(zip_path), "error": "", "expires_ts": expires_ts, "served": 0}
    seed_bundles(cfg, [b])
    return b


class ExpiredBundlesAreNotServed(unittest.TestCase):
    def test_expired_ready_bundle_answers_410(self) -> None:
        """OPS-2: past expires_ts the archive is not streamed and not marked served."""
        with LiveServer() as srv:
            _ready_bundle(srv.cfg, "b_old", expires_ts=int(time.time()) - 5)
            with mock.patch("music_scout.services.downloads.mark_served") as served:
                status, _ = srv.request("GET", "/api/downloads/file?id=b_old")
            self.assertEqual(status, 410, "OPS-2: expired bundle was served")
            served.assert_not_called()

    def test_unexpired_ready_bundle_still_streams(self) -> None:
        """OPS-2 control: a live bundle is served normally."""
        with LiveServer() as srv:
            _ready_bundle(srv.cfg, "b_live", expires_ts=int(time.time()) + 3600)
            status, body = srv.request("GET", "/api/downloads/file?id=b_live")
            self.assertEqual(status, 200)
            self.assertTrue(body.startswith(b"PK"))

    def test_scheduler_sweeps_expired_bundles(self) -> None:
        """OPS-2: the scheduler expires bundles even when nobody creates a new one."""
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            cfg.state_dir.mkdir(parents=True)
            _ready_bundle(cfg, "b_old", expires_ts=int(time.time()) - 5)
            run_scheduler(cfg)
            self.assertIsNone(downloads.get(cfg, "b_old"), "OPS-2: expired bundle never swept")
            self.assertFalse((downloads._dir(cfg) / "b_old.zip").exists())


if __name__ == "__main__":
    unittest.main()
