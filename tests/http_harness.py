"""A live UI server on port 0 over a throwaway state dir and a tiny beets
library, authenticated by the admin UI token. Shared by the HTTP-level
regression tests."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from huntarr import auth, config, db
from huntarr.web import start_ui
from tests.beets_library import create_beets_db
from tests.support.mountinfo import hermetic_from_env

TOKEN = "harness-admin-token"


class LiveServer:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        for sub in ("state", "music", "quarantine", "beets"):
            (self.root / sub).mkdir()
        self._env = mock.patch.dict(
            os.environ,
            {
                "HUNTARR_STATE_DIR": str(self.state_dir),
                "HUNTARR_BEETS_DB": str(self.root / "beets" / "library.db"),
                "HUNTARR_BEETS_AUTOMATION": str(self.root / "beets"),
                "HUNTARR_MUSIC_ROOT": str(self.root / "music"),
                "HUNTARR_QUARANTINE_DIR": str(self.root / "quarantine"),
                "HUNTARR_STORAGE_FSTYPE": "",
                "DOCKER_SOCK": str(self.root / "no-docker.sock"),
                "HUNTARR_UI_TOKEN": TOKEN,
            },
            clear=False,
        )
        self._hermetic = hermetic_from_env()
        self.server = None

    def __enter__(self) -> "LiveServer":
        self._env.start()
        self._hermetic.start()
        db.reset_schema_cache()
        config.clear_config_cache()
        self.cfg = config.HuntarrConfig.from_env()
        create_beets_db(self.cfg.beets_db, self.cfg.music_root)
        db.open_huntarr_db(self.cfg.state_db).close()
        a = auth.Auth(self.cfg.state_db)
        try:
            a.create_first_admin("harness-admin", "harness-pass-12345")
        finally:
            a.close()
        self.server = start_ui(config.HuntarrConfig.from_env, host="127.0.0.1", port=0)
        assert self.server is not None
        self.port = self.server.server_address[1]
        return self

    def __exit__(self, *exc: object) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        self._hermetic.stop()
        self._env.stop()
        db.reset_schema_cache()
        config.clear_config_cache()
        self._tmp.cleanup()

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        headers = {"X-Huntarr-Token": TOKEN, "Origin": f"http://127.0.0.1:{self.port}"}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()
