"""Seed ``jobs`` rows by SQL. Tests need rows in states no single production
call produces (a finished process whose row is still ``running``); production
rows are only ever created by ``Jobs._guard_and_reserve`` + ``_activate_reservation``."""
from __future__ import annotations

import json
import time
from pathlib import Path

from music_scout.infra import db

_DEFAULTS = {"title": "t", "argv": [], "mode": "run", "runner": "local", "log": "",
             "status": "running", "meta": {}, "origin": "ui"}


def seed_job(state_db: Path, **cols) -> None:
    """Insert one jobs row: *cols* override the defaults (``argv``/``meta``
    may be given as Python values)."""
    row = {**_DEFAULTS, "started_ts": int(time.time()), **cols}
    for key in ("argv", "meta"):
        if not isinstance(row[key], str):
            row[key] = json.dumps(row[key])
    con = db.open_music_scout_db(Path(state_db))
    try:
        con.execute(
            f"INSERT INTO jobs ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()),
        )
        con.commit()
    finally:
        con.close()
