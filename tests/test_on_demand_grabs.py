"""On-demand grabs (YouTube Music job, browse download, manual peer grab) claim the want
before they send and never overwrite a grab already in flight (DATA-8)."""
from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients.slskd_client import SlskdClient, SlskdError
from music_scout.clients.ytmusic import (
    download as ytmusic_download,
)
from music_scout.clients.ytmusic import (
    errors as ytmusic_errors,
)
from music_scout.clients.ytmusic import (
    ytdlp,
)
from music_scout.core import config
from music_scout.data import blocklist
from music_scout.data.audit import RefusalTally
from music_scout.data.repos.peers import PeersRepo
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import is_busy, reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import hunting, reconcile
from music_scout.web import common
from music_scout.web.context import Ctx, answer
from music_scout.web.routes import discover as discover_routes
from music_scout.web.routes import wants as wants_routes


class OnDemandGrabsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        self.drop = state_dir / "yt"
        self.drop.mkdir()
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.MusicScoutConfig.from_env(),
                state_db=state_dir / "music_scout.db",
                ytmusic_drop_dir=self.drop,
                slskd_url="http://slskd.test",
                slskd_api_key="k",
            )
        self.st = MusicScoutState(self.cfg.state_db)
        self.st.wants.upsert_want("request:u2-war", "U2", "War", 1983, 2, "request", cfg=self.cfg)
        self.wid = self.st.wants.want_id_by_key("request:u2-war")
        avail = mock.patch.object(ytdlp, "ytdlp_available", return_value=True)
        avail.start()
        self.addCleanup(avail.stop)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _landed(self) -> mock.Mock:
        return mock.Mock(dir_path=str(self.drop / "U2 - War"), track_count=2, format_note="opus")

    def _yt_grab(self, download) -> int:
        with mock.patch.object(ytmusic_download, "download_album", side_effect=download) as dl:
            rc = hunting.ytmusic_grab_wants(self.cfg, [self.wid], playlist_id="pl-yt")
        self.download_calls = dl.call_count
        return rc

    def _post(self, handler, body: dict) -> tuple[int, dict]:
        resp = answer(handler, Ctx(mock.Mock(), self.cfg, "POST", "/", {}, body, throttle=Throttle(), refusals=RefusalTally()))
        return resp.code, json.loads(resp.body)

    def test_yt_grab_holds_off_the_hunter_during_its_download(self) -> None:
        """DATA-8 (R1-E8): the hunter cannot grab a want while a YouTube Music job downloads it."""
        hunter_claims: list[bool] = []

        def download(*_a, **_k):
            with MusicScoutState(self.cfg.state_db) as hunter:
                hunter_claims.append(hunter.grabs.claim_hunted(self.wid, "p1", "U2/War"))
            return self._landed()

        self.assertEqual(self._yt_grab(download), 0)
        self.assertEqual(hunter_claims, [False], "R1-E8: the hunter grabbed a want being downloaded")
        w = self.st.wants.get_want(self.wid)
        self.assertEqual((w.status, w.grabbed_username, w.attempts), ("grabbed", "ytmusic", 1))
        self.assertTrue(w.grabbed_dir.endswith("U2 - War"), "R1-E8: the landed folder was not recorded")

    def test_yt_grab_refuses_a_want_already_grabbed(self) -> None:
        """DATA-8 (R1-E8): a YouTube Music job leaves a grab in flight alone."""
        self.assertTrue(self.st.grabs.mark_grabbed(self.wid, "p1", "U2/War"))
        self.assertEqual(self._yt_grab(lambda *_a, **_k: self._landed()), 1)
        self.assertEqual(self.download_calls, 0, "R1-E8: downloaded a want already grabbed")
        self.assertEqual(self.st.wants.get_want(self.wid).grabbed_username, "p1", "R1-E8: overwrote a grab in flight")

    def test_yt_grab_failure_hands_the_want_back(self) -> None:
        """DATA-8 (R1-E8): a failed or interrupted download releases the claim to the want's
        earlier status."""
        self.st.want_status.set_status(self.wid, "done", "", from_statuses=("wanted",))
        self.assertEqual(self._yt_grab(ytmusic_errors.YtMusicError("no stream")), 1)
        self.assertEqual(self.st.wants.get_want(self.wid).status, "done", "R1-E8: a failed download kept the claim")
        with self.assertRaises(KeyboardInterrupt):
            self._yt_grab(KeyboardInterrupt)
        w = self.st.wants.get_want(self.wid)
        self.assertEqual((w.status, w.grabbed_username), ("done", None), "R1-E8: an interrupted download kept the claim")

    def test_browse_download_refuses_a_want_already_grabbed(self) -> None:
        """DATA-8 (R1-E8, R1-E15): a browse download of a folder already being grabbed is
        refused before anything is sent, saying how to proceed."""
        key = "browse:p1:War"
        self.st.wants.upsert_want(key, "p1", "War", 0, 2, "browse", cfg=self.cfg)
        self.assertTrue(self.st.grabs.mark_grabbed(self.st.wants.want_id_by_key(key), "p1", "U2/War"))
        body = {"username": "p1", "dir": "U2/War", "label": "p1", "files": [{"filename": "U2/War/01.flac"}]}
        with mock.patch("music_scout.clients.slskd_client.SlskdClient") as client:
            code, out = self._post(discover_routes.slskd_download, body)
        self.assertEqual(code, 409, "R1-E8: a browse download overwrote a grab in flight")
        self.assertIn("Retry", out["error"])
        client.return_value.__enter__.return_value.enqueue.assert_not_called()
        self.assertEqual(self.st.wants.want_by_key(key).grabbed_username, "p1")

    def test_browse_download_holds_off_the_hunter_during_its_enqueue(self) -> None:
        """DATA-8 (R2-3): a browse download claims its want before it enqueues, so the
        hunter cannot grab the album meanwhile."""
        key = "browse:p1:War"
        self.st.wants.upsert_want(key, "p1", "War", 0, 2, "browse", cfg=self.cfg)
        wid = self.st.wants.want_id_by_key(key)
        hunter_claims: list[bool] = []

        def enqueue(*_a, **_k):
            with MusicScoutState(self.cfg.state_db) as hunter:
                hunter_claims.append(hunter.grabs.claim_hunted(wid, "p2", "Other/War"))

        body = {"username": "p1", "dir": "U2/War", "label": "p1", "files": [{"filename": "U2/War/01.flac"}]}
        with mock.patch("music_scout.clients.slskd_client.SlskdClient") as client:
            client.return_value.__enter__.return_value.enqueue.side_effect = enqueue
            code, _ = self._post(discover_routes.slskd_download, body)
        self.assertEqual(code, 200)
        self.assertEqual(hunter_claims, [False], "R2-3: the hunter grabbed a want a browse download was sending")
        self.assertEqual(self.st.wants.get_want(wid).grabbed_username, "p1")

    def test_browse_download_failure_hands_the_want_back(self) -> None:
        """DATA-8 (R1-E8): a browse download slskd refuses releases its claim."""
        key = "browse:p1:War"
        self.st.wants.upsert_want(key, "p1", "War", 0, 2, "browse", cfg=self.cfg)
        self.st.want_status.set_status(self.st.wants.want_id_by_key(key), "skipped", "dropped via ui", from_statuses=("wanted",))
        body = {"username": "p1", "dir": "U2/War", "label": "p1", "files": [{"filename": "U2/War/01.flac"}]}
        with mock.patch("music_scout.clients.slskd_client.SlskdClient") as client:
            client.return_value.__enter__.return_value.enqueue.side_effect = SlskdError("down")
            code, _ = self._post(discover_routes.slskd_download, body)
        self.assertEqual(code, 502)
        w = self.st.wants.want_by_key(key)
        self.assertEqual((w.status, w.grabbed_username), ("skipped", None), "R1-E8: a refused browse download kept the claim")

    def test_browse_download_tracks_a_new_folder(self) -> None:
        """DATA-8 (R1-E8): a browse download of a new folder is tracked as a sent grab."""
        body = {"username": "p1", "dir": "U2/War", "label": "U2", "files": [{"filename": "U2/War/01.flac"}]}
        with mock.patch("music_scout.clients.slskd_client.SlskdClient"):
            code, _ = self._post(discover_routes.slskd_download, body)
        self.assertEqual(code, 200)
        w = self.st.wants.want_by_key("browse:p1:War")
        self.assertEqual((w.status, w.grabbed_username, w.grabbed_dir, w.attempts), ("grabbed", "p1", "U2/War", 1))

    def test_browse_download_of_a_blocked_artist_sent_is_not_answered_retry(self) -> None:
        """A browse download for a blocked artist is untracked, so nothing stops a retry
        from enqueueing it again: a busy DB on the peer count after a send that succeeded
        must not answer the retryable 503, and a retry must not re-send."""
        blocklist.add_entries(["Blocked Band"], self.cfg)
        self.addCleanup(blocklist.invalidate)
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        body = {"username": "p1", "dir": "BB/LP", "label": "Blocked Band", "files": [{"filename": "BB/LP/01.flac"}]}
        with (
            mock.patch("music_scout.clients.slskd_client.SlskdClient") as client,
            mock.patch.object(PeersRepo, "record_peer_grab", side_effect=busy),
        ):
            try:
                code, _ = self._post(discover_routes.slskd_download, body)
            except sqlite3.OperationalError as exc:
                code = 503 if is_busy(exc) else 500  # what the server answers
        self.assertIsNone(self.st.wants.want_by_key("browse:p1:LP"))
        self.assertEqual(client.return_value.__enter__.return_value.enqueue.call_count, 1)
        self.assertEqual(code, 200, "a sent download was answered with a retry that re-sends it")

    def test_manual_grab_of_a_grabbed_want_says_how_to_proceed(self) -> None:
        """DATA-8 (R1-E15): /api/grab refuses an already-grabbed want with what to do next."""
        self.assertTrue(self.st.grabs.mark_grabbed(self.wid, "p1", "U2/War"))
        body = {"id": self.wid, "username": "p2", "dir": "U2/War", "files": [{"filename": "U2/War/01.flac"}]}
        code, out = self._post(wants_routes.grab, body)
        self.assertEqual(code, 409)
        self.assertIn("already grabbed from p1", out["error"], "R1-E15: the 409 does not say who holds the grab")
        self.assertIn("Retry", out["error"], "R1-E15: the 409 does not say how to proceed")


    # --- R2-6: an on-demand grab of a dropped or exhausted want hunts it afresh ----------

    def _spent(self, wid: int, status: str, note: str) -> None:
        """A want the hunt has given up on: attempts and misses spent."""
        self.st._conn.execute(
            "UPDATE wants SET status=?, note=?, attempts=?, search_misses=7, window_misses=2 WHERE id=?",
            (status, note, self.cfg.max_attempts, wid),
        )
        self.st._conn.commit()

    def _assert_afresh(self, wid: int, msg: str) -> None:
        w = self.st.wants.get_want(wid)
        self.assertEqual(
            (w.status, w.note, w.attempts, w.search_misses, w.window_misses),
            ("grabbed", "re-requested", 1, 0, 0),
            msg,
        )

    def test_browse_download_of_a_dropped_want_hunts_it_afresh(self) -> None:
        """DATA-8 (R2-6): downloading a dropped browse folder again is a new request: the
        drop note and spent attempts go. Its failure closes it with a note to download it
        again, since a Discover download is never hunted."""
        key = "browse:p1:War"
        self.st.wants.upsert_want(key, "p1", "War", 0, 2, "browse", cfg=self.cfg)
        wid = self.st.wants.want_id_by_key(key)
        self._spent(wid, "skipped", "dropped via ui")
        body = {"username": "p1", "dir": "U2/War", "label": "p1", "files": [{"filename": "U2/War/01.flac"}]}
        with mock.patch("music_scout.clients.slskd_client.SlskdClient"):
            code, _ = self._post(discover_routes.slskd_download, body)
        self.assertEqual(code, 200)
        self._assert_afresh(wid, "R2-6: the browse download kept the dropped want's hunt state")
        lib = mock.MagicMock()
        lib.lookup_owned.return_value.owned = False
        slskd = mock.MagicMock(spec=SlskdClient)
        failed = {"total": 1, "succeeded": 0, "errored": 1, "active": 0, "state": "failed"}
        slskd.download_states.return_value = {("p1", "U2/War"): failed}
        reconcile.reconcile(self.cfg, self.st, lib, slskd, now=time.time() + 60)
        want = self.st.wants.get_want(wid)
        self.assertEqual(want.status, "exhausted", "a failed Discover download went back to the hunt")
        self.assertIn("download it again from Discover", want.note)

    def test_yt_grab_of_an_exhausted_want_hunts_it_afresh(self) -> None:
        """DATA-8 (R2-6): a YouTube Music grab of an exhausted want forgets its spent hunt."""
        self._spent(self.wid, "exhausted", "3 attempts, never landed")
        self.assertEqual(self._yt_grab(lambda *_a, **_k: self._landed()), 0)
        self._assert_afresh(self.wid, "R2-6: the YouTube Music grab kept the exhausted want's hunt state")

    def test_manual_grab_of_a_skipped_want_hunts_it_afresh(self) -> None:
        """DATA-8 (R2-6): a manual peer grab of a dropped want forgets its spent hunt."""
        self._spent(self.wid, "skipped", "dropped via ui")
        body = {"id": self.wid, "username": "p2", "dir": "U2/War", "files": [{"filename": "U2/War/01.flac"}]}
        with mock.patch("music_scout.clients.slskd_client.SlskdClient"):
            code, _ = self._post(wants_routes.grab, body)
        self.assertEqual(code, 200)
        self._assert_afresh(self.wid, "R2-6: the manual grab kept the dropped want's hunt state")

    def test_on_demand_grab_of_a_wanted_want_keeps_its_hunt(self) -> None:
        """DATA-8 (R2-6): grabbing a want still hunted is one more attempt, not a reset."""
        self.st._conn.execute("UPDATE wants SET attempts=1, search_misses=2 WHERE id=?", (self.wid,))
        self.st._conn.commit()
        self.assertEqual(self._yt_grab(lambda *_a, **_k: self._landed()), 0)
        w = self.st.wants.get_want(self.wid)
        self.assertEqual((w.attempts, w.search_misses, w.note), (2, 2, ""))

    def _manual_grab(self, wid: int, *, send=None) -> int:
        """The UI's grab of one folder for want ``wid``; ``send`` is what slskd does while
        it enqueues the folder (an exception refuses it)."""
        body = {"id": wid, "username": "p2", "dir": "U2/War", "files": [{"filename": "U2/War/01.flac"}]}
        with mock.patch("music_scout.clients.slskd_client.SlskdClient") as client:
            client.return_value.__enter__.return_value.enqueue.side_effect = send
            return self._post(wants_routes.grab, body)[0]

    def _idle_dropped_want(self, key: str) -> int:
        """A want no source wants, dropped by the user."""
        self.st.wants.upsert_want(key, "C", key, 2000, 2, "release:C", source_ref="mbid-unfollowed", cfg=self.cfg)
        wid = self.st.wants.want_id_by_key(key)
        self.st.want_status.set_status(wid, "skipped", "dropped via ui", from_statuses=("wanted",))
        return wid

    def test_refused_on_demand_grab_leaves_the_want_as_it_was(self) -> None:
        """DATA-8 (R2r-4): an on-demand grab slskd refuses asks for nothing: an exhausted
        want keeps its reason and its spent hunt."""
        self._spent(self.wid, "exhausted", "3 attempts, never landed")
        self.assertEqual(self._manual_grab(self.wid, send=SlskdError("refused")), 502)
        w = self.st.wants.get_want(self.wid)
        self.assertEqual(
            (w.status, w.note, w.attempts, w.search_misses, w.window_misses),
            ("exhausted", "3 attempts, never landed", self.cfg.max_attempts, 7, 2),
            "R2r-4: a refused grab re-requested the want",
        )

    def test_refused_on_demand_grab_leaves_a_removal_park_to_its_job(self) -> None:
        """DATA-8 (R2r-4): a want a removal job parked, grabbed on demand and refused,
        is still the job's to hand back when the removal fails."""
        self.st.want_status.park_wants(["U2"], [], "removal job 7")
        self.assertEqual(self._manual_grab(self.wid, send=SlskdError("refused")), 502)
        self.assertEqual(self.st.want_status.restore_parked("removal job 7"), 1, "R2r-4: the refused grab took the park from its job")
        self.assertEqual(self.st.wants.get_want(self.wid).status, "wanted")

    def test_failed_on_demand_grab_of_an_idle_want_is_hunted(self) -> None:
        """DATA-8 (R2r-4): a want no source wants, dropped and then grabbed on demand,
        is the user's own like a Retry's: when the grab fails, it is hunted."""
        wid = self._idle_dropped_want("rg:idle")
        self.assertEqual(self._manual_grab(wid), 200)
        lib = mock.MagicMock()
        lib.lookup_owned.return_value.owned = False
        slskd = mock.MagicMock(spec=SlskdClient)
        failed = {"total": 1, "succeeded": 0, "errored": 1, "active": 0, "state": "failed"}
        slskd.download_states.return_value = {("p2", "U2/War"): failed}
        reconcile.reconcile(self.cfg, self.st, lib, slskd, now=time.time() + 60)
        self.st._conn.execute("UPDATE wants SET next_attempt_ts=0 WHERE id=?", (wid,))
        self.st._conn.commit()
        self.assertEqual(self.st.wants.get_want(wid).status, "wanted")
        self.assertIn(wid, {w.id for w in self.st.hunt_queue.eligible_for_hunt(100)}, "R2r-4: the re-requested want is not hunted")

    def test_a_want_changed_during_its_on_demand_send_is_not_re_requested(self) -> None:
        """DATA-8 (R3-2, K6): a want the user drops or retries while its on-demand grab is
        sent is no longer under that claim; the completed send leaves the user's choice
        alone and does not make a dropped want the user's own."""
        for action, handler, note in (
            ("drop", wants_routes.drop, "dropped via ui"),
            ("retry", wants_routes.retry, "retry forced via ui"),
        ):
            with self.subTest(action), mock.patch.object(common, "request_pass"):
                wid = self._idle_dropped_want(f"rg:{action}")

                def user_acts(*_args, handler=handler, wid=wid) -> None:
                    self.assertEqual(self._post(handler, {"id": wid})[0], 200)

                self.assertEqual(self._manual_grab(wid, send=user_acts), 200)
                self.assertEqual(self.st.wants.get_want(wid).note, note, "R3-2/K6: the send re-requested a want the user changed")
                if action == "drop":
                    linked = self.st._conn.execute(
                        "SELECT kind FROM want_sources WHERE want_id=?", (wid,)
                    ).fetchall()
                    self.assertNotIn("manual", [row[0] for row in linked], "R3-2/K6: a dropped want became the user's own")


if __name__ == "__main__":
    unittest.main()
