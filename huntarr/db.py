"""Centralized SQLite connection, schema initialization, RO handles, and backups.

Layer 1 — imports stdlib and ``huntarr.domain`` only.
"""
from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import time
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
    gen INTEGER NOT NULL DEFAULT 0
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
    gen INTEGER NOT NULL DEFAULT 0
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
    origin TEXT NOT NULL DEFAULT 'ui'
);
CREATE INDEX IF NOT EXISTS idx_jobs_started ON jobs(started_ts DESC);
"""

# Created after the column migrations, which add the identity columns to legacy wants.
_WANTS_IDENT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_wants_ident_rgid ON wants(ident_rgid)",
    "CREATE INDEX IF NOT EXISTS idx_wants_ident_names ON wants(ident_names)",
)

# Per-column idempotent migrations for existing huntarr.db instances.
_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("wants", "search_misses", "INTEGER NOT NULL DEFAULT 0"),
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
    ("sp_tracks", "album_artist", "TEXT NOT NULL DEFAULT ''"),
)


def _migrate_columns(conn: sqlite3.Connection) -> None:
    cols_by_table: dict[str, set[str]] = {}
    for table, col, col_def in _COLUMN_MIGRATIONS:
        if table not in cols_by_table:
            cols_by_table[table] = {
                r[1] for r in conn.execute(f"PRAGMA table_info({table})")
            }
        if col not in cols_by_table[table]:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
            cols_by_table[table].add(col)


def _legacy_source_refs(
    conn: sqlite3.Connection, want: sqlite3.Row, kind: str, name: str
) -> list[tuple[str, str]]:
    """Resolve a legacy name-keyed source label to stable ``(ref, name)`` links."""
    if kind == "playlist":
        rows = conn.execute(
            "SELECT spotify_id, name, EXISTS ("
            "  SELECT 1 FROM sp_playlist_tracks pt JOIN sp_tracks t ON t.track_id = pt.track_id"
            "  WHERE pt.playlist_id = playlists.spotify_id AND t.album_id = ?) AS holds"
            " FROM playlists WHERE name = ? ORDER BY rowid",
            (want["spotify_album_id"], name),
        ).fetchall()
        holding = [r for r in rows if r["holds"]] or rows
        return [(r["spotify_id"], r["name"]) for r in holding]
    if kind in ("release", "drop"):
        artist = name if kind == "release" else want["artist"]
        rows = conn.execute(
            "SELECT mbid FROM artists WHERE name = ? ORDER BY rowid", (artist,)
        ).fetchall()
        return [(r["mbid"], name) for r in rows]
    return []


# Notes the old code gave explicit skips (user drops, blocklist). Any other skipped want
# on a source the old code parked was parked by it, or bulk-dropped, which its resume
# brought back alike.
_LEGACY_SKIP_NOTES = ("dropped via ui", "dropped via spotify tab", "blocked")


def _has_legacy_source(conn: sqlite3.Connection) -> bool:
    return "source" in {r[1] for r in conn.execute("PRAGMA table_info(wants)")}


def _migrate_want_sources(conn: sqlite3.Connection) -> None:
    """Replace the legacy ``wants.source`` label (first writer wins, keyed by display
    name) with ``want_sources`` links and backfill each want's album identity
    (``ident_rgid``, ``ident_names``). Idempotent: it runs while the column exists and
    drops it, under the write lock, so concurrent openers wait and then find nothing to
    do. The caller commits."""
    if not _has_legacy_source(conn):
        return
    conn.execute("BEGIN IMMEDIATE")
    if not _has_legacy_source(conn):
        return
    for want in conn.execute(
        "SELECT id, spotify_album_id, artist, album, year, source FROM wants ORDER BY id"
    ).fetchall():
        kind, name = domain.split_source_label(want["source"])
        for ref, ref_name in _legacy_source_refs(conn, want, kind, name) or [("", name)]:
            conn.execute(
                "INSERT OR IGNORE INTO want_sources (want_id, kind, ref, name) VALUES (?,?,?,?)",
                (want["id"], kind, ref, ref_name),
            )
        ident = domain.AlbumIdentity.of(
            want["spotify_album_id"], want["artist"], want["album"], want["year"]
        )
        conn.execute(
            "UPDATE wants SET ident_rgid = ?, ident_names = ? WHERE id = ?",
            (ident.rgid, ident.names, want["id"]),
        )
    # The label kept only the first playlist; every hunted playlist holding the album wants it.
    conn.execute(
        "INSERT OR IGNORE INTO want_sources (want_id, kind, ref, name)"
        " SELECT DISTINCT w.id, 'playlist', p.spotify_id, p.name FROM wants w"
        " JOIN sp_tracks t ON t.album_id = w.spotify_album_id"
        " JOIN sp_playlist_tracks pt ON pt.track_id = t.track_id"
        " JOIN playlists p ON p.spotify_id = pt.playlist_id AND p.hunt = 1"
        " ORDER BY w.id"
    )
    # Wants the old code parked (playlist hunt off or forgotten, gapfill/upgrade program
    # paused) get the park note, so turning their source back on still returns them.
    # Explicit skips keep theirs, as do a removal job's parks, which it restores by.
    conn.execute(
        "UPDATE wants SET note = ? WHERE status = 'skipped' AND parked_prev_status = ''"
        f" AND note NOT IN ({','.join('?' * len(_LEGACY_SKIP_NOTES))}) AND EXISTS ("
        " SELECT 1 FROM want_sources s WHERE s.want_id = wants.id AND ("
        "  s.kind IN ('gapfill', 'upgrade') OR (s.kind = 'playlist' AND NOT EXISTS"
        "   (SELECT 1 FROM playlists p WHERE p.spotify_id = s.ref AND p.hunt = 1))))",
        (domain.SOURCE_PARK_NOTE, *_LEGACY_SKIP_NOTES),
    )
    conn.execute("ALTER TABLE wants DROP COLUMN source")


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


def open_huntarr_db(path: Path, timeout: float = 30.0) -> sqlite3.Connection:
    """Open ``huntarr.db`` with WAL, foreign keys, busy_timeout, and one-time
    thread-safe DDL + per-column idempotent migrations per DB inode per process."""
    path = Path(path)
    key = str(path.resolve())
    with _SCHEMA_LOCK:
        ident = _file_identity(path)
        needs_init = ident is None or _INITIALIZED.get(key) != ident
        if needs_init:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = _connect_rw(path, timeout)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(_SCHEMA)
                _migrate_columns(conn)
                _migrate_want_sources(conn)
                for ddl in _WANTS_IDENT_INDEXES:
                    conn.execute(ddl)
                conn.commit()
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
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dst_path)
    except Exception:
        if dst is not None:
            try:
                dst.close()
            except sqlite3.Error:
                pass
        if src is not None:
            try:
                src.close()
            except sqlite3.Error:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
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
    "backup_sqlite",
    "open_huntarr_db",
    "open_readonly_db",
    "prune_backups",
    "reset_schema_cache",
]
