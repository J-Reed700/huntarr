"""Bundle-creation refusals carry a typed code that maps to an HTTP status (OPS-8)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout.core.refusal import Refusal, Refused
from music_scout.services import downloads
from music_scout.web.context import refusal_status
from tests.http_harness import LiveServer
from tests.support.bundles import seed_bundles
from tests.support.configs import make_cfg

_GB = 1 << 30


def _selection(n_bytes: int, n_files: int = 1) -> dict:
    files = [{"path": f"/m/{i}.flac", "arc": f"{i}.flac", "size": 1} for i in range(n_files)]
    return {"count": n_files, "bytes": n_bytes, "files": files, "missing": 0}


def _plenty_of_space(_path):
    return SimpleNamespace(f_bavail=1 << 40, f_frsize=1)


class DownloadErrorStatusOverHttp(unittest.TestCase):
    def _post(self, srv: LiveServer, sel: dict, *, statvfs=_plenty_of_space) -> int:
        with mock.patch("music_scout.services.downloads.resolve", return_value=sel), \
             mock.patch("music_scout.services.downloads.os.statvfs", side_effect=statvfs):
            status, _ = srv.request("POST", "/api/downloads", {"title": "t", "item_ids": [1]})
        return status

    def test_insufficient_space_is_507(self) -> None:
        """OPS-8: running out of disk is 507 Insufficient Storage, not a client error."""
        with LiveServer() as srv:
            status = self._post(srv, _selection(10), statvfs=lambda _p: SimpleNamespace(f_bavail=1, f_frsize=1))
            self.assertEqual(status, 507, "OPS-8: insufficient space not reported as 507")

    def test_each_refusal_has_its_status(self) -> None:
        """OPS-8: too large/too many files -> 413, too many active -> 429, nothing -> 400."""
        with LiveServer() as srv:
            self.assertEqual(self._post(srv, _selection(0, n_files=0) | {"count": 0}), 400)
            self.assertEqual(self._post(srv, _selection(10_000 * _GB)), 413)
            self.assertEqual(self._post(srv, _selection(10, n_files=srv.cfg.dl_max_files + 1)), 413)
            seed_bundles(srv.cfg, [   # the harness authenticates with the API token
                {"id": f"q{i}", "requested_by": "token", "status": "queued",
                 "bytes_total": 1, "bytes_done": 0, "created_ts": 1}
                for i in range(downloads.MAX_ACTIVE_PER_USER)
            ])
            self.assertEqual(self._post(srv, _selection(10)), 429)


class RefusalStatusMap(unittest.TestCase):
    def test_every_refusal_kind_has_an_http_status(self) -> None:
        """R1 NIT-4: a kind missing from the map would answer 500 (KeyError), not a refusal."""
        for kind in Refusal:
            with self.subTest(kind=kind):
                self.assertIsInstance(refusal_status(kind), int)


class DownloadErrorCodes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(state_dir=Path(self.tmp.name), dl_max_bundle_bytes=100 * _GB,
                            dl_keep_bytes=200 * _GB, dl_ttl_seconds=3600, dl_max_files=500)

    def _code(self, sel: dict, *, role: str = "", statvfs=_plenty_of_space):
        with mock.patch("music_scout.services.downloads.resolve", return_value=sel), \
             mock.patch("music_scout.services.downloads.os.statvfs", side_effect=statvfs), \
             self.assertRaises(Refused) as cm:
            downloads.create(self.cfg, title="t", requested_by="v", item_ids=[1], role=role)
        return downloads.DownloadErrorCode(cm.exception.detail["code"])

    def test_refusals_raise_typed_codes(self) -> None:
        """OPS-8: create() refuses with a Refused carrying a DownloadErrorCode."""
        codes = getattr(downloads, "DownloadErrorCode", None)
        self.assertIsNotNone(codes, "OPS-8: no DownloadErrorCode enum")
        self.assertIs(self._code(_selection(0, n_files=0) | {"count": 0}), codes.NOTHING_TO_DOWNLOAD)
        self.assertIs(self._code(_selection(1000 * _GB)), codes.TOO_LARGE)
        self.assertIs(self._code(_selection(10, n_files=501)), codes.TOO_MANY_FILES)
        self.assertIs(self._code(_selection(10), statvfs=lambda _p: SimpleNamespace(f_bavail=1, f_frsize=1)),
                      codes.INSUFFICIENT_SPACE)
        self.assertIs(self._code(_selection(11 * _GB), role="viewer"), codes.VIEWER_PENDING_QUOTA)
        seed_bundles(self.cfg, [{"id": "r1", "requested_by": "v", "status": "ready",
                                    "bytes_total": 15 * _GB, "bytes_done": 15 * _GB,
                                    "created_ts": 1, "expires_ts": 0}])
        self.assertIs(self._code(_selection(6 * _GB), role="viewer"), codes.VIEWER_TOTAL_QUOTA)
        seed_bundles(self.cfg, [
            {"id": f"q{i}", "requested_by": "v", "status": "queued", "bytes_total": 1,
             "bytes_done": 0, "created_ts": 1}
            for i in range(downloads.MAX_ACTIVE_PER_USER)
        ])
        self.assertIs(self._code(_selection(10)), codes.TOO_MANY_ACTIVE)


if __name__ == "__main__":
    unittest.main()
