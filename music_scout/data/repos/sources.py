"""Want sources: the links saying which sources want each album, whether each source
still wants albums, and program pause.

Layer 2 — operates on ``StateDB``. A want is hunted while it is wanted and one of its
links is active: its playlist hunted, its artist followed, its program not paused, or
a source with no such switch (a request, saved albums). Turning a source off or on
writes no want status; activity is read from the links every time.
"""
from __future__ import annotations

import time

from music_scout.core import domain
from music_scout.data.repos.base import StateDB


def _sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


_OPEN = _sql_list(domain.OPEN_STATUSES)
# Kinds whose links name the source by ``ref``; without one they name no source.
_REF_KINDS = ("playlist", *domain.ARTIST_SOURCE_KINDS)

LINK_LABEL_SQL = "CASE WHEN s.name = '' THEN s.kind ELSE s.kind || ':' || s.name END"
# A want's display label is its origin: its first link.
ORIGIN_LABEL_SQL = (
    f"COALESCE((SELECT {LINK_LABEL_SQL} FROM want_sources s"
    " WHERE s.want_id = wants.id ORDER BY s.rowid LIMIT 1), '')"
)
# Whether the source of link ``s`` wants albums now.
ACTIVE_LINK_SQL = (
    f"CASE WHEN s.kind IN ({_sql_list(_REF_KINDS)}) AND s.ref = '' THEN 0"
    " WHEN s.kind = 'playlist' THEN EXISTS"
    " (SELECT 1 FROM playlists p WHERE p.spotify_id = s.ref AND p.hunt = 1)"
    f" WHEN s.kind IN ({_sql_list(domain.ARTIST_SOURCE_KINDS)}) THEN EXISTS"
    " (SELECT 1 FROM artists a WHERE a.mbid = s.ref)"
    f" WHEN s.kind IN ({_sql_list(domain.PROGRAM_KINDS)}) THEN NOT EXISTS"
    " (SELECT 1 FROM paused_programs pp WHERE pp.kind = s.kind)"
    " ELSE 1 END"
)
# Whether some source wants the album in ``wants`` now.
ACTIVE_WANT_SQL = (
    f"EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id AND {ACTIVE_LINK_SQL})"
)
_RANK_CASE = (
    "CASE s.kind "
    + " ".join(f"WHEN '{k}' THEN {r}" for k, r in domain.SOURCE_KIND_RANK.items())
    + f" ELSE {domain.DEFAULT_SOURCE_KIND_RANK} END"
)
# Hunt rank of the want in ``wants``: the most urgent active source wanting it.
HUNT_RANK_SQL = (
    f"COALESCE((SELECT MIN({_RANK_CASE}) FROM want_sources s"
    f" WHERE s.want_id = wants.id AND {ACTIVE_LINK_SQL}), {domain.DEFAULT_SOURCE_KIND_RANK})"
)
# The want in ``wants`` is linked to a source whose label is LIKE the bound pattern.
LINKED_LIKE_SQL = (
    "EXISTS (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
    f" AND {LINK_LABEL_SQL} LIKE ? ESCAPE '\\')"
)
# Links of source ``kind`` (bind kind, name, name): one named source, or every source of
# the kind when the name is ''.
_OF_SOURCE = "kind = ? AND (? = '' OR name = ?)"
# The keys a linked want is known by, its own and its aliases (correlated on
# want_sources.want_id): a Spotify source names its album by one of them.
_LINKED_WANT_KEYS = (
    "SELECT spotify_album_id FROM wants WHERE id = want_sources.want_id"
    " UNION ALL SELECT key FROM want_aliases WHERE want_id = want_sources.want_id"
)


class SourcesRepo:
    """Persistence for ``want_sources`` and ``paused_programs``."""

    def __init__(self, db: StateDB) -> None:
        self._db = db

    def link_source(self, want_id: int, kind: str, ref: str, name: str) -> None:
        """Link a source to a want, refreshing the link's display name."""
        self._db.execute(
            "INSERT INTO want_sources (want_id, kind, ref, name) VALUES (?,?,?,?)"
            " ON CONFLICT(want_id, kind, ref) DO UPDATE SET name = excluded.name",
            (want_id, kind, ref, name),
        )

    def unlink_unsaved_albums(self) -> int:
        """Drop the saved-albums link of each want whose album is no longer saved on
        Spotify, as the last complete crawl of saved albums found. The want and any
        downloaded files stay; it is hunted only while another source wants it.
        Returns how many links were dropped."""
        return self._db.execute(
            "DELETE FROM want_sources WHERE kind = 'saved_albums' AND NOT EXISTS"
            f" (SELECT 1 FROM sp_saved_albums WHERE album_id IN ({_LINKED_WANT_KEYS}))"
        ).rowcount

    def unlink_dropped_playlist_albums(self, playlist_id: str) -> int:
        """Drop the playlist's link of each want whose album no track of the playlist
        holds any more, as its last complete crawl found. The want and any downloaded
        files stay. Returns how many links were dropped."""
        return self._db.execute(
            "DELETE FROM want_sources WHERE kind = 'playlist' AND ref = ? AND NOT EXISTS"
            " (SELECT 1 FROM sp_playlist_tracks pt JOIN sp_tracks t ON t.track_id = pt.track_id"
            f" WHERE pt.playlist_id = ? AND t.album_id IN ({_LINKED_WANT_KEYS}))",
            (playlist_id, playlist_id),
        ).rowcount

    def hunted(self, want_id: int) -> bool:
        """Whether the want is queued and some source wants it."""
        return (
            self._db.execute(
                f"SELECT 1 FROM wants WHERE id = ? AND status = 'wanted' AND {ACTIVE_WANT_SQL}",
                (want_id,),
            ).fetchone()
            is not None
        )

    def link_manual_if_idle(self, want_id: int) -> None:
        """The user wants this album themselves: link it as a manual want unless a source
        already wants it."""
        self._db.execute(
            "INSERT OR IGNORE INTO want_sources (want_id, kind, ref, name)"
            f" SELECT id, 'manual', '', '' FROM wants WHERE id = ? AND NOT {ACTIVE_WANT_SQL}",
            (want_id,),
        )

    def queued_count(self, kind: str, ref: str = "") -> int:
        """Wanted wants linked to the source ``kind``/``ref`` that some source hunts now."""
        return self._db.execute(
            "SELECT COUNT(*) FROM wants WHERE status = 'wanted'"
            " AND id IN (SELECT want_id FROM want_sources WHERE kind = ? AND ref = ?)"
            f" AND {ACTIVE_WANT_SQL}",
            (kind, ref),
        ).fetchone()[0]

    def clear_source(self, label: str) -> int:
        """Unlink a source (``kind:name``, or a bare kind for every source of it) from
        every want; an open want no other source wants then is skipped as cleared.
        Returns how many were skipped."""
        kind, name = domain.split_source_label(label)
        of_source = (kind, name, name)
        with self._db.transaction():
            n = self._db.execute(
                "UPDATE wants SET status = 'skipped', note = ?, updated_ts = ?"
                f" WHERE status IN ({_OPEN})"
                f" AND id IN (SELECT want_id FROM want_sources WHERE {_OF_SOURCE})"
                " AND NOT EXISTS (SELECT 1 FROM want_sources o WHERE o.want_id = wants.id"
                "  AND NOT (o.kind = ? AND (? = '' OR o.name = ?)))",
                (f"cleared: {label}", int(time.time()), *of_source, *of_source),
            ).rowcount
            self._db.execute(f"DELETE FROM want_sources WHERE {_OF_SOURCE}", of_source)
        return n

    def pause_program(self, kind: str) -> int:
        """Pause a gapfill/upgrade program; returns how many wants stopped hunting."""
        with self._db.transaction():
            before = self.queued_count(kind)
            self._db.execute(
                "INSERT OR IGNORE INTO paused_programs (kind, paused_ts) VALUES (?, ?)",
                (kind, int(time.time())),
            )
            return before - self.queued_count(kind)

    def resume_program(self, kind: str) -> int:
        """Resume a paused program; returns how many wants started hunting again."""
        with self._db.transaction():
            before = self.queued_count(kind)
            self._db.execute("DELETE FROM paused_programs WHERE kind = ?", (kind,))
            return self.queued_count(kind) - before

    def program_paused(self, kind: str) -> bool:
        return (
            self._db.execute("SELECT 1 FROM paused_programs WHERE kind = ?", (kind,)).fetchone()
            is not None
        )

    def program_running(self, kind: str) -> bool:
        """Whether a program was started (it links some want) and is not paused."""
        return not self.program_paused(kind) and (
            self._db.execute("SELECT 1 FROM want_sources WHERE kind = ? LIMIT 1", (kind,)).fetchone()
            is not None
        )

    def source_counts(self) -> dict[str, dict[str, int]]:
        """Want counts by status for each source kind, each want counted once per kind."""
        out: dict[str, dict[str, int]] = {}
        for kind, status, n in self._db.execute(
            "SELECT s.kind, w.status, COUNT(DISTINCT w.id) FROM want_sources s"
            " JOIN wants w ON w.id = s.want_id GROUP BY s.kind, w.status"
        ):
            out.setdefault(kind, {})[status] = n
        return out

    def spotify_want_counts(self) -> dict[str, int]:
        return {
            r[0]: r[1]
            for r in self._db.execute(
                "SELECT status, COUNT(*) FROM wants WHERE EXISTS"
                " (SELECT 1 FROM want_sources s WHERE s.want_id = wants.id"
                "  AND s.kind IN ('saved', 'saved_albums', 'playlist'))"
                " GROUP BY status"
            )
        }

    def playlist_want_counts(self) -> dict[str, dict[str, int]]:
        """Want counts by status for each linked playlist, keyed by Spotify playlist id."""
        per: dict[str, dict[str, int]] = {}
        for pid, status, n in self._db.execute(
            "SELECT s.ref, w.status, COUNT(*) FROM want_sources s"
            " JOIN wants w ON w.id = s.want_id"
            " WHERE s.kind = 'playlist' AND s.ref != '' GROUP BY s.ref, w.status"
        ):
            per.setdefault(pid, {})[status] = n
        return per

    def want_sources(self) -> list[str]:
        """The source kinds wants are linked to."""
        return [
            r[0]
            for r in self._db.execute("SELECT DISTINCT kind FROM want_sources ORDER BY kind")
        ]


__all__ = [
    "ACTIVE_WANT_SQL",
    "HUNT_RANK_SQL",
    "LINKED_LIKE_SQL",
    "ORIGIN_LABEL_SQL",
    "SourcesRepo",
]
