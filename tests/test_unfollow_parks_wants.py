"""Unfollowing an artist stops hunting its releases, like turning a playlist's hunt off."""
from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients import mb
from music_scout.core import config
from music_scout.data.audit import RefusalTally
from music_scout.data.state import MusicScoutState
from music_scout.infra.db import reset_schema_cache
from music_scout.infra.throttle import Throttle
from music_scout.services import pipeline, reconcile
from music_scout.web import common
from music_scout.web.context import Ctx
from music_scout.web.routes import artists as artists_routes
from music_scout.web.routes import wants as wants_routes


class UnfollowParksWantsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        state_dir = Path(self._tmp.name)
        with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir)}):
            config.clear_config_cache()
            self.cfg = dataclasses.replace(
                config.MusicScoutConfig.from_env(),
                state_db=state_dir / "music_scout.db",
                drop_window_hours=48,
            )
        self.st = MusicScoutState(self.cfg.state_db)
        spawn = mock.patch.object(common, "request_pass")
        spawn.start()
        self.addCleanup(spawn.stop)
        self.st.artists.follow_artist("mbid-band", "Band")
        self.st._conn.execute(
            "UPDATE artists SET followed_ts=?, last_check_ts=0", (int(time.time()) - 30 * 86400,)
        )
        self.st._conn.commit()
        today = time.strftime("%Y-%m-%d")
        older = time.strftime("%Y-%m-%d", time.localtime(time.time() - 10 * 86400))
        rgs = [
            {"rgid": "rg-drop", "album": "Fresh", "year": 2026, "date": today, "type": "Album", "secondary": []},
            {"rgid": "rg-old", "album": "Older", "year": 2026, "date": older, "type": "Album", "secondary": []},
            {"rgid": "rg-req", "album": "Requested", "year": 2026, "date": older, "type": "Album", "secondary": []},
        ]
        with mock.patch.object(mb, "artist_release_groups", return_value=rgs), \
             mock.patch.object(mb, "rg_track_count", return_value=10):
            stats = pipeline.watch_artists(self.cfg, self.st, None, time.time() + 60)
        self.assertEqual(stats["new_wants"], 3)
        self.st.wants.upsert_want("release:rg:rg-req", "Band", "Requested", 2026, 10, "request", resurrect=True, cfg=self.cfg)

    def tearDown(self) -> None:
        self.st.close()
        reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def _post(self, handler, body: dict) -> None:
        handler(Ctx(mock.Mock(), self.cfg, "POST", "/", {}, body, throttle=Throttle(), refusals=RefusalTally()))

    def _status(self, rgid: str) -> str:
        return self.st.wants.want_by_key(f"release:rg:{rgid}").status

    def _hunted(self, rgid: str) -> bool:
        """Whether the hunter would search for the release now, backoff aside."""
        wid = self.st.wants.want_id_by_key(f"release:rg:{rgid}")
        self.st._conn.execute("UPDATE wants SET next_attempt_ts=0 WHERE id=?", (wid,))
        self.st._conn.commit()
        return wid in {w.id for w in self.st.hunt_queue.eligible_for_hunt(1000)}

    def test_unfollow_parks_release_wants_without_another_source(self) -> None:
        """ACQ-10: unfollow parks the artist's release and drop wants, but not one the user
        also requested."""
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        self.assertFalse(self._hunted("rg-drop"), "ACQ-10: drop want kept hunting after unfollow")
        self.assertFalse(self._hunted("rg-old"), "ACQ-10: release want kept hunting after unfollow")
        self.assertTrue(self._hunted("rg-req"), "ACQ-10: parked a want the user requested")

    def test_follow_again_resumes_parked_release_wants(self) -> None:
        """ACQ-10: following the artist again resumes what unfollow parked."""
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        self._post(artists_routes.follow, {"id": "mbid-band", "name": "Band"})
        for rgid in ("rg-drop", "rg-old", "rg-req"):
            self.assertTrue(self._hunted(rgid), f"ACQ-10: {rgid} not resumed by follow")

    def test_follow_again_keeps_a_user_drop(self) -> None:
        """ACQ-10: following again resumes what unfollow parked, not what the user dropped."""
        self._post(wants_routes.drop, {"id": self.st.wants.want_id_by_key("release:rg:rg-old")})
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        self._post(artists_routes.follow, {"id": "mbid-band", "name": "Band"})
        self.assertTrue(self._hunted("rg-drop"))
        self.assertEqual(self._status("rg-old"), "skipped", "ACQ-10: follow resurrected a user drop")

    def test_failed_grab_after_unfollow_is_parked(self) -> None:
        """ACQ-10: a release grabbed when the artist was unfollowed is parked, not re-hunted,
        when that grab fails."""
        cfg = dataclasses.replace(self.cfg, grab_stale_seconds=3600, max_attempts=3)
        wid = self.st.wants.want_id_by_key("release:rg:rg-old")
        self.assertTrue(self.st.grabs.mark_grabbed(wid, "p1", "Band/Older"))
        self.st._conn.execute("UPDATE wants SET grabbed_ts=? WHERE id=?", (int(time.time()) - 7200, wid))
        self.st._conn.commit()
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        lib = mock.MagicMock()
        lib.lookup_owned.return_value.owned = False
        reconcile.reconcile(cfg, self.st, lib, None, now=time.time())
        self.assertFalse(self._hunted("rg-old"), "ACQ-10: failed grab of an unfollowed artist re-queued")

    def test_unsent_grab_leaves_a_retried_want_queued(self) -> None:
        """ACQ-10/DATA-8: undoing a grab that was never sent leaves the want as it was, even
        one the user retried after its artist was unfollowed."""
        self._post(artists_routes.unfollow, {"id": "mbid-band"})
        wid = self.st.wants.want_id_by_key("release:rg:rg-old")
        self._post(wants_routes.retry, {"id": wid})
        self.assertTrue(self.st.grabs.claim_grab(wid, "p1", "Band/Older"))
        self.assertTrue(self.st.grabs.release_grab(wid, "p1", "Band/Older"))
        self.assertTrue(self._hunted("rg-old"), "DATA-8: undoing an unsent grab parked the want")


if __name__ == "__main__":
    unittest.main()
