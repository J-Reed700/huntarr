"""An upstream client's failure that a route lets escape is answered with one status and
message per client: slskd, MusicBrainz busy, YouTube Music and Docker."""
from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.clients import mb
from music_scout.clients.slskd_client import SlskdError
from music_scout.clients.ytmusic import account as ytmusic_account
from music_scout.clients.ytmusic import search as yt_search
from music_scout.clients.ytmusic.errors import YtMusicError, YtMusicUnavailable
from music_scout.data.audit import RefusalTally
from music_scout.data.auth import Principal
from music_scout.data.state import MusicScoutState
from music_scout.infra.dockerctl import DockerError
from music_scout.infra.throttle import Throttle
from music_scout.web.context import Ctx, answer
from music_scout.web.routes import artists as artists_routes
from music_scout.web.routes import beets as beets_routes
from music_scout.web.routes import discover as discover_routes
from music_scout.web.routes import wants as wants_routes
from music_scout.web.routes import ytmusic as ytmusic_routes
from tests.library_fixture import BeetsLibrary

_FILES = [{"filename": "A/B/01.flac"}]
_MB_BUSY = {"error": "MusicBrainz is busy", "retry": True}


class UpstreamFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        lib = BeetsLibrary(Path(td.name))
        sock = lib.root / "docker.sock"
        sock.write_bytes(b"")
        self.cfg = dataclasses.replace(
            lib.cfg(docker_sock=str(sock)), slskd_url="http://slskd.test", slskd_api_key="k"
        )
        with MusicScoutState(self.cfg.state_db) as st:
            st.wants.upsert_want("request:x", "A", "B", 2000, 1, "request", cfg=self.cfg)
            self.want_id = st.wants.want_id_by_key("request:x")

    def _answer(self, route, body=None, query=None) -> tuple[int, dict]:
        user = Principal(id=1, username="op", display="op", role="admin")
        ctx = Ctx(mock.Mock(), self.cfg, "POST", "/", query or {}, body or {}, user=user,
                  throttle=Throttle(), refusals=RefusalTally())
        resp = answer(route, ctx)
        return resp.code, json.loads(resp.body)

    def _slskd_down(self):
        client = mock.patch("music_scout.clients.slskd_client.SlskdClient")
        started = client.start()
        self.addCleanup(client.stop)
        slskd = started.return_value.__enter__.return_value
        slskd.search.side_effect = slskd.enqueue.side_effect = SlskdError("down")

    def test_slskd_failures_answer_502_naming_slskd(self) -> None:
        self._slskd_down()
        cases = [
            (discover_routes.slskd_search, {"q": "some album"}),
            (discover_routes.slskd_download, {"username": "p", "dir": "A/B", "files": _FILES}),
            (wants_routes.grab, {"id": self.want_id, "username": "p", "dir": "A/B", "files": _FILES}),
        ]
        for route, body in cases:
            with self.subTest(route=route.__name__):
                self.assertEqual(self._answer(route, body), (502, {"error": "slskd: down"}))

    def test_musicbrainz_busy_answers_503_with_retry(self) -> None:
        cases = [
            (discover_routes.search, "search_page", {}, {"q": ["abc"], "kind": ["album"]}),
            (discover_routes.artist_albums, "artist_release_groups", {}, {"id": ["x"]}),
            (artists_routes.follow_by_name, "search", {"name": "A"}, {}),
        ]
        for route, call, body, query in cases:
            with self.subTest(route=route.__name__), \
                    mock.patch.object(mb, call, side_effect=mb.MBUnavailable("busy")):
                self.assertEqual(self._answer(route, body, query), (503, _MB_BUSY))

    def test_ytmusic_failures_answer_502_with_their_message(self) -> None:
        for exc in (YtMusicError("down"), YtMusicUnavailable("down")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(ytmusic_account, "probe_account", side_effect=exc):
                    self.assertEqual(self._answer(ytmusic_routes.ytmusic_test), (502, {"error": "down"}))
                with mock.patch.object(yt_search, "search_albums", side_effect=exc):
                    got = self._answer(ytmusic_routes.ytmusic_search, {"artist": "A", "album": "B"})
                    self.assertEqual(got, (502, {"error": "down"}))

    def test_docker_failures_answer_502_with_their_message(self) -> None:
        docker = mock.Mock()
        docker.exec_run.side_effect = DockerError("down")
        with mock.patch("music_scout.services.beets.ops.DockerClient", return_value=docker), \
                mock.patch.object(beets_routes.beetsops, "count_matches", side_effect=DockerError("down")):
            got = self._answer(beets_routes.preview, {"command": "list", "query": "artist:A"})
            self.assertEqual(got, (502, {"error": "down"}))
            got = self._answer(beets_routes.run, {"command": "list", "query": "artist:A", "quick": True})
            self.assertEqual(got, (502, {"error": "down"}))


if __name__ == "__main__":
    unittest.main()
