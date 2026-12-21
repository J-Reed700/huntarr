"""Want status transitions are compare-and-set: a concurrent change is never overwritten."""
from __future__ import annotations

import dataclasses
import os
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.slskd_client import SlskdClient, SlskdError
from music_scout.core import config
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import hunting, reconcile
from music_scout.web.context import Ctx
from music_scout.web.routes import wants as wants_routes


def _cfg(state_dir: Path) -> config.MusicScoutConfig:
    with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
        config.clear_config_cache()
        cfg = config.MusicScoutConfig.from_env()
    return dataclasses.replace(
        cfg,
        state_db=state_dir / "music_scout.db",
        slskd_url="http://slskd:5030",
        slskd_api_key="key",
        min_candidate_ratio=0.8,
        max_candidate_ratio=2.5,
        prefer_lossless=True,
        min_bitrate=192,
        max_attempts=3,
        grab_stale_seconds=3600,
        backoff_seconds=(60, 120),
        ytmusic_fallback=False,
    )


def _responses(text: str, timeout: int) -> list[dict]:
    return [
        {
            "username": "p1",
            "hasFreeUploadSlot": True,
            "files": [
                {"filename": "U2/War/01.flac", "size": 10_000_000},
                {"filename": "U2/War/02.flac", "size": 10_000_000},
            ],
        }
    ]


class WantStatusCasTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self._tmp.name))
        self.st = MusicScoutState(self.cfg.state_db)
        self.st.wants.upsert_want("req:u2", "U2", "War", 1983, 2, "request", cfg=self.cfg)
        self.wid = self.st.wants.want_id_by_key("req:u2")
        self.other = sqlite3.connect(self.cfg.state_db)
        self.lib = mock.MagicMock()
        self.lib.lookup_owned.return_value.owned = False

    def tearDown(self) -> None:
        self.other.close()
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _ui_drop(self) -> None:
        """Another process (the web UI) drops the want."""
        self.other.execute(
            "UPDATE wants SET status='skipped', note='dropped via ui' WHERE id=?", (self.wid,)
        )
        self.other.commit()

    def _stale_grab(self) -> None:
        self.st.grabs.mark_grabbed(self.wid, "p1", "U2/War")
        self.st._conn.execute(
            "UPDATE wants SET grabbed_ts=? WHERE id=?", (int(time.time()) - 7200, self.wid)
        )
        self.st._conn.commit()

    def test_drop_during_search_blocks_enqueue(self) -> None:
        """DATA-8: a drop made between the search and the enqueue means no enqueue and the
        want stays dropped."""
        slskd = mock.MagicMock(spec=SlskdClient)

        def search(text: str, timeout: int) -> list[dict]:
            self._ui_drop()
            return _responses(text, timeout)

        slskd.search.side_effect = search
        hunting.hunt(self.cfg, self.st, slskd, None, True, 2, time.time() + 60)
        self.assertFalse(slskd.enqueue.called, "DATA-8: enqueued a want dropped mid-search")
        self.assertEqual(self.st.wants.get_want(self.wid).status, "skipped", "DATA-8: drop overwritten")

    def test_enqueue_failure_releases_the_claim(self) -> None:
        """DATA-8: the hunter claims before enqueueing and releases the claim when every
        enqueue fails, without counting a grab or a miss."""
        slskd = mock.MagicMock(spec=SlskdClient)
        slskd.search.side_effect = _responses
        slskd.enqueue.side_effect = SlskdError("peer offline")
        hunting.hunt(self.cfg, self.st, slskd, None, True, 2, time.time() + 60)
        w = self.st.wants.get_want(self.wid)
        self.assertEqual((w.status, w.attempts, w.search_misses), ("wanted", 0, 0), "DATA-8: claim not released")
        self.assertIsNone(w.grabbed_username, "DATA-8: released claim kept its peer")
        self.assertIn(("p1", "U2/War"), self.st.grabs.tried_candidates(self.wid), "DATA-8: failed peer not recorded")

    def test_reconcile_keeps_a_concurrent_drop(self) -> None:
        """DATA-8: reconcile must not revert a stale grab the UI dropped meanwhile."""
        self._stale_grab()
        snapshot = self.st.want_queries.all_open()
        self._ui_drop()
        with mock.patch.object(self.st.want_queries, "all_open", return_value=snapshot):
            reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertEqual(self.st.wants.get_want(self.wid).status, "skipped", "DATA-8: reconcile overwrote a drop")

    def test_reconcile_keeps_a_concurrent_retry(self) -> None:
        """DATA-8: reconcile must not exhaust a stale grab the UI retried meanwhile."""
        self.cfg = dataclasses.replace(self.cfg, max_attempts=1)
        self._stale_grab()
        snapshot = self.st.want_queries.all_open()
        with MusicScoutState(self.cfg.state_db) as ui:
            self.assertTrue(ui.want_status.retry_now(self.wid))
        with mock.patch.object(self.st.want_queries, "all_open", return_value=snapshot):
            reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        self.assertEqual(self.st.wants.get_want(self.wid).status, "wanted", "DATA-8: reconcile overwrote a retry")

    def test_reconcile_leaves_a_newer_grab_alone(self) -> None:
        """DATA-8: a stale reconcile snapshot must not revert a grab made after it."""
        self._stale_grab()
        snapshot = self.st.want_queries.all_open()
        with MusicScoutState(self.cfg.state_db) as ui:
            self.assertTrue(ui.want_status.retry_now(self.wid))
            self.assertTrue(ui.grabs.mark_grabbed(self.wid, "p2", "U2/War (p2)"))
        with mock.patch.object(self.st.want_queries, "all_open", return_value=snapshot):
            reconcile.reconcile(self.cfg, self.st, self.lib, None, now=time.time())
        w = self.st.wants.get_want(self.wid)
        self.assertEqual((w.status, w.grabbed_username), ("grabbed", "p2"), "DATA-8: reconcile undid a newer grab")

    def test_drop_during_search_blocks_prowlarr_grab(self) -> None:
        """DATA-8: the Prowlarr fallback claims the want before it sends the grab."""
        self.cfg = dataclasses.replace(self.cfg, prowlarr_after_misses=1)
        slskd = mock.MagicMock(spec=SlskdClient)
        slskd.search.return_value = []
        prowlarr = mock.MagicMock()

        def search(text: str, timeout: int) -> list:
            self._ui_drop()
            return ["release"]

        prowlarr.search.side_effect = search
        release = types.SimpleNamespace(
            key=("prowlarr", "guid-1"), indexer="ix", protocol="torrent", size=1 << 20, lossless=True, title="U2 - War"
        )
        with mock.patch.object(hunting, "rank_releases", return_value=[release]):
            stats = hunting.hunt(self.cfg, self.st, slskd, prowlarr, True, 2, time.time() + 60)
        self.assertFalse(prowlarr.grab.called, "DATA-8: Prowlarr grabbed a want dropped mid-search")
        self.assertEqual(stats["prowlarr"], 0, "DATA-8: counted a grab for a dropped want")
        self.assertEqual(self.st.wants.get_want(self.wid).status, "skipped", "DATA-8: drop overwritten")

    def test_drop_during_search_blocks_ytmusic_download(self) -> None:
        """DATA-8: the YouTube Music fallback claims the want before it downloads."""
        drop_dir = Path(self._tmp.name) / "yt"
        drop_dir.mkdir()
        self.cfg = dataclasses.replace(
            self.cfg, ytmusic_fallback=True, ytmusic_drop_dir=drop_dir, ytmusic_after_misses=1
        )
        slskd = mock.MagicMock(spec=SlskdClient)
        slskd.search.return_value = []
        cand = types.SimpleNamespace(playlist_id="pl-yt", title="War", track_count=2, score=40.0)

        def search_albums(*args, **kwargs) -> list:
            self._ui_drop()
            return [cand]

        with mock.patch("music_scout.clients.ytmusic.ytdlp.ytdlp_available", return_value=True), \
             mock.patch("music_scout.clients.ytmusic.search.search_albums", side_effect=search_albums), \
             mock.patch("music_scout.clients.ytmusic.download.download_album") as download:
            stats = hunting.hunt(self.cfg, self.st, slskd, None, True, 2, time.time() + 60)
        self.assertFalse(download.called, "DATA-8: downloaded a want dropped mid-search")
        self.assertEqual(stats["ytmusic"], 0, "DATA-8: counted a grab for a dropped want")
        self.assertEqual(self.st.wants.get_want(self.wid).status, "skipped", "DATA-8: drop overwritten")

    def test_manual_grab_and_pass_grab_record_one_grab(self) -> None:
        """DATA-8: /api/grab racing the pass must leave exactly one grab on the want."""

        def pass_grabs_meanwhile(username: str, files: list) -> None:
            with MusicScoutState(self.cfg.state_db) as pass_state:
                pass_state.grabs.mark_grabbed(self.wid, "passpeer", "Pass/Dir")

        client = mock.MagicMock()
        client.return_value.__enter__.return_value.enqueue.side_effect = pass_grabs_meanwhile
        body = {
            "id": self.wid,
            "username": "uipeer",
            "dir": "Ui/Dir",
            "files": [{"filename": "Ui/Dir/01.flac", "size": 1}],
        }
        with mock.patch("music_scout.clients.slskd_client.SlskdClient", client):
            wants_routes.grab(Ctx(mock.Mock(), self.cfg, "POST", "/api/grab", {}, body, throttle=Throttle(), refusals=RefusalTally()))
        w = self.st.wants.get_want(self.wid)
        self.assertEqual(w.attempts, 1, "DATA-8: one want grabbed twice")
        self.assertEqual(len(self.st.grabs.attempt_history(self.wid)), 1, "DATA-8: two grabs recorded")


if __name__ == "__main__":
    unittest.main()
