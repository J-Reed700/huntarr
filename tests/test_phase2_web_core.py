"""Wave B Track B1 tests: thin routes, web core split, cover_art, system_status, beetsops."""
from __future__ import annotations

import ast
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from music_scout.clients.mb import MBUnavailable
from music_scout.clients.slskd_client import SlskdError
from music_scout.clients.ytmusic.errors import YtMusicError
from music_scout.core.config import MusicScoutConfig
from music_scout.core.refusal import Refusal, Refused
from music_scout.data.auth import Principal
from music_scout.infra.dockerctl import DockerError
from music_scout.services import cover_art, system_status
from music_scout.services.beets import ops as beetsops
from music_scout.web import errors as web_errors
from music_scout.web import http_streaming
from music_scout.web.identity import RequestIdentity
from music_scout.web.router import Perm
from music_scout.web.security import AuthGuard, sanitize_path
from music_scout.web.static_assets import StaticAssetStore

PKG_ROOT = Path(__file__).resolve().parent.parent / "music_scout"


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                names.add(a.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names.add(mod)
            for a in node.names:
                names.add(f"{mod}.{a.name}" if mod else a.name)
    return names


class ThinRouteAndContextAstTests(unittest.TestCase):
    def test_routes_library_core_beets_have_no_forbidden_infra_imports(self) -> None:
        forbidden = (
            "music_scout.data.library.libquery",
            "music_scout.infra.db",
            "music_scout.infra.dockerctl",
            "music_scout.clients.slskd_client",
            "music_scout.core.storage",
            "music_scout.clients.ytmusic.account",
            "mutagen",
            "sqlite3",
            "requests",
            "os",
        )
        for rel in ("web/routes/library.py", "web/routes/core.py", "web/routes/beets.py"):
            path = PKG_ROOT / rel
            imports = _imported_names(path)
            src = path.read_text(encoding="utf-8")
            for bad in forbidden:
                self.assertFalse(
                    any(imp == bad or imp.startswith(bad + ".") for imp in imports),
                    f"{rel} still imports forbidden {bad}: {sorted(imports)}",
                )
            self.assertNotIn("beetsops.cache", src, f"{rel} reaches into beetsops.cache")
            self.assertNotIn("ops.cache", src, f"{rel} reaches into beets ops.cache")

    def test_context_has_no_domain_upstream_error_imports(self) -> None:
        imports = _imported_names(PKG_ROOT / "web" / "context.py")
        for bad in (
            "music_scout.infra.dockerctl",
            "music_scout.clients.mb",
            "music_scout.clients.slskd_client",
            "music_scout.clients.ytmusic.errors",
            "music_scout.core.refusal",
        ):
            self.assertFalse(
                any(imp == bad or imp.startswith(bad + ".") for imp in imports),
                f"web/context.py still imports {bad}",
            )


class HttpStreamingAndErrorsTests(unittest.TestCase):
    def test_stream_file_range_and_disposition(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'track "1".bin'
            p.write_bytes(b"0123456789")
            r200 = http_streaming.stream_file(p, p.name)
            self.assertEqual(r200.code, 200)
            self.assertEqual(r200.length, 10)
            self.assertIn("filename*=UTF-8''", r200.headers["Content-Disposition"])
            self.assertEqual(b"".join(r200.stream), b"0123456789")

            r206 = http_streaming.stream_file(p, p.name, "bytes=2-5")
            self.assertEqual(r206.code, 206)
            self.assertEqual(r206.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(b"".join(r206.stream), b"2345")

            r416 = http_streaming.stream_file(p, p.name, "bytes=99-100")
            self.assertEqual(r416.code, 416)

    def test_answer_translates_refusals_and_upstream_errors(self) -> None:
        def raise_exc(exc: Exception):
            def _fn(_ctx):
                raise exc
            return _fn

        self.assertEqual(
            web_errors.answer(raise_exc(Refused(Refusal.CONFLICT, "busy", retry=1)), None).code,
            409,
        )
        self.assertEqual(web_errors.answer(raise_exc(MBUnavailable("down")), None).code, 503)
        self.assertEqual(web_errors.answer(raise_exc(SlskdError("err")), None).code, 502)
        self.assertEqual(web_errors.answer(raise_exc(YtMusicError("err")), None).code, 502)
        self.assertEqual(web_errors.answer(raise_exc(DockerError("err")), None).code, 502)


class StaticAssetAndSecurityTests(unittest.TestCase):
    def test_static_asset_store_bounded_cache_etag_and_shell(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "index.html").write_text("v={{VERSION}}", encoding="utf-8")
            (root / "a.js").write_text("console.log(1);", encoding="utf-8")
            (root / "b.css").write_text("body{}", encoding="utf-8")
            (root / "c.css").write_text("p{}", encoding="utf-8")
            store = StaticAssetStore(root, max_keys=2)

            r_shell = store.serve("index.html", shell=True, version="5.0.0")
            self.assertEqual(r_shell.code, 200)
            self.assertEqual(r_shell.body, b"v=5.0.0")

            r_js = store.serve("a.js")
            self.assertEqual(r_js.code, 200)
            self.assertEqual(r_js.ctype, "text/javascript; charset=utf-8")
            etag = r_js.headers["ETag"]
            self.assertEqual(store.serve("a.js", if_none_match=etag).code, 304)

            store.serve("b.css")
            store.serve("c.css")
            self.assertLessEqual(len(store._cache._d), 2)
            self.assertEqual(store.serve("../secret").code, 404)
            self.assertEqual(store.serve("a.js\x00.png").code, 404)

    def test_security_redaction_and_auth_guard(self) -> None:
        self.assertEqual(sanitize_path("/calendar.ics?token=secret123&x=1"), "/calendar.ics?token=***&x=1")
        headers = {"X-Music-Scout-Token": "tok"}
        self.assertEqual(AuthGuard.token_supplied(headers, "GET", "/api/status", {}), "tok")
        self.assertEqual(AuthGuard.token_supplied({}, "GET", "/api/status", {"token": ["qtok"]}), "")
        self.assertEqual(AuthGuard.token_supplied({}, "GET", "/calendar.ics", {"token": ["qtok"]}), "qtok")

        auth_stub = SimpleNamespace(setup_required=False)
        who = RequestIdentity("127.0.0.1", "127.0.0.1", "127.0.0.1", False, False, "127.0.0.1", True)
        viewer = Principal(id=1, username="v", display="v", role="viewer", via="cookie", must_change_pw=False)
        resp, _ = AuthGuard.refusal({}, "GET", "/api/settings", Perm("operator", False, False), who, "", viewer, auth_stub)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.code, 403)

        pw_user = Principal(id=2, username="u", display="u", role="admin", via="token", must_change_pw=True)
        resp_pw, _ = AuthGuard.refusal({}, "GET", "/api/status", Perm("viewer", False, False), who, "", pw_user, auth_stub)
        self.assertEqual(resp_pw.code, 403)
        resp_me, _ = AuthGuard.refusal({}, "GET", "/api/auth/me", Perm("viewer", False, False), who, "", pw_user, auth_stub)
        self.assertIsNone(resp_me)


def _cfg(state_dir: Path, **env: str) -> MusicScoutConfig:
    with mock.patch.dict(os.environ, {"MUSIC_SCOUT_STATE_DIR": str(state_dir), **env}, clear=True):
        return MusicScoutConfig.from_env()


class ServicesAndBeetsopsTests(unittest.TestCase):
    def test_cover_art_mime_and_caa_miss_cache(self) -> None:
        self.assertEqual(cover_art.detect_image_mime(b"\xff\xd8\xff\xe0"), "image/jpeg")
        self.assertEqual(cover_art.detect_image_mime(b"\x89PNG\r\n\x1a\n"), "image/png")
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            rgid = "11111111-1111-4111-8111-111111111111"
            art_dir = Path(td) / "art"
            art_dir.mkdir()
            (art_dir / f"{rgid}.miss").touch()
            fake_client = mock.MagicMock()
            self.assertIsNone(cover_art.fetch_caa_art(cfg, rgid, client=fake_client))
            fake_client.session.assert_not_called()

    def test_system_status_redacts_errors_for_viewer(self) -> None:
        passes = [{"id": 1, "stats": {"sync": {"error": "http://internal:9696/secret"}}}]
        redacted = system_status.sanitize_passes(passes, is_op=False)
        self.assertEqual(redacted[0]["stats"]["sync"]["error"], "error")
        self.assertEqual(
            system_status.sanitize_passes(passes, is_op=True)[0]["stats"]["sync"]["error"],
            "http://internal:9696/secret",
        )

        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td), DOCKER_SOCK=str(Path(td) / "missing.sock"))
            self.assertEqual(system_status.list_services(cfg), {"available": False, "services": []})

    def test_beetsops_db_stats_and_quarantine_view(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "musiclibrary.db"
            db_path.write_bytes(b"abc")
            cfg = _cfg(Path(td), MUSIC_SCOUT_BEETS_DB=str(db_path))
            stats = beetsops.db_stats(cfg)
            self.assertEqual(stats["db"], 3)
            with (
                mock.patch.object(beetsops.cache, "drop") as m_drop,
                mock.patch("music_scout.services.beets.ops.quarantine_tree", return_value={"ok": True, "total": 0}) as m_tree,
            ):
                res = beetsops.quarantine_view(cfg, refresh=True)
            self.assertTrue(res["ok"])
            m_drop.assert_called_once_with("quarantine_tree")
            m_tree.assert_called_once_with(cfg, force=True)


if __name__ == "__main__":
    unittest.main()
