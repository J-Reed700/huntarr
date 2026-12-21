"""Shared read-only Navidrome SQLite helpers, schema detection, and owned-oracle.

Layer 2 — strictly read-only SQLite access to ``navidrome.db`` (WAL-safe).
Inspects ``PRAGMA table_info`` at query time so both modern Navidrome (0.55+
with ``tags`` JSON, ``folder``, ``library``, ``missing``, ``bit_depth``,
``codec``) and older Navidrome schemas work cleanly without crashing.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from music_scout.core.domain import LOSSLESS_SQL, container_to_host_path, resolve_under
from music_scout.core.ports import AlbumSnapshotRecord
from music_scout.data.library.backends.base import IndexedLibraryOracle
from music_scout.infra.db import open_readonly_db

_COVER_CANDIDATES = (
    "cover.jpg",
    "cover.jpeg",
    "cover.png",
    "cover.webp",
    "folder.jpg",
    "folder.jpeg",
    "folder.png",
    "front.jpg",
    "front.png",
)


@dataclass(frozen=True)
class NavidromeSchema:
    """Detected Navidrome SQLite column/table capabilities for schema-safe SQL."""

    album_cols: frozenset[str]
    mf_cols: frozenset[str]
    has_folder: bool
    has_library: bool

    @classmethod
    def detect(cls, conn: sqlite3.Connection) -> NavidromeSchema:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        album_cols = (
            frozenset(r[1] for r in conn.execute("PRAGMA table_info(album)").fetchall())
            if "album" in tables
            else frozenset()
        )
        mf_cols = (
            frozenset(
                r[1] for r in conn.execute("PRAGMA table_info(media_file)").fetchall()
            )
            if "media_file" in tables
            else frozenset()
        )
        return cls(
            album_cols=album_cols,
            mf_cols=mf_cols,
            has_folder="folder" in tables,
            has_library="library" in tables,
        )

    # --- Predicate & column expressions ------------------------------------
    def album_live(self, alias: str = "a") -> str:
        return f"COALESCE({alias}.missing, 0) = 0" if "missing" in self.album_cols else "1"

    def mf_live(self, alias: str = "mf") -> str:
        return f"COALESCE({alias}.missing, 0) = 0" if "missing" in self.mf_cols else "1"

    def album_genre(self, alias: str = "a") -> str:
        if "tags" in self.album_cols:
            return f"COALESCE(NULLIF({alias}.genre, ''), json_extract({alias}.tags, '$.genre[0].value'), '')"
        return f"COALESCE({alias}.genre, '')"

    def mf_genre(self, alias: str = "mf") -> str:
        if "tags" in self.mf_cols:
            return f"COALESCE(NULLIF({alias}.genre, ''), json_extract({alias}.tags, '$.genre[0].value'), '')"
        return f"COALESCE({alias}.genre, '')"

    def album_label(self, alias: str = "a") -> str:
        if "tags" in self.album_cols:
            return f"COALESCE(json_extract({alias}.tags, '$.recordlabel[0].value'), '')"
        return "''"

    def album_country(self, alias: str = "a") -> str:
        if "tags" in self.album_cols:
            return f"COALESCE(json_extract({alias}.tags, '$.releasecountry[0].value'), '')"
        return "''"

    def album_status(self, alias: str = "a") -> str:
        if "tags" in self.album_cols:
            return f"COALESCE(json_extract({alias}.tags, '$.releasestatus[0].value'), '')"
        return "''"

    def album_year(self, alias: str = "a") -> str:
        if "max_year" in self.album_cols and "min_year" in self.album_cols:
            return f"COALESCE(NULLIF({alias}.max_year, 0), {alias}.min_year, 0)"
        if "max_year" in self.album_cols:
            return f"COALESCE({alias}.max_year, 0)"
        return "0"

    def album_orig_year(self, alias: str = "a") -> str:
        if "max_original_year" in self.album_cols and "min_original_year" in self.album_cols:
            return f"COALESCE(NULLIF({alias}.max_original_year, 0), {alias}.min_original_year, 0)"
        return "0"

    def album_rgid(self, alias: str = "a") -> str:
        if "mbz_release_group_id" in self.album_cols:
            return f"COALESCE({alias}.mbz_release_group_id, '')"
        return "''"

    def album_mbid(self, alias: str = "a") -> str:
        if "mbz_album_id" in self.album_cols:
            return f"COALESCE({alias}.mbz_album_id, '')"
        return "''"

    def album_artist_mbid(self, alias: str = "a") -> str:
        if "mbz_album_artist_id" in self.album_cols:
            return f"COALESCE({alias}.mbz_album_artist_id, '')"
        return "''"

    def album_type(self, alias: str = "a") -> str:
        if "mbz_album_type" in self.album_cols:
            return f"COALESCE({alias}.mbz_album_type, '')"
        return "''"

    def album_disambig(self, alias: str = "a") -> str:
        if "mbz_album_comment" in self.album_cols:
            return f"COALESCE({alias}.mbz_album_comment, '')"
        return "''"

    def album_catalognum(self, alias: str = "a") -> str:
        if "catalog_num" in self.album_cols:
            return f"COALESCE({alias}.catalog_num, '')"
        return "''"

    def album_sort_artist(self, alias: str = "a") -> str:
        if "sort_album_artist_name" in self.album_cols:
            return f"COALESCE({alias}.sort_album_artist_name, '')"
        return "''"

    def album_has_art(self, alias: str = "a") -> str:
        emb = f"({alias}.embed_art_path IS NOT NULL AND {alias}.embed_art_path != '')"
        if self.has_folder and "folder_ids" in self.album_cols:
            return (
                f"CASE WHEN {emb}"
                f" OR EXISTS (SELECT 1 FROM folder _f"
                f"   WHERE _f.id = json_extract({alias}.folder_ids, '$[0]')"
                f"     AND _f.image_files IS NOT NULL"
                f"     AND _f.image_files != ''"
                f"     AND _f.image_files != '[]') THEN 1 ELSE 0 END"
            )
        return f"CASE WHEN {emb} THEN 1 ELSE 0 END"

    def album_added_ts(self, alias: str = "a") -> str:
        if "created_at" in self.album_cols:
            return f"COALESCE(CAST(strftime('%s', substr({alias}.created_at, 1, 19)) AS INTEGER), 0)"
        return "0"

    def mf_added_ts(self, alias: str = "mf") -> str:
        if "created_at" in self.mf_cols:
            return f"COALESCE(CAST(strftime('%s', substr({alias}.created_at, 1, 19)) AS INTEGER), 0)"
        return "0"

    def mf_mtime_ts(self, alias: str = "mf") -> str:
        if "updated_at" in self.mf_cols:
            return f"COALESCE(CAST(strftime('%s', substr({alias}.updated_at, 1, 19)) AS INTEGER), 0)"
        return "0"

    def mf_format(self, alias: str = "mf") -> str:
        if "codec" in self.mf_cols:
            return (
                f"UPPER(CASE"
                f" WHEN COALESCE({alias}.codec, '') != '' THEN {alias}.codec"
                f" WHEN LOWER(COALESCE({alias}.suffix, '')) = 'aif' THEN 'AIFF'"
                f" ELSE COALESCE({alias}.suffix, '') END)"
            )
        return (
            f"UPPER(CASE"
            f" WHEN LOWER(COALESCE({alias}.suffix, '')) = 'aif' THEN 'AIFF'"
            f" ELSE COALESCE({alias}.suffix, '') END)"
        )

    def mf_lossless(self, alias: str = "mf") -> str:
        return f"({self.mf_format(alias)}) IN {LOSSLESS_SQL}"

    def mf_tracktotal(self, alias: str = "mf") -> str:
        if "tags" in self.mf_cols:
            return f"CAST(COALESCE(json_extract({alias}.tags, '$.tracktotal[0].value'), 0) AS INTEGER)"
        return "0"

    def mf_disctotal(self, alias: str = "mf") -> str:
        if "tags" in self.mf_cols:
            return f"CAST(COALESCE(json_extract({alias}.tags, '$.disctotal[0].value'), 0) AS INTEGER)"
        return "0"

    def mf_disctotal_agg(self, alias: str = "mf") -> str:
        if "tags" in self.mf_cols:
            return (
                f"MAX(COALESCE(MAX({self.mf_disctotal(alias)}), 0),"
                f"    COALESCE(MAX(NULLIF({alias}.disc_number, 0)), 1))"
            )
        return f"COALESCE(MAX(NULLIF({alias}.disc_number, 0)), 1)"

    def mf_bitdepth(self, alias: str = "mf") -> str:
        return f"COALESCE({alias}.bit_depth, 0)" if "bit_depth" in self.mf_cols else "0"

    def mf_samplerate(self, alias: str = "mf") -> str:
        return f"COALESCE({alias}.sample_rate, 0)" if "sample_rate" in self.mf_cols else "0"

    def mf_channels(self, alias: str = "mf") -> str:
        return f"COALESCE({alias}.channels, 0)" if "channels" in self.mf_cols else "0"

    def mf_bpm(self, alias: str = "mf") -> str:
        return f"COALESCE({alias}.bpm, 0)" if "bpm" in self.mf_cols else "0"

    def mf_key(self, alias: str = "mf") -> str:
        if "tags" in self.mf_cols:
            return f"COALESCE(json_extract({alias}.tags, '$.key[0].value'), '')"
        return "''"

    def mf_mb_trackid(self, alias: str = "mf") -> str:
        if "mbz_recording_id" in self.mf_cols:
            return f"COALESCE({alias}.mbz_recording_id, '')"
        return "''"

    def mf_mb_albumid(self, alias: str = "mf") -> str:
        if "mbz_album_id" in self.mf_cols:
            return f"COALESCE({alias}.mbz_album_id, '')"
        return "''"

    def mf_comment(self, alias: str = "mf") -> str:
        return f"COALESCE({alias}.comment, '')" if "comment" in self.mf_cols else "''"

    def mf_has_lyrics(self, alias: str = "mf") -> str:
        if "lyrics" in self.mf_cols:
            return (
                f"CASE WHEN {alias}.lyrics IS NOT NULL"
                f" AND {alias}.lyrics != '' AND {alias}.lyrics != '[]' THEN 1 ELSE 0 END"
            )
        return "0"

    def mf_library_id(self, alias: str = "mf") -> str:
        return f"COALESCE({alias}.library_id, 0)" if "library_id" in self.mf_cols else "0"

    def album_library_id(self, alias: str = "a") -> str:
        return f"COALESCE({alias}.library_id, 0)" if "library_id" in self.album_cols else "0"

    def album_totals_subquery(self, extra_mf_where: str = "") -> str:
        """Schema-safe ``LEFT JOIN (...) _at ON _at.album_id = a.id`` exposing
        disc-aware ``_at.expected_tracks``."""
        live = self.mf_live("mf")
        tt = self.mf_tracktotal("mf")
        dt = self.mf_disctotal("mf")
        extra = f" AND ({extra_mf_where})" if extra_mf_where else ""
        return (
            "LEFT JOIN ("
            "  SELECT album_id,"
            "         CASE WHEN disctotal > 1 AND present_discs > 0 AND present_discs < disctotal THEN"
            "           MAX(known_total,"
            "               (CASE WHEN known_total > 0 THEN known_total ELSE item_count END)"
            "               + (disctotal - present_discs)"
            "                 * MAX(1, CAST(ROUND(1.0 * (CASE WHEN known_total > 0 THEN known_total ELSE item_count END) / present_discs) AS INTEGER)))"
            "         ELSE known_total END AS expected_tracks"
            "  FROM ("
            "    SELECT album_id,"
            "           SUM(disc_total) AS known_total,"
            "           SUM(disc_items) AS item_count,"
            "           COUNT(*) AS present_discs,"
            "           MAX(max_dt) AS disctotal"
            "    FROM ("
            f"      SELECT mf.album_id,"
            f"             COALESCE(NULLIF(mf.disc_number, 0), 1) AS d,"
            f"             COUNT(mf.rowid) AS disc_items,"
            f"             COALESCE(MAX({tt}), 0) AS disc_total,"
            f"             COALESCE(MAX({dt}), 0) AS max_dt"
            f"      FROM media_file mf"
            f"      WHERE mf.album_id IS NOT NULL AND mf.album_id != '' AND {live}{extra}"
            f"      GROUP BY mf.album_id, COALESCE(NULLIF(mf.disc_number, 0), 1)"
            "    )"
            "    GROUP BY album_id"
            "  )"
            ") _at ON _at.album_id = a.id"
        )


def connect(cfg: Any) -> sqlite3.Connection:
    return open_readonly_db(Path(cfg.navidrome_db), timeout=15.0)


def library_path_map(conn: sqlite3.Connection, schema: NavidromeSchema) -> dict[int, str]:
    """Map Navidrome ``library.id -> library.path`` (empty when single-library)."""
    if not schema.has_library:
        return {}
    try:
        return {
            int(r[0]): str(r[1] or "").rstrip("/")
            for r in conn.execute("SELECT id, path FROM library").fetchall()
        }
    except sqlite3.Error:
        return {}


def resolve_media_path(
    cfg: Any,
    raw_path: str | None,
    lib_path: str = "",
) -> str:
    """Resolve a Navidrome relative/absolute path into a container path that maps
    cleanly through ``domain.container_to_host_path(cfg, ...)``."""
    raw = (raw_path or "").strip()
    if not raw or "\x00" in raw:
        return ""
    music_root = Path(cfg.music_root)
    if raw.startswith("/"):
        if container_to_host_path(cfg, raw) is not None:
            return raw
        lp = (lib_path or "").rstrip("/")
        if lp and (raw == lp or raw.startswith(lp + "/")):
            rel = raw[len(lp):].lstrip("/")
            cand = resolve_under(music_root, music_root / rel) if rel else music_root
            if cand is not None:
                return str(cand)
        return raw

    rel = raw.lstrip("/")
    lp = (lib_path or "").rstrip("/")
    if lp:
        joined = f"{lp}/{rel}"
        if container_to_host_path(cfg, joined) is not None:
            return joined
    cand = resolve_under(music_root, music_root / rel)
    return str(cand) if cand is not None else raw


def host_path(cfg: Any, raw_path: str | None, lib_path: str = "") -> Path | None:
    """Resolve a Navidrome path strictly beneath ``cfg.music_root``."""
    mapped = resolve_media_path(cfg, raw_path, lib_path)
    return container_to_host_path(cfg, mapped) if mapped else None


def find_album_art_file(
    cfg: Any,
    conn: sqlite3.Connection,
    schema: NavidromeSchema,
    album_row: sqlite3.Row | dict[str, Any],
    lib_paths: dict[int, str],
) -> Path | None:
    """Locate an on-disk image file for a Navidrome album, strictly under ``cfg.music_root``."""
    row_cols = set(album_row.keys())
    lib_id = int(album_row["library_id"] or 0) if "library_id" in row_cols else 0
    lib_path = lib_paths.get(lib_id, "")

    # 1. Modern Navidrome: folder.image_files via album.folder_ids JSON
    if schema.has_folder and "folder_ids" in row_cols and album_row["folder_ids"]:
        try:
            fids = json.loads(album_row["folder_ids"])
        except (ValueError, TypeError):
            fids = []
        if isinstance(fids, list):
            for fid in fids[:3]:
                frow = conn.execute(
                    "SELECT path, name, image_files FROM folder WHERE id = ?",
                    (fid,),
                ).fetchone()
                if not frow or not frow["image_files"]:
                    continue
                try:
                    imgs = json.loads(frow["image_files"])
                except (ValueError, TypeError):
                    imgs = []
                if not isinstance(imgs, list):
                    continue
                # Prefer cover.*/folder.*/front.* over arbitrary filenames
                def _art_rank(name: str) -> tuple[int, str]:
                    low = name.lower()
                    for idx, pref in enumerate(("cover.", "folder.", "front.")):
                        if low.startswith(pref):
                            return (idx, low)
                    return (99, low)

                folder_parts = [p for p in (frow["path"], frow["name"]) if p]
                folder_rel = "/".join(folder_parts)
                for img in sorted((str(x) for x in imgs if x), key=_art_rank):
                    rel = f"{folder_rel}/{img}" if folder_rel else img
                    hp = host_path(cfg, rel, lib_path)
                    if hp is not None and hp.is_file():
                        return hp

    # 2. Fallback: look for standard cover files alongside embed_art_path (or first track)
    emb = album_row["embed_art_path"] if "embed_art_path" in row_cols else ""
    if emb:
        hp = host_path(cfg, str(emb), lib_path)
        if hp is not None:
            parent = hp.parent
            for cand_name in _COVER_CANDIDATES:
                cand = resolve_under(Path(cfg.music_root), parent / cand_name)
                if cand is not None and cand.is_file():
                    return cand
    return None


def parse_lyrics_text(raw: Any) -> str:
    """Convert Navidrome JSON lyrics (or plain text) into a readable string."""
    if not raw:
        return ""
    s = str(raw).strip()
    if not s or s == "[]":
        return ""
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            lines: list[str] = []
            if isinstance(parsed, list):
                for block in parsed:
                    if isinstance(block, dict):
                        for ln in block.get("line") or []:
                            if isinstance(ln, dict) and ln.get("value"):
                                lines.append(str(ln["value"]))
            if lines:
                return "\n".join(lines)
        except (ValueError, TypeError):
            pass
    return s


class NavidromeLibrary(IndexedLibraryOracle):
    """Read-only owned-library oracle loaded from ``navidrome.db``."""

    def __init__(self, db_path: Path) -> None:
        conn = open_readonly_db(db_path, timeout=15.0)
        try:
            records = self._load_records(conn)
        finally:
            conn.close()
        super().__init__(records)

    @staticmethod
    def _load_records(conn: sqlite3.Connection) -> list[AlbumSnapshotRecord]:
        schema = NavidromeSchema.detect(conn)
        subq = schema.album_totals_subquery()
        ll = schema.mf_lossless("mf")
        a_live = schema.album_live("a")
        mf_live = schema.mf_live("mf")
        rgid = schema.album_rgid("a")

        rows = conn.execute(
            f"SELECT a.rowid, a.album_artist, a.name, {rgid},"
            f"       COUNT(mf.rowid) AS item_count,"
            f"       COALESCE(MAX(_at.expected_tracks), 0) AS tracktotal,"
            f"       SUM(CASE WHEN {ll} THEN 1 ELSE 0 END) AS lossless_count"
            f" FROM album a"
            f" LEFT JOIN media_file mf ON mf.album_id = a.id AND {mf_live}"
            f" {subq}"
            f" WHERE {a_live}"
            f" GROUP BY a.rowid"
        ).fetchall()

        return [
            AlbumSnapshotRecord(
                album_id=int(album_id),
                artist=artist or "",
                album=album or "",
                rgid=rg or "",
                item_count=int(items or 0),
                tracktotal=int(tracktotal or 0),
                lossless_count=int(lossless or 0),
            )
            for album_id, artist, album, rg, items, tracktotal, lossless in rows
        ]


__all__ = [
    "NavidromeLibrary",
    "NavidromeSchema",
    "connect",
    "find_album_art_file",
    "host_path",
    "library_path_map",
    "parse_lyrics_text",
    "resolve_media_path",
]
