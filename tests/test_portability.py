"""Portability & standalone-boot tests for Music Scout."""
from __future__ import annotations

import ast
import http.client
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from importlib.metadata import packages_distributions
from pathlib import Path
from unittest import mock

import music_scout
from music_scout.core import storage
from music_scout.core.config import MusicScoutConfig, clear_config_cache
from music_scout.infra import db, http_client
from music_scout.infra.dockerctl import DockerClient
from music_scout.services.beets import ops as beetsops
from music_scout.services.jobs.manager import Jobs
from music_scout.web import server as web_server
from tests.support.mountinfo import hermetic_from_env


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", "replace")
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


class PortabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.music_dir = self.root / "music"
        self.state_dir.mkdir(parents=True)
        self.music_dir.mkdir(parents=True)
        db.reset_schema_cache()
        clear_config_cache()
        self.addCleanup(db.reset_schema_cache)
        self.addCleanup(clear_config_cache)

    def test_fresh_standalone_boot_with_only_state_and_music_root(self) -> None:
        env = {
            "MUSIC_SCOUT_STATE_DIR": str(self.state_dir),
            "MUSIC_SCOUT_MUSIC_ROOT": str(self.music_dir),
            "MUSIC_SCOUT_UI_PORT": "0",
        }
        orig_exists = Path.exists

        def _exists_no_quarantine(p: Path) -> bool:
            if str(p) == "/quarantine":
                return False
            return orig_exists(p)

        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(Path, "exists", autospec=True, side_effect=_exists_no_quarantine),
            hermetic_from_env(),
        ):
            cfg = MusicScoutConfig.from_env()

        self.assertIsNone(cfg.storage_fstype)
        self.assertEqual(cfg.slskd_url, "http://slskd:5030")
        self.assertEqual(cfg.music_root, self.music_dir)
        self.assertFalse(cfg.quarantine_enabled)
        self.assertEqual(cfg.quarantine_dir, Path("/quarantine"))
        self.assertEqual(cfg.beets_exec_user, "")
        self.assertEqual(cfg.beets_python, "python3")
        self.assertEqual(cfg.beets_cli, ("beet",))
        self.assertEqual(cfg.beets_automation_container_dir, "/config/automation")
        self.assertEqual(cfg.music_scout_container, "music-scout")
        self.assertEqual(cfg.slskd_container, "slskd")
        self.assertEqual(cfg.navidrome_container, "navidrome")
        self.assertEqual(cfg.prowlarr_container, "prowlarr")
        self.assertEqual(cfg.services, ())
        self.assertIsNone(cfg.schedule_file)

        # storage.summary passes on a normal host filesystem without mergerfs or /quarantine
        st_summary = storage.summary(cfg)
        self.assertTrue(st_summary["ok"], st_summary)
        self.assertFalse(st_summary["quarantine"]["configured"])
        self.assertIsNone(st_summary["quarantine"]["error"])

        # Missing automation scripts / schedule return empty lists cleanly
        jobs = Jobs(cfg)
        self.assertEqual(beetsops.script_catalogue(jobs, cfg), {"scripts": []})
        self.assertEqual(beetsops.load_schedule(cfg), [])

        # Generic User-Agent with no personal/server branding
        ua = http_client.default_user_agent(cfg)
        self.assertTrue(ua.startswith(f"MusicScout-music-scout/{music_scout.__version__}"))
        self.assertNotIn("TheGallows", ua)

        # Boot the HTTP server in standalone setup mode and probe core endpoints
        db.open_music_scout_db(cfg.state_db).close()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(Path, "exists", autospec=True, side_effect=_exists_no_quarantine),
            hermetic_from_env(),
        ):
            clear_config_cache()
            srv = web_server.start_ui(MusicScoutConfig.from_env, host="127.0.0.1", port=0)
            self.assertIsNotNone(srv)
            assert srv is not None
            try:
                port = srv.server_address[1]
                code_me, _, body_me = _http_req(port, "GET", "/api/auth/me")
                self.assertEqual(code_me, 200, body_me)
                self.assertTrue(json.loads(body_me).get("setup_required"))

                code_setup, hdrs_setup, body_setup = _http_req(
                    port,
                    "POST",
                    "/api/auth/setup",
                    body={
                        "username": "admin1",
                        "password": "strong-password-123",
                        "setup_token": (cfg.state_dir / "setup-token").read_text(encoding="utf-8").strip(),
                    },
                    headers={"Origin": f"http://127.0.0.1:{port}"},
                )
                self.assertEqual(code_setup, 200, body_setup)
                cookie = hdrs_setup.get("Set-Cookie", "").split(";", 1)[0]
                self.assertTrue(cookie)

                code_st, _, body_st = _http_req(
                    port, "GET", "/api/status", headers={"Cookie": cookie}
                )
                self.assertEqual(code_st, 200, body_st)
                data_st = json.loads(body_st)
                self.assertTrue(data_st["storage"]["ok"])
                self.assertFalse(data_st["audiomuse"])
                self.assertEqual(data_st["music_root"], str(self.music_dir))
                self.assertIsNone(data_st["quarantine_dir"])

                # /api/services filters absent optional containers (always keeping music_scout_container)
                sock_file = self.root / "docker.sock"
                sock_file.write_text("")
                with (
                    mock.patch.dict(
                        os.environ,
                        {**env, "DOCKER_SOCK": str(sock_file)},
                        clear=True,
                    ),
                    mock.patch("music_scout.infra.dockerctl.DockerClient.state") as m_state,
                ):
                    clear_config_cache()
                    m_state.side_effect = lambda n: {
                        "name": n,
                        "exists": n == "slskd",
                        "running": n == "slskd",
                        "status": "running" if n == "slskd" else "absent",
                        "health": None,
                        "since": None,
                    }
                    code_sv, _, body_sv = _http_req(
                        port, "GET", "/api/services", headers={"Cookie": cookie}
                    )
                    self.assertEqual(code_sv, 200, body_sv)
                    sv_names = [s["name"] for s in json.loads(body_sv)["services"]]
                    self.assertEqual(sv_names, ["music-scout", "slskd"])

                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            **env,
                            "DOCKER_SOCK": str(sock_file),
                            "MUSIC_SCOUT_SERVICES": "custom-a,custom-b",
                        },
                        clear=True,
                    ),
                    mock.patch("music_scout.infra.dockerctl.DockerClient.state") as m_state,
                ):
                    clear_config_cache()
                    m_state.side_effect = lambda n: {
                        "name": n,
                        "exists": False,
                        "running": False,
                        "status": "absent",
                        "health": None,
                        "since": None,
                    }
                    code_sv2, _, body_sv2 = _http_req(
                        port, "GET", "/api/services", headers={"Cookie": cookie}
                    )
                    self.assertEqual(code_sv2, 200, body_sv2)
                    sv2_names = [s["name"] for s in json.loads(body_sv2)["services"]]
                    self.assertEqual(sv2_names, ["custom-a", "custom-b"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_quarantine_enabled_env_and_docker_exec_empty_user(self) -> None:
        orig_exists = Path.exists
        with mock.patch.dict(
            os.environ,
            {
                "MUSIC_SCOUT_STATE_DIR": str(self.state_dir),
                "MUSIC_SCOUT_MUSIC_ROOT": str(self.music_dir),
                "MUSIC_SCOUT_QUARANTINE_DIR": "",
            },
            clear=True,
        ), mock.patch.object(
            Path, "exists", autospec=True,
            side_effect=lambda p: str(p) != "/quarantine" and orig_exists(p),
        ):
            clear_config_cache()
            cfg = MusicScoutConfig.from_env()
            # Empty means unset (CI-6): disabled because no /quarantine is mounted.
            self.assertFalse(cfg.quarantine_enabled)

        q_dir = self.root / "q"
        q_dir.mkdir()
        with mock.patch.dict(
            os.environ,
            {
                "MUSIC_SCOUT_STATE_DIR": str(self.state_dir),
                "MUSIC_SCOUT_MUSIC_ROOT": str(self.music_dir),
                "MUSIC_SCOUT_QUARANTINE_DIR": str(q_dir),
            },
            clear=True,
        ):
            clear_config_cache()
            cfg2 = MusicScoutConfig.from_env()
            self.assertTrue(cfg2.quarantine_enabled)
            self.assertEqual(cfg2.quarantine_dir, q_dir)

        # DockerClient.exec_run omits "User" when user is empty
        dc = DockerClient(str(self.root / "unused.sock"))
        captured: list[dict] = []

        def fake_req(method, path, payload=None, timeout=None, max_bytes=16 * 1024 * 1024):
            if path.endswith("/exec") and isinstance(payload, dict):
                captured.append(payload)
                return 201, json.dumps({"Id": "e1"}).encode()
            if path.endswith("/start"):
                return 200, b""
            if path.endswith("/json"):
                return 200, json.dumps({"Running": False, "ExitCode": 0}).encode()
            return 200, b"{}"

        with mock.patch.object(dc, "_request", side_effect=fake_req):
            dc.exec_run("beets", ["beet", "version"], user="")
            dc.exec_run("beets", ["beet", "version"], user="1000:1000")
        self.assertNotIn("User", captured[0])
        self.assertEqual(captured[1]["User"], "1000:1000")

    def test_no_personal_or_server_specific_strings_in_music_scout_package(self) -> None:
        pkg_root = Path(__file__).resolve().parent.parent / "music_scout"
        forbidden = (
            "TheGallows",
            "jreed",
            "josh",
            "gluetun",
            "beets-cron",
            "music-ops",
            "fatfile_shrink",
            "subtitle_backfill",
            "user :972",
            "2026-09-02",
        )
        hits: list[str] = []
        for path in sorted(pkg_root.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix not in {".py", ".js", ".css", ".html", ".json", ".txt", ".md"}:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for token in forbidden:
                if token in text:
                    hits.append(f"{path.relative_to(pkg_root)}: {token}")
        self.assertEqual(hits, [], f"Forbidden server/personal strings found: {hits}")


def _project_name(requirement: str) -> str:
    """The normalised project name a requirement line names (PEP 503)."""
    name = re.split(r"[\s<>=!~;\[@]", requirement.strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", name).lower()


class DeclaredDependencyTests(unittest.TestCase):
    def test_every_package_music_scout_imports_is_declared(self) -> None:
        """G3: a package music_scout imports itself is declared in requirements.txt
        and pyproject.toml, not left to arrive as another one's dependency.
        data/removal/library_remove.py is exempt: it runs in the beets container, on its Python."""
        repo = Path(__file__).resolve().parent.parent
        declared = {
            "requirements.txt": {
                _project_name(line)
                for line in (repo / "requirements.txt").read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            },
            "pyproject.toml": {
                _project_name(req)
                for req in tomllib.loads((repo / "pyproject.toml").read_text())["project"]["dependencies"]
            },
        }
        provided_by = packages_distributions()
        imported: dict[str, str] = {}
        for path in sorted((repo / "music_scout").rglob("*.py")):
            rel = path.relative_to(repo)
            if rel == Path("music_scout/data/removal/library_remove.py"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    modules = [node.module]
                else:
                    continue
                for module in modules:
                    top = module.split(".")[0]
                    if top != "music_scout" and top not in sys.stdlib_module_names:
                        for dist in provided_by.get(top, [top]):
                            imported.setdefault(_project_name(dist), str(rel))
        self.assertIn("requests", imported)  # the walk found the imports
        for where, names in declared.items():
            missing = {name: rel for name, rel in imported.items() if name not in names}
            self.assertEqual(missing, {}, f"G3: imported but not declared in {where}")


if __name__ == "__main__":
    unittest.main()
