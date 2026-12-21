-- Music Scout state DB schema at commit f3384de (music_scout/db.py _SCHEMA, verbatim): the
-- last schema with the legacy wants.source label. Legacy-upgrade tests build from it.
CREATE TABLE IF NOT EXISTS wants (
    id INTEGER PRIMARY KEY,
    spotify_album_id TEXT UNIQUE NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    year INTEGER NOT NULL DEFAULT 0,
    track_count INTEGER,
    source TEXT NOT NULL,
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
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wants_status ON wants(status);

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
