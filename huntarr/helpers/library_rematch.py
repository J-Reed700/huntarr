#!/usr/bin/env python3
"""Beets-container helper for MusicBrainz re-matching at album, track, and artist levels.

Executed inside the beets container by ``huntarr.libops.start_rematch``.
All DB + tag mutations run in-place through beets's Python Library API inside
transactions so:
  * ``album.id`` and ``item.id`` are preserved (no broken drawers or orphaned wants),
  * beets 2.x multi-value and credit tags (``artists``, ``albumartists``, ``*_credit``,
    ``mb_artistids``, ``mb_albumartistids``, ``mb_releasetrackid``) stay in sync,
  * values containing ``$`` or ``%`` (e.g. ``Joey Bada$$``) are never corrupted by
    ``beet modify``'s ``functemplate`` evaluation, and
  * ``vaguard`` / ``max_rec`` / ``duplicate_action`` heuristics cannot veto an
    explicit operator-chosen MusicBrainz match.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import re
import subprocess
import sys

_MBID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _valid_mbid(val: str) -> str:
    s = (val or "").strip().lower()
    if not _MBID_RE.match(s):
        raise ValueError(f"invalid MusicBrainz UUID: {val!r}")
    return s


def _run_beet(args: list[str], *, check: bool = True) -> int:
    cmd = [sys.executable, "-m", "beets", *args]
    print(f"$ beet {' '.join(args)}", flush=True)
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise RuntimeError(f"beet {args[0]} exited with status {proc.returncode}")
    return proc.returncode


@contextmanager
def _beets_session():
    """Open beets config + library with guaranteed cleanup."""
    from beets import config, plugins, ui

    config.clear()
    config.read(user=True, defaults=True)
    plugins.load_plugins()
    plugins.find_plugins()
    lib = ui._open_library(config)
    try:
        yield config, lib
    finally:
        lib._close()


def _rematch_album(args: argparse.Namespace) -> int:
    from beets import autotag, library, util

    mbid = _valid_mbid(args.mbid)
    with _beets_session() as (_, lib):
        album = lib.get_album(args.album_id)
        if album is None:
            print(f"ERROR: album_id:{args.album_id} not found in beets library", file=sys.stderr)
            return 2

        items = list(album.items())
        print(
            f"Current album #{album.id}: {album.albumartist} — {album.album} "
            f"({album.year or '?'}) [{len(items)} tracks, mb_albumid={album.mb_albumid or 'none'}]",
            flush=True,
        )
        if not items:
            print("ERROR: album has no tracks in beets library", file=sys.stderr)
            return 2

        print(f"Fetching MusicBrainz release {mbid}…", flush=True)
        tag_result = autotag.tag_album(items, search_ids=[mbid])
        proposal = (
            tag_result[2]
            if isinstance(tag_result, tuple) and len(tag_result) >= 3
            else tag_result
        )
        candidates = list(getattr(proposal, "candidates", None) or [])
        if not candidates:
            print(f"ERROR: MusicBrainz returned no match for release {mbid}", file=sys.stderr)
            return 1

        match = candidates[0]
        info = match.info
        dist = float(match.distance)
        print(
            f"\nCandidate match (distance={dist:.3f}, similarity={(1.0 - dist) * 100:.1f}%):",
            flush=True,
        )
        print(f"  Artist:  {album.albumartist!r}  ->  {info.artist!r}")
        print(f"  Album:   {album.album!r}  ->  {info.album!r}")
        print(f"  Year:    {album.year!r}  ->  {info.year!r}")
        print(f"  MBID:    {album.mb_albumid or 'none'}  ->  {info.album_id}")
        if getattr(info, "releasegroup_id", None):
            print(f"  RGID:    {album.mb_releasegroupid or 'none'}  ->  {info.releasegroup_id}")
        print("\nTrack mapping:", flush=True)
        for item, tinfo in match.mapping.items():
            cur_num = f"{item.disc}-{item.track}" if item.disctotal > 1 else f"{item.track}"
            new_num = (
                f"{tinfo.medium}-{tinfo.medium_index}"
                if (info.mediums or 1) > 1
                else f"{tinfo.index}"
            )
            print(f"  [{cur_num:>4} -> {new_num:>4}] {item.title!r}  ->  {tinfo.title!r}")
        if match.extra_items:
            print(f"\nUnmatched local tracks ({len(match.extra_items)}):", flush=True)
            for it in match.extra_items:
                print(f"  - {it.title!r} ({it.path.decode('utf-8', 'replace')})")
        if match.extra_tracks:
            print(f"\nMissing MB tracks ({len(match.extra_tracks)}):", flush=True)
            for tr in match.extra_tracks:
                print(f"  - #{tr.index} {tr.title!r}")

        if args.dry_run:
            if match.extra_items and not args.allow_unmatched:
                print(
                    "\nNOTE: Local album has unmatched extra tracks. Tick 'Allow unmatched extra tracks' "
                    "to apply anyway (unmatched tracks stay attached to this album).",
                    flush=True,
                )
            print("\nDry-run complete — no changes written.", flush=True)
            return 0

        if match.extra_items and not args.allow_unmatched:
            print(
                f"\nERROR: {len(match.extra_items)} local track(s) did not match this MusicBrainz release. "
                "Pick an edition with the matching track count or tick 'Allow unmatched extra tracks'.",
                file=sys.stderr,
            )
            return 2

        print(f"\nApplying MusicBrainz release {mbid} in-place to album #{album.id}…", flush=True)
        pairs = list(match.mapping.items())
        if not pairs:
            print("ERROR: 0 tracks mapped to the chosen MusicBrainz release", file=sys.stderr)
            return 2

        with lib.transaction():
            if args.from_scratch:
                for it, _ in pairs:
                    it.clear()
            autotag.apply_metadata(info, pairs)
            autotag.apply_album_metadata(info, album)
            ref_item = pairs[0][0]
            for key in library.Album.item_keys:
                album[key] = ref_item[key]
            # Keep any unmatched extra local tracks aligned with the album's new identity
            for extra_it in match.extra_items:
                for key in library.Album.item_keys:
                    extra_it[key] = album[key]
                extra_it.store()
            for it, _ in pairs:
                it.store()
            album.store(inherit=False)

        if args.move and lib.directory in util.ancestry(items[0].path):
            print("Moving album files to canonical path…", flush=True)
            album.move()

        for it in album.items():
            it.try_write()

    if args.fetch_art:
        print("\nFetching & embedding cover art…", flush=True)
        _run_beet(["fetchart", "-f", f"album_id:{args.album_id}"], check=False)
        _run_beet(["embedart", "-y", f"album_id:{args.album_id}"], check=False)

    print(f"\nAlbum #{args.album_id} re-match complete.", flush=True)
    return 0


def _rematch_track(args: argparse.Namespace) -> int:
    from beets import autotag, library, metadata_plugins, util

    mbid = _valid_mbid(args.mbid)
    artist_mbid = _valid_mbid(args.artist_id) if args.artist_id else ""
    release_mbid = _valid_mbid(args.release_id) if args.release_id else ""
    rg_mbid = _valid_mbid(args.rgid) if args.rgid else ""

    with _beets_session() as (_, lib):
        item = lib.get_item(args.item_id)
        if item is None:
            print(f"ERROR: id:{args.item_id} not found in beets library", file=sys.stderr)
            return 2

        print(
            f"Track #{item.id}: {item.artist} — {item.title} "
            f"(album: {item.album}, mb_trackid={item.mb_trackid or 'none'})",
            flush=True,
        )

        track_info = None
        try:
            track_info = metadata_plugins.track_for_id(mbid)
        except Exception as exc:
            print(f"Note: metadata_plugins.track_for_id({mbid}) unavailable ({exc}); applying selected fields directly.", flush=True)

        preview_changes: list[tuple[str, object, object]] = [
            ("mb_trackid", item.mb_trackid, mbid),
            ("mb_releasetrackid", getattr(item, "mb_releasetrackid", ""), ""),
        ]
        new_title = args.title or (getattr(track_info, "title", "") if track_info else "")
        new_artist = args.track_artist or (getattr(track_info, "artist", "") if track_info else "")
        if new_title:
            preview_changes.append(("title", item.title, new_title))
        if new_artist:
            preview_changes.append(("artist", item.artist, new_artist))
        if artist_mbid:
            preview_changes.append(("mb_artistid", item.mb_artistid, artist_mbid))
        if args.update_album:
            if args.album:
                preview_changes.append(("album", item.album, args.album))
            if args.year:
                preview_changes.append(("year", item.year, int(args.year)))
            if release_mbid:
                preview_changes.append(("mb_albumid", item.mb_albumid, release_mbid))
            if rg_mbid:
                preview_changes.append(("mb_releasegroupid", item.mb_releasegroupid, rg_mbid))

        print("\nPlanned field updates:", flush=True)
        for k, old_v, new_v in preview_changes:
            print(f"  {k}: {old_v!r}  ->  {new_v!r}")
        if args.dry_run:
            print("\nDry-run complete — no changes written.", flush=True)
            return 0

        with lib.transaction():
            if track_info is not None:
                autotag.apply_item_metadata(item, track_info)
            item.mb_trackid = mbid
            item.mb_releasetrackid = ""
            if new_title:
                item.title = new_title
            if new_artist:
                item.artist = new_artist
                item.artists = [new_artist]
                item.artist_credit = new_artist
                item.artists_credit = [new_artist]
            if artist_mbid:
                item.mb_artistid = artist_mbid
                item.mb_artistids = [artist_mbid]

            if args.update_album:
                if args.album:
                    item.album = args.album
                if new_artist and (not item.albumartist or item.album_id is None):
                    item.albumartist = new_artist
                    item.albumartists = [new_artist]
                if args.year:
                    item.year = int(args.year)
                if release_mbid:
                    item.mb_albumid = release_mbid
                if rg_mbid:
                    item.mb_releasegroupid = rg_mbid

                parent = lib.get_album(item.album_id) if item.album_id else None
                if parent is not None:
                    siblings = list(parent.items())
                    if len(siblings) <= 1:
                        for key in library.Album.item_keys:
                            parent[key] = item[key]
                        if rg_mbid:
                            parent.mb_releasegroupid = rg_mbid
                        parent.store(inherit=False)
                    elif args.album and args.album != parent.album:
                        # Detach into its own Album row so we never corrupt sibling tracks' album row
                        if not item.albumartist:
                            item.albumartist = new_artist or parent.albumartist
                        lib.add_album([item])

            item.store()

        if args.move and lib.directory in util.ancestry(item.path):
            item.move()
        item.try_write()

    print(f"\nTrack #{args.item_id} re-match complete.", flush=True)
    return 0


def _rematch_artist(args: argparse.Namespace) -> int:
    from beets import util
    from beets.dbcore import query as dbq

    mbid = _valid_mbid(args.mbid)
    old_name = args.artist or ""
    new_name = (args.new_name or "").strip()
    sort_name = (args.sort_name or "").strip()
    if not old_name.strip() or not new_name:
        print("ERROR: --artist and --new-name are required", file=sys.stderr)
        return 2

    with _beets_session() as (_, lib):
        albums = list(lib.albums(dbq.MatchQuery("albumartist", old_name)))
        items = list(lib.items(dbq.MatchQuery("artist", old_name)))
        # Also include tracks on matched albums so albumartist fields + plural lists stay in sync
        album_ids = {al.id for al in albums}
        album_items = [it for al in albums for it in al.items()]
        seen_item_ids = {it.id for it in album_items}
        extra_items = [it for it in items if it.id not in seen_item_ids]

        print(
            f"Artist {old_name!r} -> {new_name!r} (mbid={mbid}"
            + (f", sort={sort_name!r}" if sort_name else "")
            + ")",
            flush=True,
        )
        print(
            f"Matched {len(albums)} albums (exact albumartist) and "
            f"{len(items)} tracks (exact artist).",
            flush=True,
        )
        if not albums and not items:
            print("Nothing matched in beets library.", flush=True)
            return 0
        for al in albums[:25]:
            print(
                f"  album #{al.id}: {al.album} ({al.year or '?'}) "
                f"[mb_albumartistid={al.mb_albumartistid or 'none'}]"
            )
        if len(albums) > 25:
            print(f"  … and {len(albums) - 25} more albums")
        if args.dry_run:
            print("\nDry-run complete — no changes written.", flush=True)
            return 0

        def _sync_item_artist(it) -> None:
            if it.album_id in album_ids or it.albumartist == old_name:
                it.albumartist = new_name
                it.albumartists = [new_name]
                it.albumartist_credit = new_name
                it.albumartists_credit = [new_name]
                it.mb_albumartistid = mbid
                it.mb_albumartistids = [mbid]
                if sort_name:
                    it.albumartist_sort = sort_name
                    it.albumartists_sort = [sort_name]
            if it.artist == old_name:
                it.artist = new_name
                it.artists = [new_name]
                it.artist_credit = new_name
                it.artists_credit = [new_name]
                it.mb_artistid = mbid
                it.mb_artistids = [mbid]
                if sort_name:
                    it.artist_sort = sort_name
                    it.artists_sort = [sort_name]
            elif old_name in list(getattr(it, "artists", None) or []):
                it.artists = [new_name if a == old_name else a for a in it.artists]
                if getattr(it, "artists_credit", None):
                    it.artists_credit = [new_name if a == old_name else a for a in it.artists_credit]

        with lib.transaction():
            for al in albums:
                al.albumartist = new_name
                al.albumartists = [new_name]
                al.albumartist_credit = new_name
                al.albumartists_credit = [new_name]
                al.mb_albumartistid = mbid
                al.mb_albumartistids = [mbid]
                if sort_name:
                    al.albumartist_sort = sort_name
                    al.albumartists_sort = [sort_name]
                al.store(inherit=False)

            for it in [*album_items, *extra_items]:
                _sync_item_artist(it)
                it.store()

        if args.move:
            for al in albums:
                al_items = list(al.items())
                if al_items and lib.directory in util.ancestry(al_items[0].path):
                    al.move()
            for it in extra_items:
                if lib.directory in util.ancestry(it.path):
                    it.move()

        print("\nWriting updated tags to audio files…", flush=True)
        for al in albums:
            for it in al.items():
                it.try_write()
        for it in extra_items:
            it.try_write()

    if args.fetch_art and albums:
        print("\nFetching missing album art…", flush=True)
        for al in albums:
            if not al.artpath:
                _run_beet(["fetchart", f"album_id:{al.id}"], check=False)

    print("\nArtist re-match complete.", flush=True)
    return 0


_HANDLERS = {
    "album": _rematch_album,
    "track": _rematch_track,
    "artist": _rematch_artist,
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Re-match beets library entries against MusicBrainz")
    p.add_argument("--mode", required=True, choices=tuple(_HANDLERS))
    p.add_argument("--mbid", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--move", action="store_true")
    p.add_argument("--fetch-art", action="store_true")
    # album
    p.add_argument("--album-id", type=int, default=0)
    p.add_argument("--from-scratch", action="store_true")
    p.add_argument("--allow-unmatched", action="store_true")
    # track
    p.add_argument("--item-id", type=int, default=0)
    p.add_argument("--title", default="")
    p.add_argument("--track-artist", default="")
    p.add_argument("--artist-id", default="")
    p.add_argument("--album", default="")
    p.add_argument("--year", type=int, default=0)
    p.add_argument("--release-id", default="")
    p.add_argument("--rgid", default="")
    p.add_argument("--update-album", action="store_true")
    # artist
    p.add_argument("--artist", default="")
    p.add_argument("--new-name", default="")
    p.add_argument("--sort-name", default="")

    args = p.parse_args(argv)
    try:
        return _HANDLERS[args.mode](args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
