"""A grab claim that was never sent never strands its want: the hunter releases it on any
failure before the send completes, and reconcile releases one left by a dead process,
without charging the peer (DATA-8)."""
from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout import scheduler
from music_scout.clients.slskd_client import SlskdClient, SlskdError, norm_dir
from music_scout.clients.ytmusic import download as ytmusic_download
from music_scout.clients.ytmusic import search as ytmusic_search
from music_scout.core import config
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.services import hunting, reconcile

_RESPONSE = [
    {
        "username": "p1",
        "hasFreeUploadSlot": True,
        "files": [
            {"filename": "U2/War/01.flac", "size": 10_000_000},
            {"filename": "U2/War/02.flac", "size": 10_000_000},
        ],
    }
]


class UnsentClaimsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.MusicScoutConfig.from_env(),
                state_db=state_dir / "music_scout.db",
                min_candidate_ratio=0.8,
                max_candidate_ratio=2.5,
                prefer_lossless=True,
                min_bitrate=192,
                ytmusic_fallback=False,
                prowlarr_after_misses=1,
            )
        self.st = MusicScoutState(self.cfg.state_db)
        self.st.wants.upsert_want("request:u2-war", "U2", "War", 1983, 2, "request", cfg=self.cfg)
        self.wid = self.st.wants.want_id_by_key("request:u2-war")
        self.slskd = mock.MagicMock(spec=SlskdClient)
        self.slskd.search.return_value = _RESPONSE
        self.slskd.download_states.return_value = {}
        self.lib = mock.MagicMock()
        self.lib.lookup_owned.return_value.owned = False

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _hunt(self, prowlarr=None) -> None:
        hunting.hunt(self.cfg, self.st, self.slskd, prowlarr, True, 2, time.time() + 60)

    def _assert_released(self, msg: str) -> None:
        w = self.st.wants.get_want(self.wid)
        self.assertEqual((w.status, w.grabbed_username, w.attempts), ("wanted", None, 0), msg)

    def _half_stale(self) -> float:
        """Long past any send (a day, at the default 48 h stale timeout), long before stale."""
        return time.time() + self.cfg.grab_stale_seconds // 2

    def _peer_outcomes(self) -> list[tuple]:
        return [tuple(r) for r in self.st._conn.execute("SELECT * FROM peer_stats")]

    def test_crash_before_the_send_releases_the_claim(self) -> None:
        """DATA-8 (R1-E7): a pass killed before its enqueue completes leaves the want queued."""
        self.slskd.enqueue.side_effect = SystemExit(1)
        with self.assertRaises(SystemExit):
            self._hunt()
        self._assert_released("R1-E7: a crash before the send stranded the claim")
        self.assertEqual(self.st.grabs.tried_candidates(self.wid), set(), "R1-E7: an unsent peer was marked tried")

    def test_unexpected_error_before_the_send_releases_the_claim(self) -> None:
        """DATA-8 (R1-E7): any other error before the enqueue completes releases the claim
        and propagates, without marking the peer tried."""
        self.slskd.enqueue.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self._hunt()
        self._assert_released("R1-E7: an unexpected error stranded the claim")
        self.assertEqual(self.st.grabs.tried_candidates(self.wid), set())

    def test_unexpected_prowlarr_error_releases_the_claim(self) -> None:
        """DATA-8 (R1-E7): the Prowlarr fallback releases its claim on any error too."""
        self.slskd.search.return_value = []
        prowlarr = mock.MagicMock()
        release = mock.Mock(key=("prowlarr:idx", "guid-1"), title="U2 - War FLAC",
                            indexer="idx", protocol="torrent", size=1 << 20, lossless=True)
        prowlarr.search.return_value = [release]
        prowlarr.grab.side_effect = RuntimeError("boom")
        with mock.patch.object(hunting, "rank_releases", return_value=[release]), \
             self.assertRaises(RuntimeError):
            self._hunt(prowlarr)
        self._assert_released("R1-E7: an unexpected Prowlarr error stranded the claim")

    def test_unexpected_download_error_releases_the_claim(self) -> None:
        """DATA-8 (R1-E7): the YouTube Music fallback releases its claim on any error too."""
        want = self.st.wants.get_want(self.wid)
        cand = mock.Mock(playlist_id="pl-yt", title="War", track_count=2, score=99.0)
        with mock.patch.object(ytmusic_search, "search_albums", return_value=[cand]), \
             mock.patch.object(ytmusic_download, "download_album", side_effect=KeyboardInterrupt), \
             self.assertRaises(KeyboardInterrupt):
            hunting._ytmusic_fallback(self.cfg, self.st, want, True, set(), deadline=time.time() + 3600)
        self._assert_released("R1-E7: an interrupted download stranded the claim")

    def test_unsent_bound_outlasts_any_sender(self) -> None:
        """DATA-8 (R1-E7): the bound is past a killed pass's last download, at any deadline."""
        for deadline in (60, 1200, 7200):
            cfg = dataclasses.replace(self.cfg, pass_deadline=deadline)
            longest = deadline + scheduler.KILL_GRACE + ytmusic_download.MAX_DOWNLOAD_SECONDS
            self.assertGreater(reconcile.unsent_claim_seconds(cfg), longest, f"R1-E7: bound below a sender at {deadline}s")

    def test_reconcile_releases_a_claim_no_process_sent(self) -> None:
        """DATA-8 (R1-E7): a claim past the unsent bound, with no grab recorded and no
        transfer in slskd, goes back to the queue without a peer outcome; not a second
        sooner."""
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        bound_ts = self.st.wants.get_want(self.wid).grabbed_ts + reconcile.unsent_claim_seconds(self.cfg)
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=bound_ts)
        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed", "R1-E7: released a claim a pass may still send")
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=bound_ts + 1)
        self._assert_released("R1-E7: an unsent claim stranded the want")
        self.assertEqual(self._peer_outcomes(), [], "R1-E7: an unsent claim charged the peer")

    def test_no_claim_goes_stale_before_the_unsent_bound(self) -> None:
        """DATA-8 (R1-E7): a stale timeout shorter than the unsent bound neither fails a
        claim a sender may still hold nor charges its peer."""
        cfg = dataclasses.replace(self.cfg, grab_stale_seconds=3600)
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        claimed_ts = self.st.wants.get_want(self.wid).grabbed_ts
        self.assertGreater(reconcile.unsent_claim_seconds(cfg), 3601)
        reconcile.reconcile(cfg, self.st, self.lib, self.slskd, now=claimed_ts + 3601)
        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed", "R1-E7: a claim went stale inside the unsent bound")
        self.assertEqual(self._peer_outcomes(), [], "R1-E7: a claim never sent charged the peer")
        reconcile.reconcile(cfg, self.st, self.lib, self.slskd, now=claimed_ts + reconcile.unsent_claim_seconds(cfg) + 1)
        self._assert_released("R1-E7: an unsent claim stranded the want")
        self.assertEqual(self._peer_outcomes(), [], "R1-E7: an unsent claim charged the peer")

    def test_stale_claim_never_sent_charges_no_peer(self) -> None:
        """DATA-8 (R1-E7): a claim gone stale with nothing recorded under it goes back to
        the queue without a peer outcome or backoff, even when slskd cannot be asked."""
        cfg = dataclasses.replace(self.cfg, grab_stale_seconds=3600)
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        self.slskd.download_states.side_effect = SlskdError("slskd restarting")
        stale_ts = self.st.wants.get_want(self.wid).grabbed_ts + reconcile.unsent_claim_seconds(cfg) + 1
        reconcile.reconcile(cfg, self.st, self.lib, self.slskd, now=stale_ts)
        self._assert_released("R1-E7: a stale unsent claim was not released")
        self.assertEqual(self._peer_outcomes(), [], "R1-E7: a stale claim never sent charged the peer")
        self.assertLessEqual(self.st.wants.get_want(self.wid).next_attempt_ts, stale_ts, "R1-E7: a claim never sent was backed off")

    def test_unreachable_slskd_holds_a_claim_until_stale_then_cancels(self) -> None:
        """DATA-8 (R2-3): while slskd cannot be asked, a claim past the unsent bound may
        still be downloading: it is released only once stale, and the release tries to
        cancel whatever transfer it left."""
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        self.slskd.download_states.side_effect = SlskdError("slskd restarting")
        claimed_ts = self.st.wants.get_want(self.wid).grabbed_ts
        self.assertGreater(self.cfg.grab_stale_seconds, reconcile.unsent_claim_seconds(self.cfg) + 1)
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=claimed_ts + reconcile.unsent_claim_seconds(self.cfg) + 1)
        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed", "R2-3: released a claim slskd could not show")
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=claimed_ts + self.cfg.grab_stale_seconds + 1)
        self._assert_released("R2-3: a stale claim was kept while slskd is unreachable")
        self.slskd.cancel_dir.assert_called_once_with("p1", "U2/War")

    def test_reconcile_releases_an_unsent_external_claim(self) -> None:
        """DATA-8 (R2-3): a Prowlarr or YouTube Music claim has no slskd transfer to show,
        so past the unsent bound with nothing recorded it is released, uncharged."""
        for username in ("prowlarr:idx", "ytmusic"):
            self.assertTrue(self.st.grabs.claim_grab(self.wid, username, "guid-1"))
            bound_ts = self.st.wants.get_want(self.wid).grabbed_ts + reconcile.unsent_claim_seconds(self.cfg)
            reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=bound_ts + 1)
            self._assert_released(f"R2-3: an unsent {username} claim stranded the want")
            self.assertEqual(self._peer_outcomes(), [], f"R2-3: an unsent {username} claim was charged")
        self.slskd.cancel_dir.assert_not_called()

    def test_release_of_an_older_claim_leaves_a_newer_one(self) -> None:
        """DATA-8 (R2-3): releasing a claim taken at one time never ends a newer claim of
        the same peer and folder, which a live sender may hold."""
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        newer_ts = self.st.wants.get_want(self.wid).grabbed_ts
        self.assertFalse(self.st.grabs.release_unsent_claim(self.wid, "p1", "U2/War", newer_ts - 60))
        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed", "R2-3: released a newer claim")

    def test_stale_claim_slskd_shows_was_sent(self) -> None:
        """DATA-8 (R1-E7): a stale claim whose transfer slskd shows was sent, recorded or
        not: it fails like any stale grab, charging the peer."""
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        self.slskd.download_states.return_value = {
            ("p1", norm_dir("U2/War")): {"active": 2, "errored": 0, "succeeded": 0, "total": 2}
        }
        stale_ts = self.st.wants.get_want(self.wid).grabbed_ts + self.cfg.grab_stale_seconds + 1
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=stale_ts)
        self.assertNotEqual(self._peer_outcomes(), [], "R1-E7: a sent grab's stale failure went uncharged")

    def _peer_grabs(self) -> int:
        row = self.st._conn.execute("SELECT grabs FROM peer_stats WHERE username='p1'").fetchone()
        return row[0] if row else 0

    def test_sent_claim_left_unrecorded_fails_like_any_grab(self) -> None:
        """DATA-8 (R2 NIT, R2r-3): a claim slskd shows was sent, whose process died before
        it recorded the grab, fails like any failed attempt, fast or at stale: one attempt
        spent, the peer's grab and failure counted, and its folder not sent again. A fast
        failure seen minutes after the send, while a live sender could still record it,
        keeps the claim until then."""
        unsent_after = reconcile.unsent_claim_seconds(self.cfg)
        stale_after = max(self.cfg.grab_stale_seconds, unsent_after)
        for name, transfer, ages in (
            ("fast", {"active": 0, "errored": 2, "succeeded": 0, "total": 2}, (300, unsent_after + 1)),
            ("stale", {"active": 2, "errored": 0, "succeeded": 0, "total": 2}, (stale_after + 1,)),
        ):
            with self.subTest(name):
                self.st._conn.execute("DELETE FROM attempts")
                self.st._conn.execute("DELETE FROM peer_stats")
                self.st._conn.execute("UPDATE wants SET attempts=0")
                self.st._conn.commit()
                self.slskd.enqueue.reset_mock()
                self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
                self.slskd.download_states.return_value = {("p1", norm_dir("U2/War")): transfer}
                claimed = self.st.wants.get_want(self.wid).grabbed_ts
                for age in ages:
                    reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=claimed + age)
                    if age != ages[-1]:
                        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed",
                                         "R2r-3: a dead sender's fast failure was handed back uncounted")
                w = self.st.wants.get_want(self.wid)
                self.assertEqual((w.status, w.attempts), ("wanted", 1), "R2: the failed send cost no attempt")
                self.assertEqual(self._peer_grabs(), 1, "R2: the peer's grab went uncounted")
                self.assertNotEqual(self._peer_outcomes(), [], "the peer's failure is charged")
                self.assertIn(("p1", "U2/War"), self.st.grabs.tried_candidates(self.wid), "R2: the folder is not tried")
                self.st._conn.execute("UPDATE wants SET next_attempt_ts=0")
                self.st._conn.commit()
                self._hunt()
                self.slskd.enqueue.assert_not_called()

    def test_young_sent_claim_is_left_to_its_sender(self) -> None:
        """DATA-8 (R2 NIT, R2r-3): a claim that fails fast while its sender may still
        record the grab waits for that record, then fails like any grab, counted once."""
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        self.slskd.download_states.return_value = {
            ("p1", norm_dir("U2/War")): {"active": 0, "errored": 2, "succeeded": 0, "total": 2}
        }
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=time.time())
        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed", "R2r-3: failed before its sender recorded it")
        self.st.grabs.record_grab(self.wid, "p1", "U2/War")
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=time.time())
        w = self.st.wants.get_want(self.wid)
        self.assertEqual((w.status, w.attempts), ("wanted", 1), "R2: one send counted twice")
        self.assertIn(("p1", "U2/War"), self.st.grabs.tried_candidates(self.wid))

    def test_recorded_grab_is_counted_once(self) -> None:
        """DATA-8 (R2 NIT): reconcile counts only a grab nobody recorded; one recorded
        before it failed keeps its single attempt."""
        self.assertTrue(self.st.grabs.mark_grabbed(self.wid, "p1", "U2/War"))
        self.slskd.download_states.return_value = {
            ("p1", norm_dir("U2/War")): {"active": 0, "errored": 2, "succeeded": 0, "total": 2}
        }
        now = self.st.wants.get_want(self.wid).grabbed_ts + reconcile.unsent_claim_seconds(self.cfg) + 1
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=now)
        self.assertEqual(self.st.wants.get_want(self.wid).attempts, 1, "R2: a recorded grab counted twice")

    def test_sent_claim_left_unrecorded_can_spend_the_last_attempt(self) -> None:
        """DATA-8 (R2 NIT): the grab counted for a sent claim nobody recorded is an attempt
        like any other: at the attempt cap its failure exhausts the want."""
        self.cfg = dataclasses.replace(self.cfg, max_attempts=1)
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        self.slskd.download_states.return_value = {
            ("p1", norm_dir("U2/War")): {"active": 0, "errored": 2, "succeeded": 0, "total": 2}
        }
        now = self.st.wants.get_want(self.wid).grabbed_ts + reconcile.unsent_claim_seconds(self.cfg) + 1
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=now)
        self.assertEqual(self.st.wants.get_want(self.wid).status, "exhausted", "R2: the counted grab spent no attempt")

    def test_reconcile_keeps_a_claim_slskd_is_downloading(self) -> None:
        """DATA-8 (R1-E7): a claim whose transfer slskd shows is not taken for unsent."""
        self.assertTrue(self.st.grabs.claim_grab(self.wid, "p1", "U2/War"))
        self.slskd.download_states.return_value = {
            ("p1", norm_dir("U2/War")): {"active": 1, "errored": 0, "succeeded": 0, "total": 2}
        }
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=self._half_stale())
        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed", "R1-E7: released a grab slskd is downloading")

    def test_reconcile_keeps_a_recorded_grab(self) -> None:
        """DATA-8 (R1-E7): a grab that was sent and recorded waits for the stale timeout."""
        self.assertTrue(self.st.grabs.mark_grabbed(self.wid, "p1", "U2/War"))
        reconcile.reconcile(self.cfg, self.st, self.lib, self.slskd, now=self._half_stale())
        self.assertEqual(self.st.wants.get_want(self.wid).status, "grabbed", "R1-E7: released a recorded grab")


if __name__ == "__main__":
    unittest.main()
