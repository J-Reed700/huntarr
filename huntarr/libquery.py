"""Library reads facade — re-exports the album, artist, track, facet, hygiene,
ops and stats queries.

Layer 2 — strictly read-only SQLite access to ``musiclibrary.db``.
"""
from __future__ import annotations

from huntarr.libquery_albums import (
    ALBUM_SORTS,
    album,
    album_art_path,
    album_groups,
    album_ids,
    albums,
)
from huntarr.libquery_artists import artist, artist_groups, artist_names, artists
from huntarr.libquery_common import connect, host_path, text
from huntarr.libquery_facets import albumtypes, genres
from huntarr.libquery_hygiene import duplicates, junk
from huntarr.libquery_ops import (
    album_item_paths,
    download_selection_rows,
    iter_recovery_items,
    recovery_items_by_ids,
    removal_targets,
    track_file_row,
)
from huntarr.libquery_stats import gap_rows, lossy_rows, overview, pulse_counts
from huntarr.libquery_tracks import track, track_groups, track_ids, tracks

__all__ = [
    "ALBUM_SORTS",
    "album",
    "album_art_path",
    "album_groups",
    "album_ids",
    "album_item_paths",
    "albums",
    "albumtypes",
    "artist",
    "artist_groups",
    "artist_names",
    "artists",
    "connect",
    "download_selection_rows",
    "duplicates",
    "gap_rows",
    "genres",
    "host_path",
    "iter_recovery_items",
    "junk",
    "lossy_rows",
    "overview",
    "pulse_counts",
    "recovery_items_by_ids",
    "removal_targets",
    "text",
    "track",
    "track_file_row",
    "track_groups",
    "track_ids",
    "tracks",
]
