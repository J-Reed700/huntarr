"""Library Studio read-only diagnostic queries (Layer 2).

Strictly read-only SQLite access via ``huntarr.libquery_common``. Computes:
  * Overall Library Health Score (0-100) + 4 pillar subscores + 18 audit buckets
  * Paginated duplicate Release Group editions with recommended canonical keeper
  * Artist hygiene (case/whitespace duplicates & collab ghost candidates)
  * Genre hygiene (junk placeholders, case duplicates, album->track propagation)
"""
from __future__ import annotations

from collections import defaultdict
import os
import re
from typing import Any

from huntarr.config import HuntarrConfig
from huntarr.domain import escape_like
from huntarr.libquery_common import LOSSLESS_EXPR, album_total_subquery, connect, text

_COLLAB_SEP = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring|with|vs\.?|versus)\s+|"
    r"\s*(?:&|\+|×|,|;)\s*|"
    r"\s+x\s+",
    re.IGNORECASE,
)
_GENRE_SEP = re.compile(r"\s*[|;/,]\s*")
_GENRE_JUNK = frozenset({
    "dj", "uk", "ht", "{n", "a}", "<3", "?", "unknown", "other", "misc",
    "genre", "none", "n/a", "various", "80s wedding", "top 40 dossier",
    "music", "general", "tracks", "audio", "electro3",
})
_YEAR_RE = re.compile(r"^[12]\d{3}$")
_URL_RE = re.compile(r"(?:^|\.)www\.|https?://|\.(?:com|org|net|ru|info)\b", re.IGNORECASE)
_BLANK_TITLE_FILE_RE = re.compile(r"^(?:\d{2}-)?\d{2}\s*-\s*\.[A-Za-z0-9]+$")


def _is_junk_genre(val: str) -> bool:
    s = (val or "").strip()
    if not s:
        return False
    for part in _GENRE_SEP.split(s):
        c = part.strip()
        if not c:
            continue
        if c.casefold() in _GENRE_JUNK or _YEAR_RE.match(c) or _URL_RE.search(c) or len(c) < 2:
            return True
    return False


def _pct(bad: int, total: int) -> float:
    if total <= 0:
        return 1.0
    return max(0.0, min(1.0, 1.0 - (bad / total)))


def health_summary(cfg: HuntarrConfig) -> dict[str, Any]:
    """Compute live Library Health Score and categorized metadata/organization counts."""
    conn = connect(cfg)
    try:
        subq = album_total_subquery(conn)
        totals_row = conn.execute(
            "SELECT (SELECT COUNT(*) FROM albums), (SELECT COUNT(*) FROM items),"
            "       (SELECT COUNT(DISTINCT albumartist) FROM albums WHERE COALESCE(TRIM(albumartist),'') != '')"
        ).fetchone()
        n_albums = int(totals_row[0] or 0)
        n_tracks = int(totals_row[1] or 0)
        n_artists = int(totals_row[2] or 0)

        # 1. Identity & verification counts
        id_row = conn.execute(
            "SELECT"
            " (SELECT COUNT(*) FROM albums WHERE COALESCE(mb_albumid,'')=''),"
            " (SELECT COUNT(*) FROM albums WHERE COALESCE(mb_releasegroupid,'')=''),"
            " (SELECT COUNT(*) FROM albums WHERE COALESCE(mb_albumartistid,'')=''),"
            " (SELECT COUNT(*) FROM items WHERE COALESCE(mb_trackid,'')=''),"
            " (SELECT COUNT(*) FROM items WHERE COALESCE(acoustid_id,'')='')"
        ).fetchone()
        missing_mb_album, missing_mb_rg, missing_mb_artist, missing_mb_track, missing_fp = (
            int(x or 0) for x in id_row
        )

        # 2. Core metadata & naming
        meta_row = conn.execute(
            "SELECT"
            " (SELECT COUNT(*) FROM albums WHERE year IS NULL OR year <= 0),"
            " (SELECT COUNT(*) FROM albums WHERE original_year IS NULL OR original_year <= 0),"
            " (SELECT COUNT(*) FROM albums WHERE COALESCE(TRIM(label),'')=''),"
            " (SELECT COUNT(*) FROM items WHERE track IS NULL OR track <= 0),"
            " (SELECT COUNT(*) FROM items WHERE format IS NULL OR TRIM(format)=''),"
            " (SELECT COUNT(*) FROM albums WHERE album != TRIM(album) OR album LIKE '%  %' OR albumartist != TRIM(albumartist)),"
            " (SELECT COUNT(*) FROM items WHERE title != TRIM(title) OR title LIKE '%  %' OR artist != TRIM(artist) OR albumartist != TRIM(albumartist)),"
            " (SELECT COUNT(*) FROM items WHERE COALESCE(TRIM(title),'')='')"
        ).fetchone()
        (
            missing_year, missing_orig_year, missing_label,
            missing_track_num, null_format,
            ws_albums, ws_tracks, blank_titles,
        ) = (int(x or 0) for x in meta_row)

        # 3. Duplicates, editions & quality mix
        dup_rg_groups, dup_rg_albums = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(c), 0) FROM ("
            "  SELECT COUNT(*) AS c FROM albums WHERE COALESCE(mb_releasegroupid,'') != ''"
            "  GROUP BY mb_releasegroupid HAVING COUNT(*) > 1"
            ")"
        ).fetchone()
        dup_name_groups = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT 1 FROM albums GROUP BY LOWER(TRIM(albumartist)), LOWER(TRIM(album)) HAVING COUNT(*) > 1"
            ")"
        ).fetchone()[0]
        same_album_dups = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT 1 FROM items WHERE album_id IS NOT NULL AND COALESCE(mb_trackid,'') != ''"
            "  GROUP BY album_id, mb_trackid HAVING COUNT(*) > 1"
            ")"
        ).fetchone()[0]
        mixed_quality = conn.execute(
            f"SELECT COUNT(*) FROM ("
            f"  SELECT i.album_id FROM items i WHERE i.album_id IS NOT NULL"
            f"  GROUP BY i.album_id"
            f"  HAVING COUNT(DISTINCT CASE WHEN {LOSSLESS_EXPR} THEN 'l' ELSE 'y' END) > 1"
            f")"
        ).fetchone()[0]
        incomplete_albums = conn.execute(
            f"SELECT COUNT(*) FROM ("
            f"  SELECT a.id, COUNT(i.id) AS have, COALESCE(MAX(_at.expected_tracks), 0) AS want"
            f"  FROM albums a LEFT JOIN items i ON i.album_id = a.id {subq}"
            f"  GROUP BY a.id HAVING want > 0 AND have < want"
            f")"
        ).fetchone()[0]

        # 4. Cover art & enrichment
        enr_row = conn.execute(
            "SELECT"
            " (SELECT COUNT(*) FROM albums WHERE artpath IS NULL OR artpath = '' OR artpath = X''),"
            " (SELECT COUNT(*) FROM albums WHERE rg_album_gain IS NULL),"
            " (SELECT COUNT(*) FROM items WHERE rg_track_gain IS NULL),"
            " (SELECT COUNT(*) FROM items WHERE bpm IS NULL OR bpm <= 0),"
            " (SELECT COUNT(*) FROM items WHERE COALESCE(TRIM(lyrics),'')='')"
        ).fetchone()
        missing_art, missing_rg_album, missing_rg_track, missing_bpm, missing_lyrics = (
            int(x or 0) for x in enr_row
        )

        # 5. Genres & Artists
        blank_genre_albums = int(
            conn.execute("SELECT COUNT(*) FROM albums WHERE COALESCE(TRIM(genre),'')=''").fetchone()[0] or 0
        )
        blank_genre_tracks = int(
            conn.execute("SELECT COUNT(*) FROM items WHERE COALESCE(TRIM(genre),'')=''").fetchone()[0] or 0
        )
        propagatable_genre_tracks = int(
            conn.execute(
                "SELECT COUNT(*) FROM items i JOIN albums a ON a.id = i.album_id "
                "WHERE COALESCE(TRIM(i.genre),'')='' AND COALESCE(TRIM(a.genre),'')!=''"
            ).fetchone()[0] or 0
        )
        genre_rows = conn.execute(
            "SELECT genre, COUNT(*) FROM albums WHERE COALESCE(TRIM(genre),'') != '' GROUP BY genre"
        ).fetchall()
        distinct_genres = len(genre_rows)
        junk_genre_albums = sum(int(c) for g, c in genre_rows if _is_junk_genre(g))
        g_case: dict[str, int] = defaultdict(int)
        for g, _ in genre_rows:
            g_case[g.strip().casefold()] += 1
        genre_case_dupes = sum(1 for v in g_case.values() if v > 1)

        artist_rows = conn.execute(
            "SELECT albumartist FROM albums WHERE COALESCE(TRIM(albumartist),'') != '' GROUP BY albumartist"
        ).fetchall()
        a_case: dict[str, int] = defaultdict(int)
        collab_count = 0
        for (aa,) in artist_rows:
            a_case[aa.strip().casefold()] += 1
            if _COLLAB_SEP.search(aa):
                collab_count += 1
        artist_case_dupes = sum(1 for v in a_case.values() if v > 1)

        # 6. Disk/path organization signals (fast single pass over item paths)
        album_dirs: dict[int, set[str]] = defaultdict(set)
        relocated_files = 0
        zero_year_dirs: set[int] = set()
        blank_title_files = 0
        for aid, raw_path in conn.execute("SELECT album_id, path FROM items"):
            p = text(raw_path)
            bn = os.path.basename(p)
            if aid is not None:
                album_dirs[int(aid)].add(os.path.dirname(p))
                if "(0000)" in p:
                    zero_year_dirs.add(int(aid))
            if ".relocated" in bn:
                relocated_files += 1
            if _BLANK_TITLE_FILE_RE.match(bn):
                blank_title_files += 1
        split_folder_albums = sum(1 for ds in album_dirs.values() if len(ds) > 1)
    finally:
        conn.close()

    # Weighted pillar scores (0-100)
    identity_score = round(
        100.0 * (0.45 * _pct(missing_mb_album, n_albums) + 0.45 * _pct(missing_mb_track, n_tracks) + 0.10 * _pct(null_format + missing_track_num, n_tracks))
    )
    dedup_score = round(
        100.0 * (0.40 * _pct(int(dup_rg_albums or 0), n_albums) + 0.35 * _pct(int(same_album_dups or 0) * 2, n_tracks) + 0.25 * _pct(int(mixed_quality or 0), n_albums))
    )
    taxonomy_score = round(
        100.0 * (
            0.35 * _pct(blank_genre_tracks, n_tracks)
            + 0.25 * _pct(blank_genre_albums + junk_genre_albums, n_albums)
            + 0.20 * _pct(artist_case_dupes * 2 + ws_albums, n_albums)
            + 0.20 * _pct(split_folder_albums + relocated_files + len(zero_year_dirs), n_albums)
        )
    )
    enrichment_score = round(
        100.0 * (
            0.40 * _pct(missing_art, n_albums)
            + 0.30 * _pct(missing_rg_album, n_albums)
            + 0.15 * _pct(missing_bpm, n_tracks)
            + 0.15 * _pct(missing_lyrics, n_tracks)
        )
    )
    overall = round(0.30 * identity_score + 0.25 * dedup_score + 0.25 * taxonomy_score + 0.20 * enrichment_score)

    return {
        "score": overall,
        "pillars": {
            "identity": identity_score,
            "dedup": dedup_score,
            "taxonomy": taxonomy_score,
            "enrichment": enrichment_score,
        },
        "totals": {
            "albums": n_albums,
            "tracks": n_tracks,
            "artists": n_artists,
        },
        "identity": {
            "missing_mb_album": missing_mb_album,
            "missing_mb_rg": missing_mb_rg,
            "missing_mb_artist": missing_mb_artist,
            "missing_mb_track": missing_mb_track,
            "missing_fingerprint": missing_fp,
        },
        "metadata": {
            "missing_year": missing_year,
            "missing_original_year": missing_orig_year,
            "missing_label": missing_label,
            "missing_track_num": missing_track_num,
            "null_format": null_format,
            "whitespace_albums": ws_albums,
            "whitespace_tracks": ws_tracks,
            "blank_titles": blank_titles,
        },
        "dedup": {
            "duplicate_rg_groups": int(dup_rg_groups or 0),
            "duplicate_rg_albums": int(dup_rg_albums or 0),
            "duplicate_name_groups": int(dup_name_groups or 0),
            "same_album_track_dups": int(same_album_dups or 0),
            "mixed_quality_albums": int(mixed_quality or 0),
            "incomplete_albums": int(incomplete_albums or 0),
        },
        "taxonomy": {
            "distinct_genres": distinct_genres,
            "blank_genre_albums": blank_genre_albums,
            "blank_genre_tracks": blank_genre_tracks,
            "propagatable_genre_tracks": propagatable_genre_tracks,
            "junk_genre_albums": junk_genre_albums,
            "genre_case_dupes": genre_case_dupes,
            "artist_case_dupes": artist_case_dupes,
            "collab_artists": collab_count,
        },
        "organize": {
            "split_folder_albums": split_folder_albums,
            "relocated_files": relocated_files,
            "zero_year_folders": len(zero_year_dirs),
            "blank_title_files": blank_title_files,
        },
        "enrichment": {
            "missing_art": missing_art,
            "missing_rg_album": missing_rg_album,
            "missing_rg_track": missing_rg_track,
            "missing_bpm": missing_bpm,
            "missing_lyrics": missing_lyrics,
        },
    }


def duplicate_release_groups(
    cfg: HuntarrConfig,
    *,
    q: str = "",
    offset: int = 0,
    limit: int = 40,
) -> dict[str, Any]:
    """Return paginated duplicate MusicBrainz release groups with scored keeper suggestion."""
    conn = connect(cfg)
    try:
        where = "WHERE COALESCE(a.mb_releasegroupid, '') != ''"
        args: list[Any] = []
        if q.strip():
            pat = f"%{escape_like(q.strip())}%"
            where += " AND (a.albumartist LIKE ? ESCAPE '\\' OR a.album LIKE ? ESCAPE '\\')"
            args.extend([pat, pat])

        total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM ("
                f"  SELECT a.mb_releasegroupid FROM albums a {where}"
                f"  GROUP BY a.mb_releasegroupid HAVING COUNT(*) > 1"
                f")",
                args,
            ).fetchone()[0] or 0
        )
        rg_rows = conn.execute(
            f"SELECT a.mb_releasegroupid, COUNT(*) AS n, MIN(a.albumartist) AS artist, MIN(a.album) AS album"
            f" FROM albums a {where}"
            f" GROUP BY a.mb_releasegroupid HAVING COUNT(*) > 1"
            f" ORDER BY n DESC, artist COLLATE NOCASE, album COLLATE NOCASE"
            f" LIMIT ? OFFSET ?",
            [*args, limit, offset],
        ).fetchall()

        groups: list[dict[str, Any]] = []
        for rgid, _n, artist, album in rg_rows:
            editions_rows = conn.execute(
                f"SELECT a.id, a.albumartist, a.album, a.year, a.albumtype, a.label, a.catalognum,"
                f"  CASE WHEN a.artpath IS NOT NULL AND a.artpath != '' AND a.artpath != X'' THEN 1 ELSE 0 END AS has_art,"
                f"  COUNT(i.id) AS tracks,"
                f"  COALESCE(MAX(i.tracktotal), 0) AS tracktotal,"
                f"  SUM(CASE WHEN {LOSSLESS_EXPR} THEN 1 ELSE 0 END) AS lossless_tracks,"
                f"  GROUP_CONCAT(DISTINCT i.format) AS formats,"
                f"  COALESCE(MAX(i.bitdepth), 0) AS max_bitdepth,"
                f"  COALESCE(AVG(i.bitrate)/1000, 0) AS avg_kbps,"
                f"  MIN(i.path) AS sample_path"
                f" FROM albums a LEFT JOIN items i ON i.album_id = a.id"
                f" WHERE a.mb_releasegroupid = ?"
                f" GROUP BY a.id ORDER BY a.id",
                (rgid,),
            ).fetchall()
            editions = []
            for r in editions_rows:
                t_cnt = int(r["tracks"] or 0)
                ll_cnt = int(r["lossless_tracks"] or 0)
                share = round(ll_cnt / t_cnt, 2) if t_cnt else 0.0
                sp = text(r["sample_path"]) if r["sample_path"] else ""
                editions.append({
                    "id": int(r["id"]),
                    "artist": r["albumartist"] or "",
                    "album": r["album"] or "",
                    "year": int(r["year"] or 0),
                    "albumtype": r["albumtype"] or "",
                    "label": r["label"] or "",
                    "catalognum": r["catalognum"] or "",
                    "has_art": bool(r["has_art"]),
                    "tracks": t_cnt,
                    "tracktotal": int(r["tracktotal"] or 0),
                    "lossless_share": share,
                    "formats": r["formats"] or "",
                    "max_bitdepth": int(r["max_bitdepth"] or 0),
                    "avg_kbps": int(r["avg_kbps"] or 0),
                    "dir": os.path.dirname(sp) if sp else "",
                })
            # Keeper score: lossless share > track count > bitdepth > earliest id
            best = max(
                editions,
                key=lambda e: (e["lossless_share"], e["tracks"], e["max_bitdepth"], -e["id"]),
            )
            groups.append({
                "rgid": rgid,
                "artist": artist or "",
                "album": album or "",
                "count": len(editions),
                "suggest_keep": best["id"],
                "editions": editions,
            })
    finally:
        conn.close()
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "groups": groups,
    }


def artist_hygiene(
    cfg: HuntarrConfig,
    *,
    kind: str = "all",
    limit: int = 100,
) -> dict[str, Any]:
    """Return case/whitespace duplicate artist groups and safe collab-ghost fold candidates."""
    conn = connect(cfg)
    try:
        rows = conn.execute(
            "SELECT a.albumartist, COUNT(DISTINCT a.id) AS albums, COUNT(i.id) AS tracks"
            " FROM albums a LEFT JOIN items i ON i.album_id = a.id"
            " WHERE COALESCE(TRIM(a.albumartist), '') != ''"
            " GROUP BY a.albumartist"
        ).fetchall()
    finally:
        conn.close()

    by_fold: dict[str, list[dict[str, Any]]] = defaultdict(list)
    established: dict[str, str] = {}
    all_entries: list[tuple[str, int, int]] = []
    for aa, albs, trks in rows:
        name = str(aa)
        albs_i, trks_i = int(albs or 0), int(trks or 0)
        all_entries.append((name, albs_i, trks_i))
        key = re.sub(r"\s{2,}", " ", name.strip()).casefold()
        by_fold[key].append({"name": name, "albums": albs_i, "tracks": trks_i})
        if not _COLLAB_SEP.search(name) and trks_i >= 3:
            established[key] = name.strip()

    case_dupes: list[dict[str, Any]] = []
    if kind in ("all", "case"):
        for variants in by_fold.values():
            if len(variants) <= 1:
                continue
            variants.sort(key=lambda v: (-v["tracks"], v["name"] != v["name"].strip(), v["name"]))
            case_dupes.append({
                "canonical": variants[0]["name"].strip(),
                "variants": variants,
            })
        case_dupes.sort(key=lambda g: -sum(v["tracks"] for v in g["variants"]))

    collab_ghosts: list[dict[str, Any]] = []
    if kind in ("all", "collab"):
        for name, albs_i, trks_i in all_entries:
            if trks_i > 2 or not _COLLAB_SEP.search(name):
                continue
            parts = [p.strip() for p in _COLLAB_SEP.split(name) if p and p.strip()]
            matches = [established[p.casefold()] for p in parts if p.casefold() in established]
            if matches:
                collab_ghosts.append({
                    "ghost": name,
                    "target": matches[0],
                    "albums": albs_i,
                    "tracks": trks_i,
                })
        collab_ghosts.sort(key=lambda x: (x["target"].casefold(), x["ghost"].casefold()))

    return {
        "case_dupes_total": len(case_dupes),
        "case_dupes": case_dupes[:limit],
        "collab_ghosts_total": len(collab_ghosts),
        "collab_ghosts": collab_ghosts[:limit],
    }


def genre_hygiene(cfg: HuntarrConfig, *, limit: int = 100) -> dict[str, Any]:
    """Return junk genres, case-duplicate genre groups, and propagation counts."""
    conn = connect(cfg)
    try:
        rows = conn.execute(
            "SELECT a.genre, COUNT(DISTINCT a.id) AS albums, COUNT(i.id) AS tracks"
            " FROM albums a LEFT JOIN items i ON i.album_id = a.id"
            " WHERE COALESCE(TRIM(a.genre), '') != ''"
            " GROUP BY a.genre"
        ).fetchall()
        blank_albums = int(
            conn.execute("SELECT COUNT(*) FROM albums WHERE COALESCE(TRIM(genre),'')=''").fetchone()[0] or 0
        )
        blank_tracks = int(
            conn.execute("SELECT COUNT(*) FROM items WHERE COALESCE(TRIM(genre),'')=''").fetchone()[0] or 0
        )
        propagatable = int(
            conn.execute(
                "SELECT COUNT(*) FROM items i JOIN albums a ON a.id = i.album_id "
                "WHERE COALESCE(TRIM(i.genre),'')='' AND COALESCE(TRIM(a.genre),'')!=''"
            ).fetchone()[0] or 0
        )
    finally:
        conn.close()

    junk: list[dict[str, Any]] = []
    by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g, albs, trks in rows:
        gs = str(g)
        entry = {"genre": gs, "albums": int(albs or 0), "tracks": int(trks or 0)}
        if _is_junk_genre(gs):
            junk.append(entry)
        by_case[gs.strip().casefold()].append(entry)

    junk.sort(key=lambda x: (-x["albums"], -x["tracks"]))
    case_dupes = []
    for variants in by_case.values():
        if len(variants) <= 1:
            continue
        variants.sort(key=lambda v: (-v["tracks"], -v["albums"], v["genre"]))
        case_dupes.append({"canonical": variants[0]["genre"].strip(), "variants": variants})
    case_dupes.sort(key=lambda g: -sum(v["tracks"] for v in g["variants"]))

    return {
        "distinct_genres": len(rows),
        "blank_albums": blank_albums,
        "blank_tracks": blank_tracks,
        "propagatable_tracks": propagatable,
        "junk_total": len(junk),
        "junk": junk[:limit],
        "case_dupes_total": len(case_dupes),
        "case_dupes": case_dupes[:limit],
    }


__all__ = [
    "artist_hygiene",
    "duplicate_release_groups",
    "genre_hygiene",
    "health_summary",
]
