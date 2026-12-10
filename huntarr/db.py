"""Centralized SQLite connection, schema initialization, RO handles, and backups.

Layer 1 — imports stdlib and ``huntarr.domain`` only.
"""
from __future__ import annotations

import contextlib
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from huntarr import domain

_SCHEMA_LOCK = threading.Lock()
_INITIALIZED: dict[str, tuple[int, int]] = {}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wants (
    id INTEGER PRIMARY KEY,
    spotify_album_id TEXT UNIQUE NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    year INTEGER NOT NULL DEFAULT 0,
    track_count INTEGER,
    status TEXT NOT NULL DEFAULT 'wanted',
    attempts INTEGER NOT NULL DEFAULT 0,
    search_misses INTEGER NOT NULL DEFAULT 0,
    window_misses INTEGER NOT NULL DEFAULT 0,
    next_attempt_ts INTEGER NOT NULL DEFAULT 0,
    grabbed_ts INTEGER,
    grabbed_username TEXT,
    grabbed_dir TEXT,
    note TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    drop_window_until INTEGER NOT NULL DEFAULT 0,
    parked_prev_status TEXT NOT NULL DEFAULT '',
    ident_rgid TEXT NOT NULL DEFAULT '',
    ident_names TEXT NOT NULL DEFAULT '',
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wants_status ON wants(status);
CREATE INDEX IF NOT EXISTS idx_wants_ident_rgid ON wants(ident_rgid);
CREATE INDEX IF NOT EXISTS idx_wants_ident_names ON wants(ident_names);

-- Every source that wants an album: its kind ('playlist', 'release', 'drop',
-- 'saved_albums', 'request', ...), its stable id when it has one (Spotify playlist id,
-- artist MBID) and its display name. A want's first link is its origin.
CREATE TABLE IF NOT EXISTS want_sources (
    want_id INTEGER NOT NULL REFERENCES wants(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (want_id, kind, ref)
);
CREATE INDEX IF NOT EXISTS idx_want_sources_ref ON want_sources(kind, ref);

-- Paused gapfill/upgrade programs: their links stop hunting until resumed.
CREATE TABLE IF NOT EXISTS paused_programs (
    kind TEXT PRIMARY KEY,
    paused_ts INTEGER NOT NULL
);

-- Further keys under which an already wanted album was asked for again.
CREATE TABLE IF NOT EXISTS want_aliases (
    key TEXT PRIMARY KEY,
    want_id INTEGER NOT NULL REFERENCES wants(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_want_aliases_want ON want_aliases(want_id);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY,
    want_id INTEGER NOT NULL REFERENCES wants(id),
    username TEXT NOT NULL,
    dir TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_want ON attempts(want_id);

CREATE TABLE IF NOT EXISTS track_matches (
    spotify_track_id TEXT PRIMARY KEY,
    subsonic_song_id TEXT,
    matched_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS artists (
    mbid TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    followed_ts INTEGER NOT NULL,
    last_check_ts INTEGER NOT NULL DEFAULT 0,
    monitored INTEGER NOT NULL DEFAULT 1,
    want_types TEXT NOT NULL DEFAULT 'album,ep'
);

CREATE TABLE IF NOT EXISTS playlists (
    spotify_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    track_count INTEGER NOT NULL DEFAULT 0,
    hunt INTEGER NOT NULL DEFAULT 0,
    mirror INTEGER NOT NULL DEFAULT 1,
    last_seen_ts INTEGER NOT NULL,
    tracks_state TEXT NOT NULL DEFAULT 'pending',
    tracks_synced_ts INTEGER NOT NULL DEFAULT 0,
    owner TEXT NOT NULL DEFAULT '',
    gen INTEGER NOT NULL DEFAULT 0,
    tracks_gen INTEGER NOT NULL DEFAULT 0,
    manual INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);

CREATE TABLE IF NOT EXISTS passes (
    id INTEGER PRIMARY KEY,
    started_ts INTEGER NOT NULL,
    duration REAL NOT NULL,
    apply INTEGER NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1,
    stats TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS banned_peers (
    username TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS peer_stats (
    username TEXT PRIMARY KEY,
    grabs INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    last_ts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS canon (
    rgid TEXT PRIMARY KEY,
    artist_mbid TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    year INTEGER NOT NULL DEFAULT 0,
    score REAL NOT NULL DEFAULT 0,
    rtype TEXT NOT NULL DEFAULT '',
    updated_ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_canon_artist ON canon(artist_mbid);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS calendar (
    rgid TEXT PRIMARY KEY,
    artist_mbid TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    date TEXT NOT NULL,
    rtype TEXT NOT NULL DEFAULT '',
    updated_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sp_tracks (
    track_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    album_artist TEXT NOT NULL DEFAULT '',
    album_id TEXT NOT NULL DEFAULT '',
    year INTEGER NOT NULL DEFAULT 0,
    duration_s INTEGER NOT NULL DEFAULT 0,
    album_total INTEGER NOT NULL DEFAULT 0,
    liked_gen INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sp_tracks_album ON sp_tracks(album_id);

CREATE TABLE IF NOT EXISTS sp_playlist_tracks (
    playlist_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    pos INTEGER NOT NULL DEFAULT 0,
    gen INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (playlist_id, track_id)
);
CREATE INDEX IF NOT EXISTS idx_sp_pl_tracks ON sp_playlist_tracks(playlist_id, pos);
CREATE INDEX IF NOT EXISTS idx_sp_pl_track_id ON sp_playlist_tracks(track_id);

CREATE TABLE IF NOT EXISTS sp_saved_albums (
    album_id TEXT PRIMARY KEY,
    artist TEXT NOT NULL,
    name TEXT NOT NULL,
    year INTEGER NOT NULL DEFAULT 0,
    total_tracks INTEGER NOT NULL DEFAULT 0,
    gen INTEGER NOT NULL DEFAULT 0,
    saved_pos INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sp_artists (
    artist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    genres TEXT NOT NULL DEFAULT '',
    gen INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'viewer',
    pw TEXT NOT NULL,
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL,
    last_login_ts INTEGER,
    disabled INTEGER NOT NULL DEFAULT 0,
    must_change_pw INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_ts INTEGER NOT NULL,
    last_seen_ts INTEGER NOT NULL,
    expires_ts INTEGER NOT NULL,
    remember INTEGER NOT NULL DEFAULT 0,
    ua TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    user TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts DESC);

-- Download bundles (huntarr.downloads): the bundle is a JSON object.
CREATE TABLE IF NOT EXISTS download_bundles (
    id TEXT PRIMARY KEY,
    created_ts INTEGER NOT NULL DEFAULT 0,
    bundle TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    argv TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'run',
    runner TEXT NOT NULL,
    exec_id TEXT,
    pid INTEGER,
    log TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    started_ts INTEGER NOT NULL,
    finished_ts INTEGER,
    meta TEXT NOT NULL DEFAULT '{}',
    origin TEXT NOT NULL DEFAULT 'ui',
    pid_identity TEXT,
    finalize_state TEXT NOT NULL DEFAULT 'pending',
    finalize_attempts INTEGER NOT NULL DEFAULT 0,
    finalize_next_ts INTEGER NOT NULL DEFAULT 0,
    finalize_error TEXT NOT NULL DEFAULT '',
    queued_ts INTEGER NOT NULL DEFAULT 0,
    queue_seq INTEGER NOT NULL DEFAULT 0,
    env TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_jobs_started ON jobs(started_ts DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status_queue ON jobs(status, queue_seq);
"""

_CREATE = re.compile(r"CREATE (TABLE|INDEX) IF NOT EXISTS (\w+)")


def _schema_statements(kind: str) -> dict[str, str]:
    """``_SCHEMA``'s statements that create a *kind* (``TABLE`` or ``INDEX``), by the
    name of what each creates, in order."""
    statements = {}
    for statement in _SCHEMA.split(";"):
        created = _CREATE.search(statement)
        if created and created.group(1) == kind:
            statements[created.group(2)] = statement
    return statements


_TABLES = _schema_statements("TABLE")
_INDEXES = _schema_statements("INDEX")


def _absent(conn: sqlite3.Connection, statements: dict[str, str]) -> list[str]:
    """The statements of *statements* whose table or index the DB lacks."""
    present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}
    return [sql for name, sql in statements.items() if name not in present]


def _create(conn: sqlite3.Connection, statements: dict[str, str]) -> None:
    """Run the statements whose table or index the DB lacks, one by one: ``executescript``
    would commit the runner's transaction first."""
    for sql in _absent(conn, statements):
        conn.execute(sql)


# Columns added since a table was first created; a table created now has them all.
_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("wants", "search_misses", "INTEGER NOT NULL DEFAULT 0"),
    ("wants", "window_misses", "INTEGER NOT NULL DEFAULT 0"),
    ("wants", "priority", "INTEGER NOT NULL DEFAULT 0"),
    ("wants", "drop_window_until", "INTEGER NOT NULL DEFAULT 0"),
    ("wants", "parked_prev_status", "TEXT NOT NULL DEFAULT ''"),
    ("wants", "ident_rgid", "TEXT NOT NULL DEFAULT ''"),
    ("wants", "ident_names", "TEXT NOT NULL DEFAULT ''"),
    ("artists", "monitored", "INTEGER NOT NULL DEFAULT 1"),
    ("artists", "want_types", "TEXT NOT NULL DEFAULT 'album,ep'"),
    ("playlists", "tracks_state", "TEXT NOT NULL DEFAULT 'pending'"),
    ("playlists", "tracks_synced_ts", "INTEGER NOT NULL DEFAULT 0"),
    ("playlists", "owner", "TEXT NOT NULL DEFAULT ''"),
    ("playlists", "gen", "INTEGER NOT NULL DEFAULT 0"),
    ("playlists", "tracks_gen", "INTEGER NOT NULL DEFAULT 0"),
    ("playlists", "manual", "INTEGER NOT NULL DEFAULT 0"),
    ("sp_tracks", "album_artist", "TEXT NOT NULL DEFAULT ''"),
    ("sp_saved_albums", "saved_pos", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "pid_identity", "TEXT"),
    ("jobs", "finalize_state", "TEXT NOT NULL DEFAULT 'pending'"),
    ("jobs", "finalize_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "finalize_next_ts", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "finalize_error", "TEXT NOT NULL DEFAULT ''"),
    ("jobs", "queued_ts", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "queue_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "env", "TEXT NOT NULL DEFAULT '{}'"),
)

# One-time data fixes that run only in the step that adds the column, and commit with it.
_COLUMN_BACKFILLS: dict[tuple[str, str], str] = {
    # A synced playlist whose links are one generation was crawled completely.
    ("playlists", "tracks_gen"): (
        "UPDATE playlists SET tracks_gen=(SELECT MIN(gen) FROM sp_playlist_tracks pt"
        " WHERE pt.playlist_id=playlists.spotify_id)"
        " WHERE tracks_state='ok' AND (SELECT COUNT(DISTINCT gen) FROM sp_playlist_tracks pt"
        " WHERE pt.playlist_id=playlists.spotify_id)=1"
    ),
    # Jobs finalized before the outbox columns existed carry meta.finalized_ts.
    ("jobs", "finalize_state"): (
        "UPDATE jobs SET finalize_state='done'"
        " WHERE json_valid(meta) AND json_extract(meta, '$.finalized_ts') IS NOT NULL"
    ),
}


def _missing_columns(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """The columns existing tables lack. A missing table is not here: the tables step
    creates it whole."""
    cols_by_table: dict[str, set[str]] = {}
    missing = []
    for table, col, col_def in _COLUMN_MIGRATIONS:
        if table not in cols_by_table:
            cols_by_table[table] = {
                r[1] for r in conn.execute(f"PRAGMA table_info({table})")
            }
        if cols_by_table[table] and col not in cols_by_table[table]:
            missing.append((table, col, col_def))
    return missing


def _add_columns(conn: sqlite3.Connection) -> None:
    for table, col, col_def in _missing_columns(conn):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
        backfill = _COLUMN_BACKFILLS.get((table, col))
        if backfill:
            conn.execute(backfill)


class SchemaUpgradeError(RuntimeError):
    """The state DB needs a schema upgrade this SQLite cannot run."""


def _has_legacy_source(conn: sqlite3.Connection) -> bool:
    return "source" in {r[1] for r in conn.execute("PRAGMA table_info(wants)")}


# The old code logged each program action as one of these (the program's kind in each).
# Automation events are never pruned, so the last of them is the program's state.
_LEGACY_PROGRAM_ACTIONS = (
    "{} paused (%",
    "{} resumed (%",
    "{} CLEARED via ui (%",
    "source '{}' CLEARED via ui:%",
)


def _paused_by_legacy(conn: sqlite3.Connection, kind: str) -> bool:
    """Whether the old code's last Pause, Resume or Clear of the program was a Pause."""
    patterns = [p.format(kind) for p in _LEGACY_PROGRAM_ACTIONS]
    row = conn.execute(
        "SELECT detail FROM events WHERE kind = 'automation' AND ("
        + " OR ".join("detail LIKE ?" for _ in patterns)
        + ") ORDER BY id DESC LIMIT 1",
        patterns,
    ).fetchone()
    return row is not None and row[0].startswith(f"{kind} paused (")


# The old code logged forgetting a playlist as this, the name as its repr.
_LEGACY_FORGET = re.compile(r"playlist (.+) forgotten via ui \(")


class _LegacySources:
    """What the legacy labels resolve against, read once: playlists by name, artists by
    name, the playlists holding each album, the programs the old code left paused, and
    the playlists it forgot."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.playlists = conn.execute(
            "SELECT spotify_id, name, hunt FROM playlists ORDER BY rowid"
        ).fetchall()
        self.hunted = {p["spotify_id"] for p in self.playlists if p["hunt"]}
        self.paused_programs = {k for k in domain.PROGRAM_KINDS if _paused_by_legacy(conn, k)}
        self.forgotten = {
            m.group(1)
            for (detail,) in conn.execute(
                "SELECT detail FROM events WHERE kind = 'automation'"
                " AND detail LIKE 'playlist % forgotten via ui (%'"
            )
            if (m := _LEGACY_FORGET.match(detail))
        }
        self.artists: dict[str, list[str]] = {}
        for mbid, name in conn.execute("SELECT mbid, name FROM artists ORDER BY rowid"):
            self.artists.setdefault(name, []).append(mbid)
        self.holding: dict[str, set[str]] = {}
        for pid, album_id in conn.execute(
            "SELECT DISTINCT pt.playlist_id, t.album_id FROM sp_playlist_tracks pt"
            " JOIN sp_tracks t ON t.track_id = pt.track_id"
        ):
            self.holding.setdefault(album_id, set()).add(pid)

    def label_links(self, want: sqlite3.Row, kind: str, name: str) -> list[tuple[str, str, str]]:
        """``(kind, ref, name)`` links for the source a want's legacy label names. A label
        naming no current source keeps ref '', which no source matches. One naming no
        current playlist names a renamed one, the playlist holding the album, unless the
        old code forgot a playlist of that name."""
        holding = self.holding.get(want["spotify_album_id"], set())
        refs = [("", name)]
        if kind == "playlist":
            named = [p for p in self.playlists if p["name"] == name]
            found = [p for p in named if p["spotify_id"] in holding] or named
            if not found and repr(name) not in self.forgotten:
                found = [p for p in self.playlists if p["spotify_id"] in holding]
            refs = [(p["spotify_id"], p["name"]) for p in found] or refs
        elif kind in domain.ARTIST_SOURCE_KINDS:
            artist = name if kind == "release" else want["artist"]
            refs = [(mbid, name) for mbid in self.artists.get(artist, [])] or refs
        return [(kind, ref, ref_name) for ref, ref_name in refs]

    def hunted_holders(self, want: sqlite3.Row) -> list[tuple[str, str, str]]:
        """Playlist links for every hunted playlist holding the album: the label kept
        only the first source that wanted it."""
        holding = self.holding.get(want["spotify_album_id"], set())
        return [
            ("playlist", p["spotify_id"], p["name"])
            for p in self.playlists
            if p["spotify_id"] in self.hunted and p["spotify_id"] in holding
        ]

    def hunts_any(self, links: list[tuple[str, str, str]]) -> bool:
        """Whether one of ``links`` is a playlist that hunts."""
        return any(ref in self.hunted for _, ref, _ in links)


# Notes the old code gave explicit skips (user drops, blocklist). A skipped want without
# one, and not parked by a removal job, was parked by its source being turned off.
_LEGACY_SKIP_NOTES = ("dropped via ui", "dropped via spotify tab", "blocked")


def _parked_by_its_source(want: sqlite3.Row) -> bool:
    return (
        want["status"] == "skipped"
        and want["parked_prev_status"] == ""
        and want["note"] not in _LEGACY_SKIP_NOTES
    )


# Marks the old code left on a want the user asked for: a Retry, a re-request, or the
# operator priority of a library request.
_LEGACY_REQUEST_NOTES = ("retry forced via ui", "re-requested")


def _asked_for_by_user(want: sqlite3.Row) -> bool:
    return (
        want["note"] in _LEGACY_REQUEST_NOTES
        or want["priority"] <= domain.PRIORITY_OPERATOR
    )


def _rekey_by_title(conn: sqlite3.Connection, wants: list[sqlite3.Row]) -> None:
    """Key each want asked for by name by its title (``domain.manual_key``), in one step,
    whatever order the wants were made in and whatever keys they hold. Of wants whose
    titles share one key, the one already holding it keeps it, otherwise the first made;
    each other is a duplicate and gets an inert key, which ``manual_key`` never makes (it
    has a ``#``), so it is listed and handled by id but no title reaches it."""
    by_name = [w for w in wants if w["spotify_album_id"].startswith(domain.MANUAL_KEY_PREFIX)]
    new = {w["id"]: domain.manual_key(w["artist"], w["album"]) for w in by_name}
    keeper: dict[str, int] = {}
    for w in sorted(by_name, key=lambda w: (w["spotify_album_id"] != new[w["id"]], w["id"])):
        keeper.setdefault(new[w["id"]], w["id"])
    final = [(key if keeper[key] == wid else f"{key}#{wid}", wid) for wid, key in new.items()]
    # Every old key is freed first, so no final key meets one still held.
    conn.executemany("UPDATE wants SET spotify_album_id = ? WHERE id = ?", [(f"#{wid}", wid) for _, wid in final])
    conn.executemany("UPDATE wants SET spotify_album_id = ? WHERE id = ?", final)


def _migrate_want_sources(conn: sqlite3.Connection) -> None:
    """Replace the legacy ``wants.source`` label (first writer wins, keyed by display
    name) with ``want_sources`` links and backfill each want's album identity
    (``ident_rgid``, ``ident_names``), keeping what the old code hunted:

    - A program whose last action was Pause is paused, and the wants that Pause parked
      return to ``wanted``, idle; so do the parks of a hunt-off or forgotten playlist.
    - The old code hunted every wanted want. One no source would hunt now keeps hunting
      as the user's own (``manual``) where the user asked for it: a pick from a playlist
      that does not hunt (picks carried the playlist's label), or a paused program's want
      the user requested or retried. A reseed or failed grab of a paused program waits
      for resume; a release of an artist no longer followed is not hunted (ACQ-10).
    - The old code keyed an album asked for by name without its edition, so an edition
      held its plain title's key. Each is keyed by its title now (``_rekey_by_title``).

    One-way: the runner backs the DB up first. It is needed while the column exists,
    and drops it."""
    legacy = _LegacySources(conn)
    conn.executemany(
        "INSERT OR IGNORE INTO paused_programs (kind, paused_ts) VALUES (?, ?)",
        [(kind, int(time.time())) for kind in sorted(legacy.paused_programs)],
    )
    wants = conn.execute(
        "SELECT id, spotify_album_id, artist, album, source, status, note,"
        " parked_prev_status, priority FROM wants ORDER BY id"
    ).fetchall()
    revive: list[int] = []
    keep_hunting: list[int] = []
    for want in wants:
        kind, name = domain.split_source_label(want["source"])
        own = legacy.label_links(want, kind, name)
        links = own + legacy.hunted_holders(want)
        conn.executemany(
            "INSERT OR IGNORE INTO want_sources (want_id, kind, ref, name) VALUES (?,?,?,?)",
            [(want["id"], *link) for link in links],
        )
        rgid, names = domain.AlbumIdentity.stored(want["spotify_album_id"], want["artist"], want["album"])
        conn.execute(
            "UPDATE wants SET ident_rgid = ?, ident_names = ? WHERE id = ?", (rgid, names, want["id"])
        )
        if kind in domain.PROGRAM_KINDS:
            revivable = kind in legacy.paused_programs
            keep = revivable and _asked_for_by_user(want)
        elif kind == "playlist":
            # Hunt off parked only the wants of the playlist turned off: a skip on a
            # playlist of its own that still hunts was a Clear or a drop.
            keep = not legacy.hunts_any(links)
            revivable = not legacy.hunts_any(own)
        else:
            continue
        if keep and want["status"] == "wanted":
            keep_hunting.append(want["id"])
        elif revivable and _parked_by_its_source(want):
            revive.append(want["id"])
    conn.executemany("UPDATE wants SET status = 'wanted' WHERE id = ?", [(i,) for i in revive])
    _rekey_by_title(conn, wants)
    conn.executemany(
        "INSERT OR IGNORE INTO want_sources (want_id, kind, ref, name) VALUES (?, 'manual', '', '')",
        [(i,) for i in keep_hunting],
    )
    conn.execute("ALTER TABLE wants DROP COLUMN source")


def is_busy(exc: BaseException) -> bool:
    """True when *exc* is SQLite's BUSY: another connection held the write lock past
    busy_timeout, so the same statement may succeed on a retry. LOCKED is not busy:
    huntarr shares no cache, so it is a conflict on one connection that a retry repeats."""
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    return isinstance(exc, sqlite3.OperationalError) and code == sqlite3.SQLITE_BUSY


def inserted_id(cur: sqlite3.Cursor) -> int:
    """The rowid of the row the INSERT just run on *cur* added."""
    rowid = cur.lastrowid
    if rowid is None:
        raise sqlite3.InterfaceError("the statement inserted no row")
    return rowid


# The removal finalizer's old ledger beside the job outbox: a meta row per finalized job.
_LEGACY_FINALIZED_GLOB = "library_job_finalized:*"


def _has_legacy_finalizations(conn: sqlite3.Connection) -> bool:
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
    return bool(has_meta) and bool(
        conn.execute("SELECT 1 FROM meta WHERE key GLOB ? LIMIT 1", (_LEGACY_FINALIZED_GLOB,)).fetchone()
    )


def _fold_legacy_finalizations(conn: sqlite3.Connection) -> None:
    """Mark done each pending job the old ledger finalized, so its finalizer never runs
    again, then drop the ledger: the outbox is the one record of a finalized job."""
    conn.execute(
        "UPDATE jobs SET finalize_state='done' WHERE finalize_state='pending'"
        " AND id IN (SELECT substr(key, instr(key, ':') + 1) FROM meta WHERE key GLOB ?)",
        (_LEGACY_FINALIZED_GLOB,),
    )
    conn.execute("DELETE FROM meta WHERE key GLOB ?", (_LEGACY_FINALIZED_GLOB,))


@dataclass(frozen=True)
class _Migration:
    """One step of the state DB's upgrade path.

    ``needed`` reads whether the step has work left on the DB as it stands, whatever its
    age, an empty file included; no earlier step's work makes it needed. ``apply`` does
    that work inside the runner's transaction. A ``backup`` step changes what no later
    open can rebuild: the runner first copies the DB to ``<db>.pre-<name>``.
    ``min_sqlite`` is the oldest SQLite that can apply the step."""

    name: str
    needed: Callable[[sqlite3.Connection], bool]
    apply: Callable[[sqlite3.Connection], None]
    backup: bool = False
    min_sqlite: tuple[int, ...] = ()


# In order: every table exists before a column backfill reads it, a legacy table gains
# its columns before they are indexed, and the data steps find the schema complete.
_MIGRATIONS: tuple[_Migration, ...] = (
    _Migration("tables", lambda conn: bool(_absent(conn, _TABLES)), lambda conn: _create(conn, _TABLES)),
    _Migration("columns", lambda conn: bool(_missing_columns(conn)), _add_columns),
    _Migration("indexes", lambda conn: bool(_absent(conn, _INDEXES)), lambda conn: _create(conn, _INDEXES)),
    _Migration("want-sources", _has_legacy_source, _migrate_want_sources,
               backup=True, min_sqlite=(3, 35)),   # DROP COLUMN
    _Migration("finalization-ledger", _has_legacy_finalizations, _fold_legacy_finalizations),
)


def _pending(conn: sqlite3.Connection) -> list[_Migration]:
    return [step for step in _MIGRATIONS if step.needed(conn)]


def _refuse_unsupported(conn: sqlite3.Connection) -> None:
    """Refuse, before any change (the switch to WAL is one), an upgrade this SQLite
    cannot run."""
    found = sqlite3.sqlite_version_info
    for step in _MIGRATIONS:
        if found < step.min_sqlite and step.needed(conn):
            raise SchemaUpgradeError(
                f"huntarr's schema upgrade needs SQLite ≥ {'.'.join(map(str, step.min_sqlite))}"
                f" (found {'.'.join(map(str, found))}); use the Docker image or a newer platform"
            )


def _back_up(path: Path, step: _Migration) -> None:
    """Copy the DB to ``<db>.pre-<step>`` unless that file exists. The runner calls it
    under the write lock and before its first change, so the copy is the DB before the
    upgrade, and a concurrent opener waits, then finds it made."""
    backup = path.with_name(f"{path.name}.pre-{step.name}")
    if not backup.exists():
        backup_sqlite(path, backup)


def _upgrade(conn: sqlite3.Connection, path: Path) -> None:
    """Apply the needed steps of ``_MIGRATIONS``, in order, in one write transaction.

    Double-checked: the checks first run without a lock, so opening an up-to-date DB
    never waits on a busy writer. Otherwise they run again under ``BEGIN IMMEDIATE``,
    as another process may have upgraded the DB meanwhile. A crash at any point leaves
    the DB as it was, and the next open redoes the whole upgrade."""
    if not _pending(conn):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        pending = _pending(conn)
        for step in pending:
            if step.backup:
                _back_up(path, step)
        for step in pending:
            step.apply(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _connect_rw(path: Path, timeout: float) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=timeout)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {max(0, int(timeout * 1000))}")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn
    except Exception:
        conn.close()
        raise


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _enable_wal(conn: sqlite3.Connection, timeout: float) -> None:
    """Switch a new database to WAL. The switch needs an exclusive lock, and
    when two processes create the file at once SQLite can refuse it at once
    (SQLITE_BUSY without consulting busy_timeout), so retry until *timeout*."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def open_huntarr_db(path: Path, timeout: float = 30.0) -> sqlite3.Connection:
    """Open ``huntarr.db`` with WAL, foreign keys and busy_timeout, upgrading its
    schema (``_upgrade``) once per DB inode per process, thread-safely."""
    path = Path(path)
    key = str(path.resolve())
    with _SCHEMA_LOCK:
        ident = _file_identity(path)
        needs_init = ident is None or _INITIALIZED.get(key) != ident
        if needs_init:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = _connect_rw(path, timeout)
            try:
                _refuse_unsupported(conn)
                _enable_wal(conn, timeout)
                _upgrade(conn, path)
            except Exception:
                conn.close()
                raise
            new_ident = _file_identity(path)
            if new_ident is not None:
                _INITIALIZED[key] = new_ident
            return conn
    return _connect_rw(path, timeout)


def open_readonly_db(path: Path, timeout: float = 15.0) -> sqlite3.Connection:
    """Open an existing SQLite DB strictly read-only (``mode=ro``, ``query_only=ON``)."""
    abs_path = Path(os.path.abspath(os.fspath(path)))
    uri = abs_path.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {max(0, int(timeout * 1000))}")
        conn.execute("PRAGMA query_only = ON")
        return conn
    except Exception:
        conn.close()
        raise


def backup_sqlite(src_path: Path, dst_path: Path, timeout: float = 30.0) -> Path:
    """Create an atomic consistent SQLite backup of *src_path* at *dst_path*."""
    src_path = Path(src_path)
    dst_path = Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.parent / f".{dst_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"

    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        src = open_readonly_db(src_path, timeout=timeout)
        dst = sqlite3.connect(tmp, timeout=timeout)
        src.backup(dst)
        dst.close()
        dst = None
        src.close()
        src = None
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dst_path)
    except Exception:
        if dst is not None:
            with contextlib.suppress(sqlite3.Error):
                dst.close()
        if src is not None:
            with contextlib.suppress(sqlite3.Error):
                src.close()
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise

    return dst_path


def _is_backup_file(p: Path) -> bool:
    name = p.name
    return (
        ((name.startswith("huntarr_") or name.startswith("hunter_")) and name.endswith(".db"))
        or ((name.startswith("huntarr.db.") or name.startswith("hunter.db.")) and name.endswith(".manual"))
    )


def prune_backups(
    backup_dir: Path,
    keep_days: int = 14,
    *,
    keep_min: int = 1,
) -> int:
    """Prune daily and manual huntarr.db backups older than *keep_days*,
    always preserving at least the *keep_min* newest snapshots."""
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return 0
    files: list[tuple[float, Path]] = []
    for p in backup_dir.iterdir():
        if not p.is_file() or not _is_backup_file(p):
            continue
        try:
            files.append((p.stat().st_mtime, p))
        except OSError:
            continue
    files.sort(key=lambda item: item[0], reverse=True)
    cutoff = time.time() - max(0, keep_days) * 86_400
    removed = 0
    for idx, (mtime, p) in enumerate(files):
        if idx < keep_min:
            continue
        if mtime < cutoff:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def reset_schema_cache(path: Path | None = None) -> None:
    """Clear the process-wide initialized DB path cache (for tests)."""
    with _SCHEMA_LOCK:
        if path is None:
            _INITIALIZED.clear()
        else:
            _INITIALIZED.pop(str(Path(path).resolve()), None)


__all__ = [
    "SchemaUpgradeError",
    "backup_sqlite",
    "inserted_id",
    "is_busy",
    "open_huntarr_db",
    "open_readonly_db",
    "prune_backups",
    "reset_schema_cache",
]
