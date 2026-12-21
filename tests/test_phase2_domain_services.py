"""Tests for Wave B Track B2 L4 domain services and thin L5 routes."""
from __future__ import annotations

import ast
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.core.domain import library_want_key, request_key
from music_scout.core.ports import OwnedResult
from music_scout.data.state import MusicScoutState
from music_scout.services import (
    artist_service,
    backup_service,
    discover_service,
    spotify_service,
    ytmusic_service,
)
from tests.support.configs import make_cfg

PKG_ROOT = Path(__file__).resolve().parent.parent / "music_scout"
THIN_ROUTES = ("spotify", "wants", "artists", "discover", "automation", "ytmusic")
FORBIDDEN_IN_ROUTES = frozenset(
    {"libquery", "db", "dockerctl", "mutagen", "sqlite3", "BeetsLibrary"}
)
FORBIDDEN_IN_ROUTES_FULL = frozenset({
    "music_scout.data.library.libquery",
    "music_scout.infra.db",
    "music_scout.infra.dockerctl",
})
FORBIDDEN_L5_TARGETS = (
    "music_scout.services.pipeline",
    "music_scout.scheduler",
    "music_scout.cli",
    "music_scout.web",
)


class RouteAndServiceArchitectureTests(unittest.TestCase):
    def test_thinned_routes_have_no_forbidden_data_imports(self) -> None:
        for name in THIN_ROUTES:
            path = PKG_ROOT / "web" / "routes" / f"{name}.py"
            tree = ast.parse(
                path.read_text(encoding="utf-8"),
                filename=str(path),
                feature_version=(3, 11),
            )
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(
                            top, FORBIDDEN_IN_ROUTES, f"{name}.py imports {alias.name}"
                        )
                        self.assertNotIn(
                            alias.name,
                            FORBIDDEN_IN_ROUTES_FULL,
                            f"{name}.py imports {alias.name}",
                        )
                        self.assertFalse(
                            alias.name.startswith("music_scout.data.library.libquery."),
                            f"{name}.py imports {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertNotIn(mod, FORBIDDEN_IN_ROUTES_FULL, f"{name}.py imports from {mod}")
                    self.assertFalse(
                        mod.startswith("music_scout.data.library.libquery."),
                        f"{name}.py imports from {mod}",
                    )
                    for bad in FORBIDDEN_IN_ROUTES:
                        self.assertNotEqual(mod, bad, f"{name}.py imports from {mod}")
                    for alias in node.names:
                        self.assertNotIn(
                            alias.name,
                            FORBIDDEN_IN_ROUTES,
                            f"{name}.py imports {alias.name} from {mod}",
                        )

    def test_l4_services_never_import_l5_or_break_311_syntax(self) -> None:
        for svc in (
            "spotify_service",
            "artist_service",
            "discover_service",
            "backup_service",
            "ytmusic_service",
        ):
            path = PKG_ROOT / "services" / f"{svc}.py"
            tree = ast.parse(
                path.read_text(encoding="utf-8"),
                filename=str(path),
                feature_version=(3, 11),
            )
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    mods = [node.module or ""]
                for m in mods:
                    for bad in FORBIDDEN_L5_TARGETS:
                        self.assertFalse(
                            m == bad or m.startswith(bad + "."),
                            f"{svc}.py imports L5 module {m}",
                        )


class DomainServicesBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = make_cfg(
            state_dir=self.root,
            state_db=self.root / "music_scout.db",
            music_root=self.root / "music",
            slskd_url="http://slskd:5030",
            slskd_api_key="key",
            spotify_client_id="cid",
            spotify_client_secret="csec",
            navidrome_url="http://nd:4533",
            navidrome_user="admin",
            navidrome_pass="pw",
            sync_playlists=True,
            ytmusic_drop_dir=self.root / "ytdrop",
        )
        (self.root / "music").mkdir()
        (self.root / "ytdrop").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_spotify_service_toggle_request_and_resolve(self) -> None:
        with MusicScoutState(self.cfg.state_db) as st, st.transaction():
            st.spotify.upsert_playlist("pl1", "Mix 1", 2)
            st.spotify.sp_upsert_track("t1", "Song 1", "Artist 1", "Alb 1", "a1", 2024, 180)
            st.spotify.sp_link_track("pl1", "t1", 0, 1)
            st.spotify.sp_playlist_done("pl1", gen=1, track_count=1)

        self.assertIsNone(
            spotify_service.toggle_playlist_and_sync(self.cfg, "missing", "hunt", True)
        )
        with mock.patch("music_scout.services.playlist_sync.start_mirror_playlist", return_value=True) as mock_m:
            res = spotify_service.toggle_playlist_and_sync(self.cfg, "pl1", "mirror", True)
        self.assertIsNotNone(res)
        self.assertTrue(res["mirror_started"])
        self.assertFalse(res["request_pass"])
        mock_m.assert_called_once_with(self.cfg, "pl1")

        fake_lib = mock.MagicMock()
        fake_lib.lookup_owned.return_value = OwnedResult(
            owned=False, item_count=0, album_id=None, coverage=0.0, expected=0
        )
        with mock.patch("music_scout.data.library.library.open_library", return_value=fake_lib):
            req_res = spotify_service.request_spotify_items(
                self.cfg,
                [{"artist": "Artist 2", "album": "Album 2", "album_id": "alb2", "year": 2024}],
                source_raw="liked",
            )
        self.assertEqual(req_res["added"], 1)

        from music_scout.services.spsync import SyncStart

        fake_resolved = mock.MagicMock(
            album=None, artist=None, kind="playlist", detail="ok", playlist_id="pl9"
        )
        with (
            mock.patch.object(
                type(self.cfg),
                "spotify_configured",
                new_callable=mock.PropertyMock,
                return_value=True,
            ),
            mock.patch("music_scout.services.link_resolver.resolve", return_value=fake_resolved),
            mock.patch("music_scout.services.spsync.start_ui_sync", return_value=(SyncStart.STARTED, 0)),
        ):
            rres = spotify_service.resolve_and_sync_url(
                self.cfg, "https://open.spotify.com/playlist/pl9"
            )
        self.assertEqual(rres["playlist_id"], "pl9")
        self.assertTrue(rres["sync_started"])

    def test_artist_service_canon_refresh_and_ownership(self) -> None:
        fake_lib = mock.MagicMock()
        fake_lib.lookup_owned.return_value = OwnedResult(
            owned=True, item_count=10, album_id=42, coverage=1.0, expected=10
        )
        with MusicScoutState(self.cfg.state_db) as st, st.transaction():
            st.wants.upsert_want(request_key("rg-1"), "Artist A", "Canon Alb", 2020, 10, "ui", cfg=self.cfg)

        with (
            mock.patch("music_scout.clients.mb.search", return_value=[{"id": "mbid-1", "name": "Artist A"}]),
            mock.patch("music_scout.clients.mb.artist_release_groups", return_value=[{"id": "rg-1", "title": "Canon Alb"}]),
            mock.patch(
                "music_scout.clients.listenbrainz.canon_scores_checked",
                return_value=([{"rgid": "rg-1", "name": "Canon Alb", "year": 2020, "score": 95.0}], True),
            ),
        ):
            out = artist_service.canon(self.cfg, name="Artist A", allow_refresh=True, lib=fake_lib)

        self.assertEqual(out["mbid"], "mbid-1")
        self.assertEqual(out["owned"], 1)
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["canon"][0]["album_id"], 42)
        self.assertIsNotNone(out["canon"][0]["want"])

    def test_discover_service_slskd_download_and_conflict(self) -> None:
        slskd_cm = mock.MagicMock()
        slskd_cm.__enter__.return_value = slskd_cm
        files = [{"filename": "01.flac", "size": 1234}]
        with mock.patch("music_scout.clients.slskd_client.SlskdClient", return_value=slskd_cm):
            res = discover_service.slskd_download(
                self.cfg, username="peer1", dir_="/music/Alb", label="Artist", files=files
            )
            self.assertEqual(res, {"queued": 1})
            slskd_cm.enqueue.assert_called_once_with("peer1", files)

            with self.assertRaises(discover_service.DiscoverConflictError):
                discover_service.slskd_download(
                    self.cfg, username="peer1", dir_="/music/Alb", label="Artist", files=files
                )

    def test_backup_service_cooldown_listing_and_candidates(self) -> None:
        backup_service._LAST_BACKUP_MONO = 0.0
        with MusicScoutState(self.cfg.state_db):
            pass
        name = backup_service.create_music_scout_backup(self.cfg)
        self.assertTrue(name.startswith("music_scout.db."))
        with self.assertRaises(backup_service.BackupCooldownError):
            backup_service.create_music_scout_backup(self.cfg)

        listing = backup_service.list_backups(self.cfg)
        self.assertEqual(len(listing["music_scout"]), 1)
        self.assertGreater(listing["state_db_size"], 0)

        with (
            mock.patch("music_scout.services.seeding.lossy_rows", side_effect=sqlite3.OperationalError("down")),
            mock.patch("music_scout.services.seeding.gap_rows", return_value=[(1,)]),
        ):
            upg, gap = backup_service.candidate_counts(
                self.cfg, need_upgrade=True, need_gapfill=True
            )
        self.assertIsNone(upg)
        self.assertEqual(gap, 1)

    def test_ytmusic_service_validates_and_enqueues(self) -> None:
        upg_key = library_want_key("upgrade", self.cfg.library_backend, 77)
        with MusicScoutState(self.cfg.state_db) as st, st.transaction():
            st.wants.upsert_want("k_lossy", "Art", "Alb", 2022, 10, "ui", cfg=self.cfg)
            st.wants.upsert_want(upg_key, "Art", "Upg", 2022, 10, "upgrade", cfg=self.cfg)
            w_ok = st.wants.want_by_key("k_lossy").id
            w_upg = st.wants.want_by_key(upg_key).id

        with mock.patch("music_scout.clients.ytmusic.ytdlp.ytdlp_available", return_value=False):
            with self.assertRaises(ytmusic_service.YTMusicPreconditionError) as ctx:
                ytmusic_service.ytmusic_grab(self.cfg, ids=[w_ok])
            self.assertEqual(ctx.exception.status, 503)

        with mock.patch("music_scout.clients.ytmusic.ytdlp.ytdlp_available", return_value=True):
            with self.assertRaises(ytmusic_service.YTMusicValidationError):
                ytmusic_service.ytmusic_grab(self.cfg, ids=[w_upg])

            fake_jobs = mock.MagicMock()
            fake_jobs.start_local.return_value = {"ok": True, "job": {"id": 9}}
            res, status = ytmusic_service.ytmusic_grab(
                self.cfg,
                ids=[w_ok, w_upg],
                jobs_runner=fake_jobs,
            )
        self.assertEqual(status, 200)
        self.assertEqual(res["queued"], 1)
        self.assertEqual(res["skipped_upgrades"], 1)
        fake_jobs.start_local.assert_called_once()

    def test_spotify_service_registers_post_sync_hook_without_pipeline(self) -> None:
        import importlib

        from music_scout.services import spsync

        spsync.register_playlist_synced_hook(None)
        self.assertIsNone(spsync._PLAYLIST_SYNCED_HOOK)
        importlib.reload(spotify_service)
        self.assertIs(spsync._PLAYLIST_SYNCED_HOOK, spotify_service.mirror_after_playlist_sync)

    def test_artist_service_canon_never_holds_state_across_network_io(self) -> None:
        open_states = 0
        observed_during_network: list[int] = []
        orig_state = artist_service.MusicScoutState

        class _TrackedState:
            def __init__(self, path):
                self._inner = orig_state(path)

            def __enter__(self):
                nonlocal open_states
                open_states += 1
                return self._inner.__enter__()

            def __exit__(self, *exc):
                nonlocal open_states
                open_states -= 1
                return self._inner.__exit__(*exc)

        def _mb_search(*_a, **_kw):
            observed_during_network.append(open_states)
            return [{"id": "mbid-io", "name": "IO Artist"}]

        def _mb_rgs(*_a, **_kw):
            observed_during_network.append(open_states)
            return [{"id": "rg-io", "title": "IO Album"}]

        def _lb_scores(*_a, **_kw):
            observed_during_network.append(open_states)
            return ([{"rgid": "rg-io", "name": "IO Album", "year": 2024, "score": 88.0}], True)

        fake_lib = mock.MagicMock()
        fake_lib.lookup_owned.return_value = OwnedResult(
            owned=False, item_count=0, album_id=None, coverage=0.0, expected=0
        )
        with (
            mock.patch.object(artist_service, "MusicScoutState", _TrackedState),
            mock.patch("music_scout.clients.mb.search", side_effect=_mb_search),
            mock.patch("music_scout.clients.mb.artist_release_groups", side_effect=_mb_rgs),
            mock.patch("music_scout.clients.listenbrainz.canon_scores_checked", side_effect=_lb_scores),
        ):
            out = artist_service.canon(self.cfg, name="IO Artist", allow_refresh=True, lib=fake_lib)

        self.assertEqual(out["mbid"], "mbid-io")
        self.assertEqual(out["total"], 1)
        self.assertEqual(observed_during_network, [0, 0, 0])

    def test_artist_service_canon_cache_hit_mb_get_and_skip_pre_network_open(self) -> None:
        fake_lib = mock.MagicMock()
        fake_lib.lookup_owned.return_value = OwnedResult(
            owned=True, item_count=9, album_id=101, coverage=1.0, expected=9
        )
        # 1) Non-stale cache hit skips all MusicBrainz / ListenBrainz network calls.
        with MusicScoutState(self.cfg.state_db) as st, st.transaction():
            st.artists.upsert_canon(
                "rg-cached", "mbid-cached", "Cached Artist", "Cached Album", 2021, 91.5, ""
            )
            st.wants.upsert_want(
                request_key("rg-cached"), "Cached Artist", "Cached Album", 2021, 9, "ui", cfg=self.cfg
            )
        with (
            mock.patch("music_scout.clients.mb.search", side_effect=AssertionError("unexpected mb.search")),
            mock.patch("music_scout.clients.mb.mb_get", side_effect=AssertionError("unexpected mb.mb_get")),
            mock.patch(
                "music_scout.clients.mb.artist_release_groups",
                side_effect=AssertionError("unexpected release_groups"),
            ),
            mock.patch(
                "music_scout.clients.listenbrainz.canon_scores_checked",
                side_effect=AssertionError("unexpected canon_scores"),
            ),
        ):
            cached = artist_service.canon(
                self.cfg, mbid="mbid-cached", allow_refresh=False, lib=fake_lib
            )
        self.assertEqual(cached["mbid"], "mbid-cached")
        self.assertEqual(cached["owned"], 1)
        self.assertEqual(cached["total"], 1)
        self.assertIsNotNone(cached["canon"][0]["want"])
        fake_lib.lookup_owned.assert_called_with(
            "Cached Artist", "Cached Album", rgid="rg-cached", min_coverage=self.cfg.owned_coverage
        )

        # 2) mbid provided with empty name fetches artist name via mb.mb_get.
        fake_lib.reset_mock()
        with (
            mock.patch("music_scout.clients.mb.mb_get", return_value={"name": "Fetched Artist"}) as m_get,
            mock.patch(
                "music_scout.clients.mb.artist_release_groups",
                return_value=[{"id": "rg-fetched", "title": "Fetched Album"}],
            ),
            mock.patch(
                "music_scout.clients.listenbrainz.canon_scores_checked",
                return_value=(
                    [{"rgid": "rg-fetched", "name": "Fetched Album", "year": 2023, "score": 82.0}],
                    True,
                ),
            ),
        ):
            fetched = artist_service.canon(
                self.cfg, mbid="mbid-noname", name="", allow_refresh=True, lib=fake_lib
            )
        m_get.assert_called_once_with("/artist/mbid-noname", {}, cfg=self.cfg)
        self.assertEqual(fetched["total"], 1)
        fake_lib.lookup_owned.assert_called_with(
            "Fetched Artist",
            "Fetched Album",
            rgid="rg-fetched",
            min_coverage=self.cfg.owned_coverage,
        )

        # 3) name + allow_refresh=True skips the redundant pre-network state open (1 open total).
        with (
            mock.patch.object(artist_service, "MusicScoutState", wraps=MusicScoutState) as m_state,
            mock.patch(
                "music_scout.clients.mb.artist_release_groups",
                return_value=[{"id": "rg-fast", "title": "Fast Album"}],
            ),
            mock.patch(
                "music_scout.clients.listenbrainz.canon_scores_checked",
                return_value=(
                    [{"rgid": "rg-fast", "name": "Fast Album", "year": 2024, "score": 77.0}],
                    True,
                ),
            ),
        ):
            fast = artist_service.canon(
                self.cfg, name="Fast Artist", mbid="mbid-fast", allow_refresh=True, lib=fake_lib
            )
        self.assertEqual(fast["total"], 1)
        self.assertEqual(m_state.call_count, 1)

        # 4) Defensive: None id in search hit does not stringify to "None".
        with mock.patch("music_scout.clients.mb.search", return_value=[{"id": None, "name": "Ghost"}]):
            miss = artist_service.canon(self.cfg, name="Ghost", lib=fake_lib)
        self.assertEqual(miss, {"canon": [], "note": "no MusicBrainz artist match"})

    def test_library_catalogue_avoids_redundant_state_opens(self) -> None:
        from music_scout.data import blocklist
        from music_scout.data.library import catalogue as library_catalogue

        with (
            mock.patch.object(library_catalogue, "MusicScoutState", wraps=MusicScoutState) as m_state,
            mock.patch("music_scout.data.library.libquery.facade.albums", return_value={"albums": [], "total": 0}),
        ):
            library_catalogue.albums(self.cfg)
            self.assertEqual(m_state.call_count, 0)

        with (
            mock.patch.object(library_catalogue, "MusicScoutState", wraps=MusicScoutState) as m_state,
            mock.patch(
                "music_scout.data.library.libquery.facade.artist",
                return_value={"name": "Art", "albums": [{"id": 1, "rgid": ""}]},
            ),
        ):
            res = library_catalogue.artist(self.cfg, "Art")
            self.assertIsNotNone(res)
            self.assertEqual(m_state.call_count, 1)

        # artists() with empty result skips opening MusicScoutState and blocklist lookup.
        with (
            mock.patch.object(library_catalogue, "MusicScoutState", wraps=MusicScoutState) as m_state,
            mock.patch.object(blocklist, "blocked_set", wraps=blocklist.blocked_set) as m_blk,
            mock.patch("music_scout.data.library.libquery.facade.artists", return_value={"artists": [], "total": 0}),
        ):
            empty_res = library_catalogue.artists(self.cfg, offset=0, limit=50, sort="name")
            self.assertEqual(empty_res["artists"], [])
            self.assertEqual(m_state.call_count, 0)
            self.assertEqual(m_blk.call_count, 0)

        # artists(filt="followed") reuses the single state + blocklist snapshot (1 open, not 2).
        with MusicScoutState(self.cfg.state_db) as st:
            st.artists.follow_artist("mbid-f1", "Followed Art")
        with (
            mock.patch.object(library_catalogue, "MusicScoutState", wraps=MusicScoutState) as m_state,
            mock.patch.object(blocklist, "snapshot", wraps=blocklist.snapshot) as m_snap,
            mock.patch.object(blocklist, "blocked_set", wraps=blocklist.blocked_set) as m_blk,
            mock.patch(
                "music_scout.data.library.libquery.facade.artist_names",
                return_value={"artists": [{"name": "Followed Art"}, {"name": "Other Art"}]},
            ),
            mock.patch(
                "music_scout.data.library.libquery.facade.artists",
                return_value={"artists": [{"name": "Followed Art"}], "total": 1},
            ),
        ):
            followed_res = library_catalogue.artists(
                self.cfg, offset=0, limit=50, sort="name", filt="followed"
            )
            self.assertEqual(m_state.call_count, 1)
            self.assertEqual(m_snap.call_count, 1)
            self.assertEqual(m_blk.call_count, 0)
            self.assertEqual(len(followed_res["artists"]), 1)
            self.assertTrue(followed_res["artists"][0]["followed"])
            self.assertEqual(followed_res["artists"][0]["followed_mbid"], "mbid-f1")
            self.assertFalse(followed_res["artists"][0]["blocked"])

    def test_backup_service_program_actions_overview_and_peers(self) -> None:
        from music_scout.core.refusal import Refusal, Refused

        with self.assertRaises(Refused) as bad_ban:
            backup_service.ban_peer(self.cfg, "   ")
        self.assertEqual(bad_ban.exception.kind, Refusal.INVALID)

        self.assertTrue(backup_service.ban_peer(self.cfg, "badpeer", "flaky"))
        self.assertFalse(backup_service.ban_peer(self.cfg, "badpeer", "duplicate"))
        self.assertTrue(backup_service.ban_peer(self.cfg, "uipeer"))
        with MusicScoutState(self.cfg.state_db) as st:
            st.peers.record_peer_grab("badpeer")
        peers_res = backup_service.list_peers(self.cfg)
        self.assertEqual(len(peers_res["banned"]), 2)
        reasons = {b["username"]: b["reason"] for b in peers_res["banned"]}
        self.assertEqual(reasons["badpeer"], "flaky")
        self.assertEqual(reasons["uipeer"], "via ui")
        self.assertEqual(peers_res["stats"][0]["username"], "badpeer")
        self.assertTrue(peers_res["stats"][0]["banned"])

        self.assertTrue(backup_service.unban_peer(self.cfg, "uipeer"))
        self.assertFalse(backup_service.unban_peer(self.cfg, "uipeer"))

        with MusicScoutState(self.cfg.state_db) as st:
            st.wants.upsert_want("k_gap", "Art", "Alb", 2020, 10, "gapfill", cfg=self.cfg)
        paused = backup_service.run_program_action(self.cfg, "gapfill", "pause")
        self.assertEqual(paused, {"paused": 1})
        overview = backup_service.automation_overview(self.cfg, force_counts=False)
        self.assertTrue(overview["programs"]["gapfill_paused"])

        cleared = backup_service.run_program_action(self.cfg, "gapfill", "clear")
        self.assertEqual(cleared, {"cleared": 1})
        with MusicScoutState(self.cfg.state_db) as st:
            self.assertFalse(st.sources.program_paused("gapfill"))
            w = st.wants.want_by_key("k_gap")
            self.assertIsNotNone(w)
            assert w is not None
            self.assertEqual(w.status, "skipped")

        resumed = backup_service.run_program_action(self.cfg, "gapfill", "resume")
        self.assertEqual(resumed, {"resumed": 0})

        with (
            mock.patch("music_scout.services.seeding.seed_gaps", return_value=3) as m_gaps,
            mock.patch("music_scout.services.seeding.seed_upgrades", return_value=2) as m_upgs,
        ):
            self.assertEqual(
                backup_service.run_program_action(self.cfg, "gapfill", "seed", limit=5),
                {"seeded": 3},
            )
            self.assertEqual(
                backup_service.run_program_action(self.cfg, "upgrade", "seed", limit=-4),
                {"seeded": 2},
            )
        self.assertEqual(m_gaps.call_args.kwargs, {"limit": 5, "apply": True})
        self.assertEqual(m_upgs.call_args.kwargs, {"limit": 0, "apply": True})
        with MusicScoutState(self.cfg.state_db) as st:
            self.assertGreater(float(st.events.get_meta("last_reseed", "0")), 0.0)

        for bad_prog, bad_action in (("bogus", "pause"), ("gapfill", "bogus")):
            with self.assertRaises(Refused) as ctx:
                backup_service.run_program_action(self.cfg, bad_prog, bad_action)
            self.assertEqual(ctx.exception.kind, Refusal.INVALID)

    def test_recovery_requeue_missing_refuses_unhealthy_and_untrusted(self) -> None:
        from music_scout.core import domain
        from music_scout.core.refusal import Refusal, Refused
        from music_scout.services import recovery

        with self.assertRaises(Refused) as ctx1:
            recovery.requeue_missing(
                self.cfg, [1], storage_summary=lambda _c: {"ok": False, "error": "down"}
            )
        self.assertEqual(ctx1.exception.kind, Refusal.CONFLICT)

        with (
            mock.patch.object(
                recovery,
                "scan",
                return_value={"trusted": False, "untrusted_reason": "mount gone"},
            ),
            self.assertRaises(Refused) as ctx2,
        ):
            recovery.requeue_missing(
                self.cfg, [1], storage_summary=lambda _c: {"ok": True}
            )
        self.assertEqual(ctx2.exception.kind, Refusal.CONFLICT)
        self.assertIn("mount gone", str(ctx2.exception))

        # Populate music_root so _storage_ok's non-empty dir check succeeds.
        present_file = self.cfg.music_root / "present.flac"
        present_file.write_bytes(b"ok")
        root_prefix = self.cfg.effective_beets_music_root.rstrip("/")
        present_row = (
            1,
            f"{root_prefix}/present.flac".encode(),
            10,
            "Art",
            "Art",
            "Alb",
            "T1",
            2020,
            1,
        )
        missing_row = (
            2,
            f"{root_prefix}/gone.flac".encode(),
            10,
            "Art",
            "Art",
            "Alb",
            "T2",
            2020,
            2,
        )

        # 1) All selected files returned on disk: uses injected storage_summary inside verify
        #    and returns without opening MusicScoutState.
        summary_calls: list[Path] = []

        def _fake_summary(cfg):
            summary_calls.append(cfg.music_root)
            return {"ok": True}

        state_factory = mock.MagicMock()
        with (
            mock.patch(
                "music_scout.core.storage.summary",
                side_effect=AssertionError("real storage.summary leaked"),
            ),
            mock.patch.object(recovery, "scan", return_value={"trusted": True}),
            mock.patch(
                "music_scout.data.library.libquery.facade.recovery_items_by_ids",
                return_value=([present_row], {10: 8}),
            ),
        ):
            ret = recovery.requeue_missing(
                self.cfg,
                [1],
                storage_summary=_fake_summary,
                state_factory=state_factory,
            )
        self.assertEqual(
            ret,
            {
                "ok": True,
                "queued": 0,
                "skipped": 0,
                "returned": 1,
                "note": "every selected file is present on disk again",
            },
        )
        self.assertEqual(len(summary_calls), 2)  # requeue_missing + verify
        state_factory.assert_not_called()

        # 2) Successful requeue path: 1 returned + 1 still missing -> queued at operator priority.
        summary_calls.clear()
        with (
            mock.patch(
                "music_scout.core.storage.summary",
                side_effect=AssertionError("real storage.summary leaked"),
            ),
            mock.patch.object(recovery, "scan", return_value={"trusted": True}),
            mock.patch(
                "music_scout.data.library.libquery.facade.recovery_items_by_ids",
                return_value=([present_row, missing_row], {10: 8}),
            ),
        ):
            res = recovery.requeue_missing(
                self.cfg,
                [1, 2],
                storage_summary=_fake_summary,
            )
        self.assertEqual(
            res,
            {"ok": True, "queued": 1, "skipped": 0, "tracks": 1, "returned": 1},
        )
        self.assertEqual(len(summary_calls), 2)
        with MusicScoutState(self.cfg.state_db) as st:
            w = st.wants.want_by_key("recovery:a10")
            self.assertIsNotNone(w)
            assert w is not None
            self.assertEqual(w.priority, domain.PRIORITY_OPERATOR)
            self.assertEqual(w.track_count, 8)

    def test_sql_helpers_build_duplicate_groups_and_shared_clauses(self) -> None:
        from music_scout.data.library.backends.sql_helpers import (
            ArtistSqlDialect,
            build_artist_clauses,
            build_duplicate_groups,
        )

        groups = build_duplicate_groups(
            [("mb:abc", 2, 1024)],
            {
                "mb:abc": [
                    {"id": 1, "lossless": 0, "bitdepth": 16, "samplerate": 44100, "kbps": 320, "added": 10},
                    {"id": 2, "lossless": 1, "bitdepth": 24, "samplerate": 96000, "kbps": 1500, "added": 20},
                ]
            },
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["by"], "mbid")
        self.assertEqual(groups[0]["suggest_keep"], 2)
        self.assertEqual([t["id"] for t in groups[0]["tracks"]], [2, 1])

        empty_dialect = ArtistSqlDialect(
            select_sql="SELECT a.artist FROM a",
            artist_col="a.artist",
            album_id_col="a.id",
            item_id_col="i.id",
            lossless_expr="1",
            added_expr="i.added",
            year_expr="a.year",
            nombid_having="0",
            genre_none_target="where",
            genre_none_expr="a.genre = ''",
            genre_eq_expr="a.genre = ?",
            noartistid_target="where",
            noartistid_expr="a.mbid = ''",
            incomplete_where="0",
            base_where=(),
        )
        sql, args = build_artist_clauses(empty_dialect)
        self.assertNotIn(" WHERE ", sql)
        self.assertEqual(sql, "SELECT a.artist FROM a GROUP BY a.artist")
        self.assertEqual(args, [])


if __name__ == "__main__":
    unittest.main()
