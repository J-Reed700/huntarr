"""A throwaway beets library on disk, plus the fakes the removal tests share.

Not a test module itself (no ``test`` prefix): imported by the removal,
undo, finalizer and library-lock regression tests.
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

from music_scout.core import config
from music_scout.data.removal import helper as removal_helper
from music_scout.data.removal import library_remove
from music_scout.data.state import MusicScoutState
from tests.support.mountinfo import ROOT_ONLY_MOUNTINFO

# beets' own flex-attribute tables carry UNIQUE(entity_id, key) ON CONFLICT REPLACE.
_SCHEMA = """
CREATE TABLE albums (id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT, year INTEGER,
                     mb_releasegroupid TEXT, artpath BLOB, added REAL);
CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, albumartist TEXT, artist TEXT,
                    album TEXT, title TEXT, length REAL, bitrate INTEGER, format TEXT,
                    path BLOB, added REAL);
CREATE TABLE item_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT,
                              UNIQUE(entity_id, key) ON CONFLICT REPLACE);
CREATE TABLE album_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT,
                               UNIQUE(entity_id, key) ON CONFLICT REPLACE);
"""


class BeetsLibrary:
    """musiclibrary.db + a music root + a quarantine root under *root*."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.music = root / "music"
        self.quarantine = root / "quarantine"
        self.db = root / "musiclibrary.db"
        self.music.mkdir()
        self.quarantine.mkdir()
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    def sql(self, statement: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(statement, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def insert(self, statement: str, params: tuple = ()) -> int:
        conn = sqlite3.connect(self.db)
        try:
            rowid = conn.execute(statement, params).lastrowid
            conn.commit()
            return rowid
        finally:
            conn.close()

    def add_album(self, artist: str, album: str, *, art: bytes | None = None) -> int:
        art_path = None
        if art is not None:
            p = self.music / artist / album / "cover.jpg"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(art)
            art_path = str(p).encode()
        return self.insert(
            "INSERT INTO albums (albumartist, album, year, artpath, added) VALUES (?,?,?,?,?)",
            (artist, album, 2020, art_path, time.time()),
        )

    def add_item(self, album_id: int | None, artist: str, album: str, title: str, *,
                 path: Path | None = None, data: bytes = b"audio") -> tuple[int, Path]:
        path = path or self.music / artist / album / f"{title}.flac"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        iid = self.insert(
            "INSERT INTO items (album_id, albumartist, artist, album, title, length, bitrate,"
            " format, path, added) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (album_id, artist, artist, album, title, 180.0, 900_000, "FLAC",
             str(path).encode(), time.time()),
        )
        return iid, path

    def add_attr(self, table: str, entity_id: int, key: str, value: str) -> None:
        self.insert(f"INSERT INTO {table} (entity_id, key, value) VALUES (?,?,?)",
                 (entity_id, key, value))

    def attr(self, table: str, entity_id: int, key: str) -> str | None:
        rows = self.sql(f"SELECT value FROM {table} WHERE entity_id=? AND key=?", (entity_id, key))
        return rows[0][0] if rows else None

    def run(self, *args: str) -> tuple[int, dict | None]:
        """The helper's CLI, in-process, as the beets container would run it."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = library_remove.main([
                "--db", str(self.db),
                "--music-root", str(self.music),
                "--quarantine-root", str(self.quarantine),
                *args,
            ])
        return rc, removal_helper._parse_result_json(out.getvalue())

    def manifest(self) -> Path:
        (only,) = self.quarantine.glob("library_prune/*/manifest.json")
        return only

    def undo(self) -> tuple[int, dict | None]:
        return self.run("--undo", str(self.manifest()), "--apply")

    def cfg(self, **overrides) -> config.MusicScoutConfig:
        with mock.patch.dict(os.environ, {}, clear=True):
            base = config.MusicScoutConfig.from_env()
        state = self.root / "state"
        state.mkdir(exist_ok=True)
        fields = {
            "state_dir": state,
            "state_db": state / "music_scout.db",
            "beets_db": self.db,
            "music_root": self.music,
            "quarantine_dir": self.quarantine,
            "beets_music_root": str(self.music),
            "beets_quarantine_root": str(self.quarantine),
            "beets_automation_dir": self.root / "no-automation",
            "docker_sock": str(self.root / "no-docker.sock"),
            "storage_fstype": "",
            "mountinfo": ROOT_ONLY_MOUNTINFO,
        }
        fields.update(overrides)
        return dataclasses.replace(base, **fields)


class FakeJobs:
    """Records what would have been started in the beets container. Its jobs have no
    rows, so ``complete`` commits a hook's effects without a done mark."""

    def __init__(self, cfg: config.MusicScoutConfig) -> None:
        self.cfg = cfg
        self.started: list[dict] = []

    def new_id(self, kind: str) -> str:
        return f"{kind}_{len(self.started) + 1}"

    def start_beets(self, **kw) -> dict:
        self.started.append(kw)
        return {"ok": True, "job": {"id": kw.get("job_id") or "beet_job", "title": kw["title"]}}

    @contextlib.contextmanager
    def complete(self, job: dict) -> Iterator[MusicScoutState]:
        with MusicScoutState(self.cfg.state_db) as st, st.transaction():
            yield st
