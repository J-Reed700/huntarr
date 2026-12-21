#!/usr/bin/env python3
"""Portable, self-contained journaled library removal & undo helper for beets.

Runs inside any stock beets container (no external repo dependencies — pure
Python stdlib, optional `beets` config auto-discovery):

  1. `--preflight` checks beets DB readability, music root availability,
     quarantine writability & free space, and optional filesystem type.
  2. Removal (`--artist` / `--album-id` / `--item-id`, `--apply`) moves every
     audio file (plus cover art & leftover sidecars when an album dir no
     longer holds anything beets tracks) into
     `<quarantine>/library_prune/<run_id>/`, and drops the rows from beets's
     SQLite DB per item. Before each move it appends the exact destination,
     the base64-preserved SQLite row and its flex attributes to an fsynced
     JSONL journal next to `manifest.json`. A row whose file is missing is
     kept and reported. `--expect-fingerprint` aborts, before any change,
     when the targets no longer resolve to what the preview showed.
     Nothing is ever deleted.
  3. `--undo <manifest.json> --apply` replays the journal: quarantined files
     go back to their exact original paths (never over an existing file),
     and the `albums`, `items`, `album_attributes`, and `item_attributes` rows
     are re-inserted, under fresh ids where newer rows took the old ones.
     `undone_ts` is stamped only once everything recorded is back.

Emits progress lines (`[i/n] ...`) and a final `RESULT {json}` line parsed by
`music_scout.removal_helper`.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import errno
import filecmp
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import NamedTuple, get_origin, get_type_hints

HUGE = 5000
# Every run lives in <quarantine>/PRUNE_SUBDIR/<run id>, named as RUN_ID_RE
# matches (the hex part is absent from runs made before it was added).
PRUNE_SUBDIR = "library_prune"
RUN_ID_RE = re.compile(r"^\d{8}_\d{6}_(?:[0-9a-f]{4}_)?[a-z0-9-]{1,40}$")
MANIFEST_NAME = "manifest.json"
JOURNAL_NAME = "journal.jsonl"
# A link or copy in progress sits beside its destination under this suffix,
# so one cut short never sits at the destination and the next run can find it.
PARTIAL_SUFFIX = ".music-scout-partial"
# What finds an album again after a removal: beets reuses ids and lets tags
# be edited, but keeps when it added an album, and which release it is. An
# album with no added time falls back to its names.
_ALBUM_IDENTITY = ("added", "mb_albumid")
_ALBUM_NAMES = ("albumartist", "album", "added")
# What an item's journal entry keeps of its album: enough for either key.
_ALBUM_RECORD = ("albumartist", "album", "added", "mb_albumid")
# Equal to music_scout.domain.AUDIO_EXTENSIONS (a test pins it): this helper runs
# standalone inside the beets container, so it keeps its own copy.
AUDIO_EXTS = frozenset({
    ".flac", ".mp3", ".m4a", ".m4p", ".aac", ".ogg", ".opus", ".wav", ".aiff",
    ".aif", ".ape", ".wv", ".dsf", ".alac", ".wma", ".mpc",
})


class Result:
    """Keys of the final ``RESULT {json}`` line of a preflight, a removal or
    an undo, dry run or not. music_scout.removal_helper reads the line through these names."""
    OK = "ok"
    ERROR = "error"
    ERRORS = "errors"
    RUN_DIR = "run_dir"
    MANIFEST = "manifest"
    MOVED = "moved"
    MISSING = "missing"
    ALBUMS_REMOVED = "albums_removed"
    BYTES = "bytes"
    FILES = "files"
    ITEMS_RESTORED = "items_restored"
    ALBUMS_RESTORED = "albums_restored"
    CONFLICTS = "conflicts"
    # a dry run's counts
    DRY_RUN = "dry_run"
    TRACKS = "tracks"
    ALBUMS = "albums"
    ITEMS = "items"
    # a preflight's
    DB = "db"
    MUSIC_ROOT = "music_root"
    QUARANTINE = "quarantine"
    PATH = "path"
    FREE_BYTES = "free_bytes"


class Entry:
    """Keys of a run as load_run returns it: its lists of entries, and the
    fields of those. music_scout.removal_runs reads runs through these names."""
    ITEMS = "items"
    ALBUMS = "albums"
    EXTRAS = "extras"
    ERRORS = "errors"
    OP = "op"
    ITEM_ID = "item_id"
    ALBUM_ID = "album_id"
    SRC = "src"
    DST = "dst"
    ROW = "row"
    ATTRS = "attrs"
    ALBUM = "album"
    ART_SRC = "art_src"
    ART_DST = "art_dst"
    MOVED = "moved"     # no error recorded: its file may be in quarantine
    DONE = "done"       # the run dropped its beets row (known from a journal)
    ERROR = "error"
    REF = "ref"         # journal marks: the entry an error or a done is about


class Manifest:
    """Top-level keys of a run's manifest.json. The helper writes them;
    music_scout.removal_runs reads them through these names. A manifest from before the
    journal also holds the run's entries, under Entry's list names."""
    ID = "id"
    TS = "ts"
    JOB_ID = "job_id"
    REQUESTED_BY = "requested_by"
    REASON = "reason"
    TARGETS = "targets"
    PLAN = "plan"
    UNDONE_TS = "undone_ts"
    RESULT = "result"


def space_needed(nbytes: int) -> int:
    """The free space a removal of *nbytes* needs in quarantine: Music Scout's
    preflight asks it of the plan's estimate, the job of the files' sizes."""
    return int(nbytes * 1.05) + 1_000_000_000


class Targets(NamedTuple):
    """What a removal request resolves to in beets."""
    items: dict[int, sqlite3.Row]       # item id -> row
    albums: dict[int, sqlite3.Row]      # album id -> row, of every album requested or touched
    full: set[int]                      # albums the removal empties
    partial: set[int]                   # albums it leaves tracks in
    counts: dict[int, int]              # album touched by tracks only -> its tracks in beets


class Request(NamedTuple):
    """What a removal is asked to remove (Targets is what that resolves to).
    A run's manifest keeps its record under Manifest.TARGETS; a removal_plan
    keeps it too."""
    artists: list[str]
    album_ids: list[int]
    item_ids: list[int]

    def to_record(self) -> dict:
        return self._asdict()

    @classmethod
    def from_record(cls, record: dict) -> Request:
        """The request *record* holds, whole: as every writer of one wrote it."""
        return cls._make(record[f] for f in cls._fields)

    @classmethod
    def is_record(cls, record: object) -> bool:
        """Whether *record* is a request's record as every writer wrote one:
        an object holding each part as a list."""
        return _holds_its_fields(cls, record)


class RunPlan(NamedTuple):
    """What a run expected as it started: whose music it removes, and the
    bytes of its files. A run's manifest keeps its record under Manifest.PLAN."""
    artists: list[str]
    bytes: int

    def to_record(self) -> dict:
        return self._asdict()

    @classmethod
    def from_record(cls, record: dict) -> RunPlan:
        """The plan *record* holds, whole: as every writer of one wrote it."""
        return cls._make(record[f] for f in cls._fields)

    @classmethod
    def is_record(cls, record: object) -> bool:
        """Whether *record* is a plan's record as every writer wrote one: an
        object holding its artists as a list and its bytes as an integer."""
        return _holds_its_fields(cls, record)


def _holds_its_fields(record_type: type, record: object) -> bool:
    """Whether *record* is an object holding every field of *record_type*
    with the kind its annotation names: a list for ``list[...]``, an integer
    (never a bool, which JSON keeps apart) for ``int``. The annotations are
    the one statement of a record's shape, so from_record and this check
    cannot drift apart."""
    if not isinstance(record, dict):
        return False
    for name, hint in get_type_hints(record_type).items():
        kind, value = get_origin(hint) or hint, record.get(name)
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
            return False
    return True


def _chunks(values: list) -> Iterator[tuple[list, str]]:
    """*values* in slices that stay under SQLite's bound-parameter limit, each
    with its ``?,?,...`` placeholders."""
    for i in range(0, len(values), 400):
        chunk = values[i:i + 400]
        yield chunk, ",".join("?" * len(chunk))


# What resolving a removal reads of its rows: enough to find them, to
# fingerprint them and to move their files. The job reads a row whole only as
# it journals it, so a request for thousands of tracks holds no more of each.
_ITEM_COLUMNS = ("id", "album_id", "albumartist", "path")
_ALBUM_COLUMNS = ("id", "albumartist", "added")


def _rows_in(conn: sqlite3.Connection, table: str, columns: Sequence[str], key: str,
             values: Iterable) -> Iterator[sqlite3.Row]:
    selected = ", ".join(columns)
    for chunk, marks in _chunks(list(values)):
        yield from conn.execute(f"SELECT {selected} FROM {table} WHERE {key} IN ({marks})", chunk)


def resolve_targets(conn: sqlite3.Connection, artists: list[str], album_ids: list[int],
                    item_ids: list[int], *, item_columns: Sequence[str] = (),
                    album_columns: Sequence[str] = ()) -> Targets:
    """Resolve a removal request: the artists' albums and tracks, the albums
    and their tracks, the tracks; then which albums lose every track. The
    preview (music_scout.libquery) and the job both resolve through this, so the
    job removes exactly what the preview fingerprinted. *conn* yields Rows of
    the columns resolving reads and of *item_columns* and *album_columns*,
    each column once."""
    item_cols = tuple(dict.fromkeys((*_ITEM_COLUMNS, *item_columns)))
    album_cols = tuple(dict.fromkeys((*_ALBUM_COLUMNS, *album_columns)))
    albums = {r["id"]: r for key, vals in (("albumartist", artists), ("id", album_ids))
              for r in _rows_in(conn, "albums", album_cols, key, vals)}
    items = {r["id"]: r for key, vals in (("albumartist", artists), ("album_id", album_ids), ("id", item_ids))
             for r in _rows_in(conn, "items", item_cols, key, vals)}
    mine = Counter(r["album_id"] for r in items.values() if r["album_id"])
    counts: dict[int, int] = {}
    for chunk, marks in _chunks(sorted(set(mine) - set(albums))):
        counts.update(conn.execute(f"SELECT album_id, COUNT(*) FROM items WHERE album_id IN ({marks})"
                                   " GROUP BY album_id", chunk).fetchall())
    full = set(albums) | {aid for aid, total in counts.items() if mine[aid] >= total}
    partial = set(mine) - full
    albums.update((r["id"], r)
                  for r in _rows_in(conn, "albums", album_cols, "id", sorted((full | partial) - set(albums))))
    return Targets(items, albums, full, partial, counts)


def fingerprint(targets: Targets) -> str:
    """Identity of a resolved removal: the preview shows it, the job must match
    it. A track counts by its id and path, an album by its id and when beets
    added it, so a row that took a previewed row's id does not match."""
    h = hashlib.sha256()
    for iid in sorted(targets.items):
        h.update(f"{iid}={_dec(targets.items[iid]['path'])!r}\n".encode())
    h.update(b"|")
    for aid in sorted(targets.full):
        album = targets.albums.get(aid)
        h.update(f"{aid}={album['added'] if album else None!r}\n".encode())
    return h.hexdigest()[:16]


def _dec(v) -> str:
    if v is None:
        return ""
    return v.decode("utf-8", "surrogateescape") if isinstance(v, (bytes, bytearray)) else str(v)


def _enc_row(row: sqlite3.Row) -> dict:
    out = {}
    for k, v in dict(row).items():
        if isinstance(v, (bytes, bytearray)):
            out[k] = {"__b64__": base64.b64encode(bytes(v)).decode("ascii")}
        else:
            out[k] = v
    return out


def _dec_row(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, dict) and "__b64__" in v:
            out[k] = base64.b64decode(v["__b64__"])
        else:
            out[k] = v
    return out


def _slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (s or "remove").lower()).strip("-")
    return (s or "remove")[:32]


def _emit_result(payload: dict) -> None:
    # Messages carry beets paths, whose undecodable bytes _dec keeps as lone
    # surrogates; no reader can print or store those, so they go out as U+FFFD.
    text = json.dumps(payload, ensure_ascii=False)
    print("RESULT " + text.encode("utf-8", "surrogateescape").decode("utf-8", "replace"), flush=True)


def _fsync_dir(path: Path) -> None:
    """Make the entries of the directory *path* durable. Some filesystems
    cannot fsync a directory and say so with EINVAL or EBADF (PostgreSQL
    ignores both there too): there is nothing to sync."""
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".manifest.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)  # ASCII escapes keep undecodable path bytes writable
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


class _Journal:
    """Append-only JSONL record of a removal run. Every record is fsynced
    before the change it describes, so undo can replay a run that died
    part-way. Records: ``item`` / ``album`` / ``extra`` intents (each with
    the exact quarantine destination), ``error`` reports, and ``done`` marks
    once beets' row of an item or album is gone."""

    def __init__(self, path: Path) -> None:
        self._fh = open(path, "a", encoding="utf-8")  # noqa: SIM115 - the journal holds it until close()
        _fsync_dir(path.parent)
        self.errors: list[str] = []

    def write(self, record: dict) -> None:
        # ASCII escapes keep undecodable path bytes (surrogates) writable
        self._fh.write(json.dumps(record) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def error(self, ref: str, message: str) -> None:
        self.errors.append(message)
        self.write({Entry.OP: "error", Entry.REF: ref, Entry.ERROR: message})

    def done(self, ref: str) -> None:
        self.write({Entry.OP: "done", Entry.REF: ref})

    def close(self) -> None:
        self._fh.close()


_ENTRY_LISTS = {"item": Entry.ITEMS, "album": Entry.ALBUMS, "extra": Entry.EXTRAS}
_ENTRY_IDS = {"item": Entry.ITEM_ID, "album": Entry.ALBUM_ID, "extra": Entry.SRC}


def _entry_ref(op: str, entry: dict) -> str:
    return f"{op}:{entry[_ENTRY_IDS[op]]}"


def _run_entries(manifest: dict, run_dir: Path) -> dict:
    """``items`` / ``albums`` / ``extras`` / ``errors`` of a run: replayed from
    its journal, or read inline from a manifest that predates the journal
    (written whole, with its result, so it needs no ``done``)."""
    journal = run_dir / JOURNAL_NAME
    if not journal.is_file():
        return {k: manifest.get(k) or [] for k in (Entry.ITEMS, Entry.ALBUMS, Entry.EXTRAS, Entry.ERRORS)}
    out: dict = {Entry.ITEMS: [], Entry.ALBUMS: [], Entry.EXTRAS: [], Entry.ERRORS: []}
    failed: dict[str, str] = {}
    done: set[str] = set()
    with open(journal, encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue        # a torn last record: its change never started
            op = rec.get(Entry.OP)
            if op == "error":
                out[Entry.ERRORS].append(rec[Entry.ERROR])
                failed[rec[Entry.REF]] = rec[Entry.ERROR]
            elif op == "done":
                done.add(rec[Entry.REF])
            elif op in _ENTRY_LISTS:
                out[_ENTRY_LISTS[op]].append(rec)
    for op, name in _ENTRY_LISTS.items():
        for entry in out[name]:
            entry[Entry.ERROR] = failed.get(_entry_ref(op, entry))
            entry[Entry.MOVED] = entry[Entry.ERROR] is None
            if op != "extra":
                entry[Entry.DONE] = _entry_ref(op, entry) in done
    return out


def load_run(manifest_path: Path) -> dict | None:
    """A removal run's manifest with its journal folded in, or None if it is
    unreadable or not shaped as every helper wrote one."""
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not _well_formed(manifest):
        return None
    return {**manifest, **_run_entries(manifest, manifest_path.parent)}


def _well_formed(manifest: object) -> bool:
    """Whether *manifest* is an object holding its run's request and plan as
    the records every helper wrote before any change, and its result, which
    a run killed before its end lacks, as an object."""
    if not isinstance(manifest, dict):
        return False
    result = manifest.get(Manifest.RESULT)
    return (Request.is_record(manifest.get(Manifest.TARGETS)) and RunPlan.is_record(manifest.get(Manifest.PLAN))
            and (result is None or isinstance(result, dict)))


def _discover_db(explicit: str) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
    # Try beets's own config inside the container if installed.
    try:
        from beets import config as beets_config  # type: ignore[import-not-found]  # beets is installed only in its own container
        lib_path = beets_config["library"].as_filename()
        if lib_path and Path(lib_path).is_file():
            return Path(lib_path)
    except Exception:  # noqa: BLE001 - beets absent or misconfigured: fall back to the known paths
        pass
    for cand in (
        explicit,
        os.environ.get("BEETS_DB", ""),
        "/config/musiclibrary.db",
        "/beets/musiclibrary.db",
    ):
        if cand and Path(cand).is_file():
            return Path(cand)
    return Path(explicit or "/config/musiclibrary.db")


def _mount_fstype(target: Path) -> str:
    """Return the Linux mount fstype for *target*, or '' if unreadable."""
    try:
        resolved = os.path.realpath(str(target))
        best_mp = ""
        best_fs = ""
        with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = parts[1].replace("\\040", " ")
                under = resolved == mp or resolved.startswith(mp.rstrip("/") + "/")
                if under and len(mp) >= len(best_mp):
                    best_mp = mp
                    best_fs = parts[2]
        return best_fs
    except OSError:
        return ""


def _preflight(db_path: Path, music_root: Path, quarantine_root: Path, required_fstype: str) -> dict:
    if not db_path.is_file():
        return {Result.OK: False, Result.ERROR: f"beets DB not found: {db_path}"}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        try:
            conn.execute("SELECT COUNT(*) FROM items").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {Result.OK: False, Result.ERROR: f"beets DB unreadable ({db_path}): {exc}"}

    if not music_root.is_dir():
        return {Result.OK: False, Result.ERROR: f"music root missing: {music_root}"}
    try:
        if not any(music_root.iterdir()):
            return {Result.OK: False, Result.ERROR: f"music root is empty (unmounted?): {music_root}"}
    except OSError as exc:
        return {Result.OK: False, Result.ERROR: f"music root unreadable ({music_root}): {exc}"}

    if not quarantine_root.exists():
        try:
            quarantine_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {Result.OK: False, Result.ERROR: f"quarantine root unavailable ({quarantine_root}): {exc}"}
    if not os.access(str(quarantine_root), os.W_OK):
        return {Result.OK: False, Result.ERROR: f"quarantine root not writable: {quarantine_root}"}

    if required_fstype:
        for label, p in (("music_root", music_root), ("quarantine", quarantine_root)):
            got = _mount_fstype(p)
            if got != required_fstype:
                found = f"is {got!r}" if got else "could not be read"
                return {
                    Result.OK: False,
                    Result.ERROR: f"{label} fstype {found}, expected {required_fstype!r}",
                }

    try:
        free_bytes = shutil.disk_usage(str(quarantine_root)).free
    except OSError as exc:
        return {Result.OK: False, Result.ERROR: f"cannot stat quarantine free space: {exc}"}

    return {
        Result.OK: True,
        Result.DB: str(db_path),
        Result.MUSIC_ROOT: str(music_root),
        Result.QUARANTINE: {Result.PATH: str(quarantine_root), Result.FREE_BYTES: free_bytes},
    }


def _safe_rel(src: Path, music_root: Path) -> Path:
    try:
        return src.resolve().relative_to(music_root.resolve())
    except ValueError:
        parts = [p for p in src.parts if p not in ("/", "\\", "", "..", ".")]
        return Path(*parts[-3:]) if parts else Path(src.name or "file")


def _free_dest(dst: Path, claimed: set[Path]) -> Path:
    """A quarantine path no other file of this run uses, chosen before the
    journal records it, so the record names where the file really goes."""
    cand = dst
    while cand in claimed or cand.exists():
        cand = dst.with_name(f"{dst.stem}_{secrets.token_hex(3)}{dst.suffix}")
    claimed.add(cand)
    return cand


def _make_dirs(path: Path) -> list[Path]:
    """Create *path* and its missing parents. Returns the directories to fsync
    for an entry in *path* to survive a crash: *path* and the parent of every
    directory created."""
    created = []
    cur = path
    while not cur.exists():
        created.append(cur)
        cur = cur.parent
    path.mkdir(parents=True, exist_ok=True)
    return [path, *(d.parent for d in created)]


def _move_exact(src: Path, dst: Path) -> None:
    """Move *src* to exactly *dst*: never over an existing file, never under
    another name, never leaving a copy, whole or partial, at *dst* when the
    move fails, and never dropping *src* before *dst* is on disk (a rename,
    which moves the one name, is turned back when *dst*'s folders fail to sync)."""
    synced = _make_dirs(dst.parent)
    renamed = _place(src, dst)
    try:
        for d in synced:
            _fsync_dir(d)
        if not renamed:
            os.unlink(src)
    except BaseException:
        if renamed:
            with contextlib.suppress(OSError):
                _guarded_rename(dst, src)
        elif os.path.lexists(src):    # an unlink may fail after it removed src: dst is then the only copy
            with contextlib.suppress(OSError):
                os.unlink(dst)
        raise
    try:
        _fsync_dir(src.parent)
    except OSError as exc:
        # The move is done: a power loss can at worst bring src's name back
        # beside dst, a duplicate, which is the safe direction.
        print(f"WARNING: {src.parent}: not synced after a move out of it: {exc}", file=sys.stderr, flush=True)


def _place(src: Path, dst: Path) -> bool:
    """Make *dst*, which must not exist, name the whole of the file *src*
    names: by a hard link where the filesystem has them; by a rename on one
    that has none, which takes *src*'s name away (returns True); by a copy
    across filesystems. A hard link is the atomic no-replace primitive. A
    rename replaces, so a check guards it: as safe while nothing else writes
    there, and library:mutate makes this helper the only library job running."""
    part = _partial_of(dst)
    # A killed run's partial may be a second name for a finished file: drop
    # the name, never write through it.
    with contextlib.suppress(FileNotFoundError):
        part.unlink()
    try:
        try:
            _link_new(src, part)    # a link killed half-way leaves only a partial
        except OSError as exc:
            if exc.errno != errno.EXDEV and _renamed(src, dst):
                return True
            _copy_new(src, part)
        _rename_new(part, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise
    return False


def _link_new(src: Path, dst: Path) -> None:
    """Give the file *src* the second name *dst*, atomically and never over an
    existing file. A link that names anything else is undone and fails: with
    path-hash inodes mergerfs gives a link an inode of its own (EPERM, as on a
    filesystem without hard links); with link-exdev it answers a link across
    its branches with a symlink (EXDEV, as across filesystems, so the move
    copies: a rename there, with rename-exdev, leaves a symlink too)."""
    os.link(src, dst, follow_symlinks=False)
    made = os.lstat(dst)
    if not os.path.samestat(os.lstat(src), made):
        os.unlink(dst)
        code = errno.EXDEV if stat.S_ISLNK(made.st_mode) else errno.EPERM
        raise OSError(code, "the link made no second name for the file", str(dst))


def _renamed(src: Path, dst: Path) -> bool:
    """Rename *src* to *dst*, never over an existing file; False when the
    filesystems refuse to (EXDEV, or EPERM from some FUSE ones)."""
    try:
        _guarded_rename(src, dst)
    except FileExistsError:
        raise
    except OSError:
        return False
    return True


def _partial_of(dst: Path) -> Path:
    """Where a link or copy to *dst* is made first, beside it: under a short
    name, so it fits wherever *dst*'s does, and always the same one for *dst*."""
    digest = hashlib.sha256(os.fsencode(dst.name)).hexdigest()[:16]
    return dst.with_name(f".{digest}{PARTIAL_SUFFIX}")


def _copy_new(src: Path, new: Path) -> None:
    """Copy the bytes and times of *src* into *new*, a file it creates, synced."""
    with open(src, "rb") as fsrc, open(new, "xb") as fdst:
        shutil.copyfileobj(fsrc, fdst)
        fdst.flush()
        os.fsync(fdst.fileno())
    shutil.copystat(src, new)


def _rename_new(path: Path, new: Path) -> None:
    """Rename *path* to *new* on one filesystem, failing rather than replacing
    an existing *new*: atomically where the filesystem has hard links."""
    try:
        _link_new(path, new)
    except FileExistsError:
        raise
    except OSError:     # no hard links here
        _guarded_rename(path, new)
    else:
        os.unlink(path)


def _guarded_rename(path: Path, new: Path) -> None:
    """Rename *path* to *new* unless *new* exists: a check, then the rename."""
    if os.path.lexists(new):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(new)) from None
    os.rename(path, new)


def _drop_partials(dirs: set[Path]) -> None:
    """Delete the partials runs killed mid-link or mid-copy left in *dirs*
    (one that is a symlink goes, not what it names): only this helper makes
    them, and one run of it writes at a time."""
    for d in dirs:
        for part in d.glob(f".*{PARTIAL_SUFFIX}"):
            with contextlib.suppress(OSError):
                part.unlink()


def _prune_empty_parents(start: Path, stop_at: Path) -> None:
    stop_res = stop_at.resolve()
    cur = start
    while True:
        try:
            if cur.resolve() == stop_res:
                return
            if not str(cur.resolve()).startswith(str(stop_res) + os.sep):
                return
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent


def _dirs_in_use(conn: sqlite3.Connection, dirs: set[Path]) -> set[Path]:
    """The subset of *dirs* that still hold, at any depth, a file beets
    tracks: an item, or the art of an album."""
    live: set[Path] = set()
    for r in conn.execute("SELECT path FROM items UNION ALL SELECT artpath FROM albums WHERE artpath IS NOT NULL"):
        live.update(p for p in Path(_dec(r[0])).parents if p in dirs)
    return live


def _run_remove(
    db_path: Path,
    music_root: Path,
    quarantine_root: Path,
    required_fstype: str,
    *,
    artists: list[str],
    album_ids: list[int],
    item_ids: list[int],
    apply: bool,
    reason: str,
    requested_by: str,
    job_id: str,
    allow_huge: bool,
    expect_fingerprint: str,
) -> int:
    pf = _preflight(db_path, music_root, quarantine_root, required_fstype)
    if not pf[Result.OK]:
        _emit_result(pf)
        return 1

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        targets = resolve_targets(conn, artists, album_ids, item_ids)
        why = _refusal(targets, expect_fingerprint, allow_huge)
        if why:
            _emit_result({Result.OK: False, Result.ERROR: why})
            return 1
        est_bytes = _size_on_disk(targets.items.values())
        if not apply:
            _emit_result({Result.OK: True, Result.DRY_RUN: True, Result.TRACKS: len(targets.items),
                          Result.ALBUMS: len(targets.full), Result.BYTES: est_bytes})
            return 0
        free_bytes = pf[Result.QUARANTINE][Result.FREE_BYTES]
        if free_bytes < space_needed(est_bytes):
            _emit_result({Result.OK: False, Result.ERROR: f"insufficient free space on quarantine"
                          f" ({free_bytes} < {space_needed(est_bytes)} bytes needed)"})
            return 1

        manifest_path, manifest = _open_run(quarantine_root, targets, {
            Manifest.JOB_ID: job_id, Manifest.REQUESTED_BY: requested_by, Manifest.REASON: reason,
            Manifest.TARGETS: Request(artists, album_ids, item_ids).to_record(),
            Manifest.PLAN: RunPlan(_artists_of(targets), est_bytes).to_record(),
        })
        journal = _Journal(manifest_path.parent / JOURNAL_NAME)
        try:
            result = _Removal(conn, journal, music_root, manifest_path.parent).run(
                targets.items, _full_albums(targets))
        finally:
            journal.close()
        result[Result.MANIFEST] = str(manifest_path)
        manifest[Manifest.RESULT] = result
        _atomic_write_json(manifest_path, manifest)
        _emit_result(result)
        return 0 if result[Result.OK] else 1
    finally:
        conn.close()


def _refusal(targets: Targets, expect_fingerprint: str, allow_huge: bool) -> str:
    """Why the resolved removal must not run, or ''."""
    if expect_fingerprint and fingerprint(targets) != expect_fingerprint:
        return "the library changed since the preview — nothing was removed; review again"
    if not targets.items and not targets.albums:
        return "no matching items or albums in beets DB"
    if len(targets.items) > HUGE and not allow_huge:
        return f"refusing to remove {len(targets.items)} tracks without --allow-huge"
    return ""


def _size_on_disk(items: Iterable[sqlite3.Row]) -> int:
    total = 0
    for r in items:
        with contextlib.suppress(OSError):
            total += Path(_dec(r["path"])).stat().st_size
    return total


def _full_albums(targets: Targets) -> dict[int, sqlite3.Row]:
    return {aid: row for aid, row in targets.albums.items() if aid in targets.full}


def _artists_of(targets: Targets) -> list[str]:
    rows = [*targets.items.values(), *_full_albums(targets).values()]
    return sorted({_dec(r["albumartist"]) for r in rows if r["albumartist"]})


def _open_run(quarantine_root: Path, targets: Targets, record: dict) -> tuple[Path, dict]:
    """Make the run's folder in quarantine and write its manifest, made of
    *record*; returns the manifest's path and the manifest."""
    # where an undo killed mid-copy left the partial of a file it restored
    _drop_partials({Path(_dec(r["path"])).parent for r in targets.items.values()})
    artists = Request.from_record(record[Manifest.TARGETS]).artists
    label_seed = artists[0] if artists else next(
        (_dec(a["albumartist"]) for a in _full_albums(targets).values() if a["albumartist"]), "selection")
    run_id = f"{_dt.datetime.now():%Y%m%d_%H%M%S}_{secrets.token_hex(2)}_{_slug(label_seed)}"
    run_dir = quarantine_root / PRUNE_SUBDIR / run_id
    for d in _make_dirs(run_dir):
        _fsync_dir(d)
    manifest_path = run_dir / MANIFEST_NAME
    manifest = {Manifest.ID: run_id, Manifest.TS: int(time.time()), **record, Manifest.UNDONE_TS: None}
    _atomic_write_json(manifest_path, manifest)
    return manifest_path, manifest


def _leftovers(folder: Path) -> list[Path] | None:
    """The files to sweep out of *folder*, or None when it still holds audio
    or other folders, or cannot be read."""
    if not folder.is_dir():
        return None
    try:
        children = list(folder.iterdir())
    except OSError:
        return None
    if any(c.is_dir() or (c.is_file() and c.suffix.lower() in AUDIO_EXTS) for c in children):
        return None
    return [c for c in children if c.is_file()]


class _Removal:
    """Quarantines a resolved removal: the items, then the albums they emptied,
    then the sidecars of folders left with nothing beets tracks. Each change is
    journaled first; a failure is journaled and the run carries on."""

    def __init__(self, conn: sqlite3.Connection, journal: _Journal, music_root: Path, run_dir: Path) -> None:
        self._conn = conn
        self._journal = journal
        self._music_root = music_root
        self._run_dir = run_dir
        self._claimed: set[Path] = set()
        self._touched: set[Path] = set()         # music folders files left
        self._album_cols = ", ".join(c for c in _ALBUM_RECORD if c in _columns(conn, "albums"))
        self.counts = {Result.MOVED: 0, Result.MISSING: 0, Result.ALBUMS_REMOVED: 0, Result.BYTES: 0}

    def run(self, item_ids: Iterable[int], album_ids: Iterable[int]) -> dict:
        self._quarantine_items(item_ids)
        self._drop_emptied_albums(album_ids)
        self._sweep_extras()
        errors = len(self._journal.errors)
        return {Result.OK: not errors, Result.RUN_DIR: str(self._run_dir), **self.counts, Result.ERRORS: errors}

    def _dest(self, src: Path) -> Path:
        return _free_dest(self._run_dir / "files" / _safe_rel(src, self._music_root), self._claimed)

    def _drop(self, kind: str, row_id: int, moved: tuple[Path, Path] | None) -> str:
        """Delete beets' *kind* row *row_id* with its attributes; when that fails
        the row stays, and so does its file: *moved* goes back. Returns why it
        failed, or ''."""
        try:
            self._conn.execute(f"DELETE FROM {kind}_attributes WHERE entity_id=?", (row_id,))
            self._conn.execute(f"DELETE FROM {kind}s WHERE id=?", (row_id,))
            self._conn.commit()
            self._journal.done(f"{kind}:{row_id}")
            return ""
        except sqlite3.Error as exc:
            self._conn.rollback()
            why = str(exc)
        if moved:
            try:
                _move_exact(moved[1], moved[0])
            except OSError as exc:
                why += f"; its file stays at {moved[1]}: {exc}"
        return why

    def _whole_row(self, kind: str, row_id: int) -> sqlite3.Row | None:
        """Beets' *kind* row *row_id* with every column, as the journal keeps
        it; None, with the error journaled, when it is gone."""
        row = self._conn.execute(f"SELECT * FROM {kind}s WHERE id=?", (row_id,)).fetchone()
        if row is None:
            self._journal.error(f"{kind}:{row_id}", f"{kind} {row_id}: gone from beets since the run began")
        return row

    def _quarantine_items(self, item_ids: Iterable[int]) -> None:
        ids = sorted(item_ids)
        for idx, iid in enumerate(ids, 1):
            self._quarantine_item(iid)
            if idx % 20 == 0 or idx == len(ids):
                print(f"[{idx}/{len(ids)}] moved {self.counts[Result.MOVED]} files", flush=True)

    def _quarantine_item(self, iid: int) -> None:
        row = self._whole_row("item", iid)
        if row is None:
            return
        src_str = _dec(row["path"])
        src = Path(src_str)
        if not src.is_file():
            self.counts[Result.MISSING] += 1
            self._journal.error(f"item:{iid}", f"item {iid}: source file missing — beets row kept: {src_str}")
            return
        try:
            size = src.stat().st_size
            dst = self._dest(src)
            attrs = [
                _enc_row(a)
                for a in self._conn.execute("SELECT key, value FROM item_attributes WHERE entity_id=?", (iid,))
            ]
            album = self._conn.execute(
                f"SELECT {self._album_cols} FROM albums WHERE id=?", (row["album_id"],)
            ).fetchone()
            self._journal.write({Entry.OP: "item", Entry.ITEM_ID: iid, Entry.SRC: src_str, Entry.DST: str(dst),
                                 Entry.ROW: _enc_row(row), Entry.ATTRS: attrs,
                                 Entry.ALBUM: _enc_row(album) if album else None})
            _move_exact(src, dst)
        except (OSError, sqlite3.Error) as exc:
            self._journal.error(f"item:{iid}", f"item {iid}: {exc}")
            return
        why = self._drop("item", iid, (src, dst))
        if why:
            self._journal.error(f"item:{iid}", f"item {iid}: {why}")
            return
        self.counts[Result.MOVED] += 1
        self.counts[Result.BYTES] += size
        self._touched.add(src.parent)

    def _drop_emptied_albums(self, album_ids: Iterable[int]) -> None:
        for aid in sorted(album_ids):
            if not self._conn.execute("SELECT COUNT(*) FROM items WHERE album_id=?", (aid,)).fetchone()[0]:
                self._drop_album(aid)

    def _drop_album(self, aid: int) -> None:
        row = self._whole_row("album", aid)
        if row is None:
            return
        art_src = _dec(row["artpath"])
        art_dst = self._dest(Path(art_src)) if art_src and Path(art_src).is_file() else None
        attrs = [
            _enc_row(a)
            for a in self._conn.execute("SELECT key, value FROM album_attributes WHERE entity_id=?", (aid,))
        ]
        self._journal.write({Entry.OP: "album", Entry.ALBUM_ID: aid, Entry.ROW: _enc_row(row), Entry.ATTRS: attrs,
                             Entry.ART_SRC: art_src or None, Entry.ART_DST: str(art_dst) if art_dst else None})
        moved = None
        if art_dst:
            try:
                _move_exact(Path(art_src), art_dst)
                moved = (Path(art_src), art_dst)
            except OSError as exc:
                self._journal.error(f"art:{aid}", f"art {aid}: {exc}")
        why = self._drop("album", aid, moved)
        if why:
            self._journal.error(f"album:{aid}", f"album {aid}: {why}")
            return
        self.counts[Result.ALBUMS_REMOVED] += 1
        if moved:
            self._touched.add(moved[0].parent)

    def _sweep_extras(self) -> None:
        """Move what is left in folders that no longer hold anything beets
        tracks (at any depth) into quarantine, and prune empty parents. Only
        folders inside the music root: beets can track a file elsewhere (an
        in-place import), and what else is in that folder is not the library's."""
        live = _dirs_in_use(self._conn, self._touched)
        root = self._music_root.resolve()
        for folder in sorted(self._touched - live, key=lambda p: len(p.parts), reverse=True):
            if not folder.resolve().is_relative_to(root):
                continue
            files = _leftovers(folder)
            if files is None:
                continue
            for f in files:
                dst = self._dest(f)
                self._journal.write({Entry.OP: "extra", Entry.SRC: str(f), Entry.DST: str(dst)})
                try:
                    _move_exact(f, dst)
                except OSError as exc:
                    self._journal.error(f"extra:{f}", f"extra {f.name}: {exc}")
            _prune_empty_parents(folder, self._music_root)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _insert_row(conn: sqlite3.Connection, table: str, row_dict: dict) -> int:
    """Insert a removed row under its old id, or under a fresh one when a newer
    row has taken that id since. Never replaces a row. Returns the id used."""
    vals = {c: row_dict[c] for c in _columns(conn, table) if c in row_dict}
    if conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (vals.get("id"),)).fetchone():
        del vals["id"]
    col_sql = ",".join(f'"{c}"' for c in vals)
    cur = conn.execute(
        f"INSERT INTO {table} ({col_sql}) VALUES ({','.join('?' * len(vals))})",
        list(vals.values()),
    )
    if cur.lastrowid is None:
        raise sqlite3.InterfaceError(f"the INSERT into {table} added no row")
    return cur.lastrowid


def _holds_copy(path: Path, quarantined: Path) -> bool:
    """*path* holds the bytes of *quarantined* under a name of its own, as a
    move killed between its copy (or link) and its delete leaves them; not
    another file, nor *quarantined* itself reached through a symlink."""
    if not path.is_file() or os.path.realpath(path) == os.path.realpath(quarantined):
        return False
    return os.path.samefile(path, quarantined) or filecmp.cmp(path, quarantined, shallow=False)


def _album_key(album: dict) -> tuple[str, ...]:
    """The columns that find *album* (a row, or an item's record of one) again."""
    if album.get("added"):
        return tuple(c for c in _ALBUM_IDENTITY if c in album)
    return _ALBUM_NAMES


class _Refused(Exception):
    """An entry undo leaves where it is; ``kind`` is the Result counter it bumps."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class _Undo:
    """Replays a removal run against the beets DB and the disk. Every step
    checks the current state first, so a partial undo can simply be re-run."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._item_paths = {_dec(p) for (p,) in conn.execute("SELECT path FROM items")}
        self._album_ids: dict[int, int] = {}     # removed album id -> id it is back under
        self._waiting: dict[int, dict] = {}      # removed album id -> its entry, made with its first track back
        self.counts = {Result.FILES: 0, Result.ITEMS_RESTORED: 0, Result.ALBUMS_RESTORED: 0,
                       Result.CONFLICTS: 0, Result.MISSING: 0}
        self.problems: list[str] = []

    def replay(self, entries: dict) -> None:
        with_tracks = {it[Entry.ROW].get("album_id") for it in entries[Entry.ITEMS]}
        for a in entries[Entry.ALBUMS]:
            self._attempt(f"album {a[Entry.ALBUM_ID]}", self._album, a, a[Entry.ALBUM_ID] in with_tracks)
        items = entries[Entry.ITEMS]
        for idx, it in enumerate(items, 1):
            self._attempt(f"item {it[Entry.ITEM_ID]}", self._item, it)
            if idx % 20 == 0 or idx == len(items):
                print(f"[{idx}/{len(items)}] restored {self.counts[Result.FILES]} files", flush=True)
        for aid in self._waiting:
            self.problems.append(f"album {aid}: not restored — none of its tracks came back")
        for ex in entries[Entry.EXTRAS]:
            self._attempt(f"extra {ex[Entry.SRC]}", self._extra, ex)

    def _attempt(self, label: str, step, *args) -> None:
        try:
            step(*args)
        except _Refused as exc:
            self.counts[exc.kind] += 1
            self.problems.append(f"{label}: {exc}")
        except (OSError, sqlite3.Error) as exc:
            self._conn.rollback()
            self.problems.append(f"{label}: {exc}")

    def _restore_file(self, src: str, dst: str) -> None:
        """Put the quarantined *dst* back at exactly *src*, never over a file
        that is there now. A file already at *src* with nothing in quarantine
        was never moved (or is back already)."""
        source, quarantined = Path(src), Path(dst)
        if quarantined.is_file():
            if source.exists():
                if not _holds_copy(source, quarantined):
                    raise _Refused(Result.CONFLICTS, f"{src} exists again — the removed copy stays at {dst}")
                quarantined.unlink()
                return
            _move_exact(quarantined, source)
            self.counts[Result.FILES] += 1
        elif not source.is_file():
            raise _Refused(Result.MISSING, f"{dst} is gone from quarantine — not restored")

    def _insert_attrs(self, table: str, entity_id: int, attrs: list | None) -> None:
        for attr in attrs or []:
            d = _dec_row(attr)
            self._conn.execute(f"INSERT INTO {table} (entity_id, key, value) VALUES (?, ?, ?)",
                               (entity_id, d["key"], d["value"]))

    def _find_album(self, album: dict, removed_id: int) -> int | None:
        """The id *album* (a row, or an item's record of one) has in beets now:
        its old one first, then one that still has its names (an added time
        taken from file mtimes and no release id make albums alike by key);
        None when it is not there."""
        key = _album_key(album)
        found = self._conn.execute(
            f"SELECT id FROM albums WHERE {' AND '.join(f'{c} IS ?' for c in key)}"
            " ORDER BY id = ? DESC, (albumartist IS ? AND album IS ?) DESC, id LIMIT 1",
            (*(album.get(c) for c in key), removed_id, album.get("albumartist"), album.get("album")),
        ).fetchone()
        return found[0] if found else None

    def _album(self, entry: dict, has_tracks: bool) -> None:
        aid = self._find_album(_dec_row(entry[Entry.ROW]), entry[Entry.ALBUM_ID])
        if aid is not None:
            self._album_back(entry, aid)
        elif has_tracks:        # made with the first of its tracks that comes back
            self._waiting[entry[Entry.ALBUM_ID]] = entry
        else:
            aid = self._insert_album(entry)
            self._conn.commit()
            self.counts[Result.ALBUMS_RESTORED] += 1
            self._album_back(entry, aid)

    def _insert_album(self, entry: dict) -> int:
        aid = _insert_row(self._conn, "albums", _dec_row(entry[Entry.ROW]))
        self._insert_attrs("album_attributes", aid, entry.get(Entry.ATTRS))
        return aid

    def _album_back(self, entry: dict, aid: int) -> None:
        """*entry*'s album is in beets as *aid*: its tracks go there, its art back."""
        self._album_ids[entry[Entry.ALBUM_ID]] = aid
        if entry.get(Entry.ART_SRC) and entry.get(Entry.ART_DST):
            self._restore_file(entry[Entry.ART_SRC], entry[Entry.ART_DST])

    def _album_for(self, entry: dict, row: dict) -> int | None:
        """The album id a restored item belongs under now: where its own album
        came back, or wherever the album it was taken from is now."""
        aid = row.get("album_id")
        if aid is None:
            return None
        if not aid or aid in self._album_ids:
            return self._album_ids.get(aid, aid)
        if Entry.ALBUM not in entry:    # recorded before the journal: the id, and the track's own tags
            now = self._conn.execute("SELECT albumartist, album FROM albums WHERE id=?", (aid,)).fetchone()
            found = aid if now and tuple(now) == (row.get("albumartist"), row.get("album")) else None
        elif entry[Entry.ALBUM]:        # the album as it was at removal
            found = self._find_album(_dec_row(entry[Entry.ALBUM]), aid)
        else:                           # it had no album row then: nor may another have its id now
            found = None if self._conn.execute("SELECT 1 FROM albums WHERE id=?", (aid,)).fetchone() else aid
        if found is None:
            raise _Refused(Result.CONFLICTS, "its album is not in beets — undo the later removal that"
                           f" took it first, or import it from {Path(entry[Entry.DST]).parent}")
        return found

    def _item(self, entry: dict) -> None:
        # error: the run kept this row. Not moved (only in runs from before the
        # journal): the run dropped the row of a file that was already gone.
        if entry[Entry.ERROR]:
            if Path(entry[Entry.DST]).is_file():
                self._restore_file(entry[Entry.SRC], entry[Entry.DST])
            return
        if entry[Entry.SRC] in self._item_paths:    # beets tracks that path (still, or again)
            if entry[Entry.MOVED]:
                self._restore_file(entry[Entry.SRC], entry[Entry.DST])
            return
        row = _dec_row(entry[Entry.ROW])
        aid = row.get("album_id")
        album = None if aid is None else self._waiting.get(aid)
        if album is None:
            row["album_id"] = self._album_for(entry, row)
        if entry[Entry.MOVED]:
            self._restore_file(entry[Entry.SRC], entry[Entry.DST])
        if album is not None:
            row["album_id"] = self._insert_album(album)
        iid = _insert_row(self._conn, "items", row)
        self._insert_attrs("item_attributes", iid, entry.get(Entry.ATTRS))
        self._conn.commit()
        self._item_paths.add(entry[Entry.SRC])
        self.counts[Result.ITEMS_RESTORED] += 1
        if album is not None:
            del self._waiting[album[Entry.ALBUM_ID]]
            self.counts[Result.ALBUMS_RESTORED] += 1
            self._attempt(f"album {album[Entry.ALBUM_ID]}", self._album_back, album, row["album_id"])

    def _extra(self, entry: dict) -> None:
        self._restore_file(entry[Entry.SRC], entry[Entry.DST])


def _entry_dirs(entries: dict) -> set[Path]:
    """Every directory a run's moves, or their undo, wrote to."""
    pairs = [(e[Entry.SRC], e[Entry.DST]) for e in entries[Entry.ITEMS] + entries[Entry.EXTRAS]]
    pairs += [(a[Entry.ART_SRC], a[Entry.ART_DST]) for a in entries[Entry.ALBUMS] if a.get(Entry.ART_DST)]
    return {Path(p).parent for pair in pairs for p in pair}


def _run_undo(db_path: Path, manifest_path: Path, *, apply: bool) -> int:
    if not manifest_path.is_file():
        _emit_result({Result.OK: False, Result.ERROR: f"manifest not found: {manifest_path}"})
        return 1
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _emit_result({Result.OK: False, Result.ERROR: f"unreadable manifest: {exc}"})
        return 1
    if manifest.get(Manifest.UNDONE_TS):
        _emit_result({Result.OK: False, Result.ERROR: "removal already undone"})
        return 1
    entries = _run_entries(manifest, manifest_path.parent)
    if not apply:
        _emit_result({
            Result.OK: True,
            Result.DRY_RUN: True,
            Result.ITEMS: len(entries[Entry.ITEMS]),
            Result.ALBUMS: len(entries[Entry.ALBUMS]),
        })
        return 0

    _drop_partials(_entry_dirs(entries))
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        undo = _Undo(conn)
        undo.replay(entries)
    finally:
        conn.close()

    if not undo.problems:
        manifest[Manifest.UNDONE_TS] = int(time.time())
        _atomic_write_json(manifest_path, manifest)

    res = {
        Result.OK: not undo.problems,
        **undo.counts,
        Result.ERRORS: len(undo.problems),
        Result.ERROR: "; ".join(undo.problems[:5]),
    }
    _emit_result(res)
    return 0 if res[Result.OK] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Portable journaled beets library removal helper")
    ap.add_argument("--db", default="")
    ap.add_argument("--music-root", default="/music")
    ap.add_argument("--quarantine-root", default="/quarantine")
    ap.add_argument("--required-fstype", default="")
    ap.add_argument("--preflight", action="store_true")
    ap.add_argument("--undo", default="")
    ap.add_argument("--artist", action="append", default=[])
    ap.add_argument("--album-id", action="append", type=int, default=[])
    ap.add_argument("--item-id", action="append", type=int, default=[])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--expect-fingerprint", default="")
    ap.add_argument("--reason", default="")
    ap.add_argument("--requested-by", default="ui")
    ap.add_argument("--job-id", default="")
    ap.add_argument("--allow-huge", action="store_true")
    args = ap.parse_args(argv)

    db_path = _discover_db(args.db)
    music_root = Path(args.music_root)
    quarantine_root = Path(args.quarantine_root)

    if args.preflight:
        res = _preflight(db_path, music_root, quarantine_root, args.required_fstype.strip())
        _emit_result(res)
        return 0 if res[Result.OK] else 1

    if args.undo:
        return _run_undo(db_path, Path(args.undo), apply=args.apply)

    return _run_remove(
        db_path,
        music_root,
        quarantine_root,
        args.required_fstype.strip(),
        artists=args.artist,
        album_ids=args.album_id,
        item_ids=args.item_id,
        apply=args.apply,
        reason=args.reason,
        requested_by=args.requested_by,
        job_id=args.job_id,
        allow_huge=args.allow_huge,
        expect_fingerprint=args.expect_fingerprint,
    )


if __name__ == "__main__":
    sys.exit(main())
