"""A tiny beets ``library.db``: one album with one track whose file exists
under the music root. Shared by the tests that need a beets library."""
from __future__ import annotations

import sqlite3
from pathlib import Path


def create_beets_db(db_path: Path, music_root: Path) -> None:
    (music_root / "gnr").mkdir(parents=True, exist_ok=True)
    track_file = music_root / "gnr" / "01.mp3"
    track_file.write_bytes(b"ID3")

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE albums (
                id INTEGER PRIMARY KEY,
                albumartist TEXT,
                albumartist_sort TEXT,
                album TEXT,
                year INTEGER,
                original_year INTEGER,
                genre TEXT,
                albumtype TEXT,
                albumstatus TEXT,
                albumdisambig TEXT,
                catalognum TEXT,
                mb_releasegroupid TEXT,
                mb_albumid TEXT,
                mb_albumartistid TEXT,
                comp INTEGER,
                label TEXT,
                country TEXT,
                artpath BLOB,
                added REAL
            );
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                album_id INTEGER,
                artist TEXT,
                album TEXT,
                albumartist TEXT,
                title TEXT,
                disc INTEGER,
                disctotal INTEGER,
                track INTEGER,
                tracktotal INTEGER,
                length REAL,
                bitrate INTEGER,
                format TEXT,
                samplerate INTEGER,
                bitdepth INTEGER,
                channels INTEGER,
                genre TEXT,
                bpm INTEGER,
                initial_key TEXT,
                mb_trackid TEXT,
                mb_albumid TEXT,
                acoustid_id TEXT,
                acoustid_fingerprint TEXT,
                path BLOB,
                added REAL,
                comments TEXT,
                lyrics TEXT,
                mtime REAL
            );
            """
        )
        conn.execute(
            "INSERT INTO albums (id, albumartist, albumartist_sort, album, year, original_year, "
            "genre, albumtype, albumstatus, albumdisambig, catalognum, mb_releasegroupid, "
            "mb_albumid, mb_albumartistid, comp, label, country, artpath, added) "
            "VALUES (1, 'Guns N'' Roses', 'Guns N'' Roses', 'Appetite', 1987, 1987, 'Rock', "
            "'album', 'Official', '', '', '11111111-1111-4111-8111-111111111111', 'mb-alb-1', "
            "'mb-art-1', 0, 'Geffen', 'US', NULL, 1000.0)"
        )
        conn.execute(
            "INSERT INTO items (id, album_id, artist, album, albumartist, title, disc, disctotal, "
            "track, tracktotal, length, bitrate, format, samplerate, bitdepth, channels, genre, "
            "bpm, initial_key, mb_trackid, mb_albumid, acoustid_id, acoustid_fingerprint, path, "
            "added, comments, lyrics, mtime) "
            "VALUES (1, 1, 'Guns N'' Roses', 'Appetite', 'Guns N'' Roses', 'Welcome', 1, 1, 1, 12, 200.0, "
            "192000, 'MP3', 44100, 16, 2, 'Rock', 120, 'Am', 'mb-t-1', 'mb-alb-1', '', '', ?, "
            "1000.0, '', '', 1000.0)",
            (str(track_file).encode("utf-8"),),
        )
        conn.commit()
    finally:
        conn.close()
