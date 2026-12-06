"""Pure domain foundations: constants, normalization, token matching,
path confinement, SQL helpers, and atomic filesystem writes.

Layer 0 — imports stdlib only.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

log = logging.getLogger(__name__)


def env_get(name: str, legacy_name: str | None = None) -> str | None:
    """Read env var `name`, falling back to `legacy_name` (or `HUNTER_*` for `HUNTARR_*`)."""
    raw = os.environ.get(name)
    if raw is not None and raw.strip():
        return raw
    if legacy_name is None and name.startswith("HUNTARR_"):
        legacy_name = "HUNTER_" + name[len("HUNTARR_"):]
    if legacy_name:
        raw_legacy = os.environ.get(legacy_name)
        if raw_legacy is not None and raw_legacy.strip():
            return raw_legacy
    if raw is not None:
        return raw
    if legacy_name and legacy_name in os.environ:
        return os.environ[legacy_name]
    return None


LOSSLESS_FORMATS: frozenset[str] = frozenset({
    "FLAC", "ALAC", "WAV", "AIFF", "APE", "WV", "DSF",
})

LOSSLESS_SQL: str = "(" + ",".join(f"'{fmt}'" for fmt in sorted(LOSSLESS_FORMATS)) + ")"

AUDIO_EXTENSIONS: frozenset[str] = frozenset({
    ".flac", ".mp3", ".m4a", ".m4p", ".aac", ".ogg", ".opus",
    ".wav", ".aiff", ".aif", ".alac", ".ape", ".wv", ".dsf",
    ".mpc", ".wma",
})

LOSSLESS_EXTENSIONS: frozenset[str] = frozenset({
    ".flac", ".ape", ".alac", ".wav", ".wv", ".aiff", ".aif", ".dsf",
})

# Priority semantics (ASC — lower integer hunts sooner).
PRIORITY_URGENT = -100
PRIORITY_OPERATOR = -50
PRIORITY_DEFAULT = 0
PRIORITY_MIN = -1000
PRIORITY_MAX = 100


def clamp_priority(priority: int) -> int:
    """A want priority the user set, held within ``PRIORITY_MIN``..``PRIORITY_MAX``."""
    return max(PRIORITY_MIN, min(priority, PRIORITY_MAX))


# Want lifecycle statuses. Open wants are still to be acquired — neither done nor
# dismissed (skipped).
WANT_STATUSES = ("wanted", "grabbed", "done", "exhausted", "skipped")
OPEN_STATUSES = ("wanted", "grabbed", "exhausted")

# Want source kinds. A release-watch link's ref is the followed artist's MBID; a playlist
# link's the Spotify playlist id; a program's links have none and follow its pause.
ARTIST_SOURCE_KINDS = ("release", "drop")
PROGRAM_KINDS = ("gapfill", "upgrade")
# Hunt order among wanted albums: the most urgent source wanting one (lower is sooner).
SOURCE_KIND_RANK: dict[str, int] = {
    "request": 0, "manual": 0, "drop": 0, "gapfill": 2, "upgrade": 3,
}
DEFAULT_SOURCE_KIND_RANK = 1


def counted_misses(search_misses: int, window_misses: int) -> int:
    """The empty searches that count against a want: those outside a drop window. The
    miss cap and the backoff read these; the fallbacks read every miss."""
    return search_misses - window_misses


def backoff_delay(schedule: tuple[int, ...], attempts: int) -> int:
    """The wait before a want's next try after *attempts*: the matching entry of
    *schedule* (``cfg.backoff_seconds``), whose last entry repeats."""
    return schedule[min(max(attempts - 1, 0), len(schedule) - 1)]


def misses_exhausted(
    search_misses: int, window_misses: int, *, in_drop_window: bool, cap: int
) -> bool:
    """Whether a want has missed enough searches to be unfindable: ``cap`` counted misses
    (``counted_misses``), checked outside its drop window."""
    return not in_drop_window and counted_misses(search_misses, window_misses) >= cap


# A bare "feat"/"ft"/"featuring" counts only when a featured name follows it,
# so "Little Feat" keeps its last word.
_FEAT_RE = re.compile(
    r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring)\b.*$|"
    r"\s+(?:feat\.?|ft\.?|featuring)(?=[\s.]+\S).*$",
    re.IGNORECASE,
)
# A possessive version ("Taylor's Version") is a re-recording, another album,
# so neither edition rule strips it.
_PARENS_EDITION_RE = re.compile(
    r"\s*[(\[](?![^)\]]*\blive\b)(?![^)\]]*\w['\u2019]s\s+version\b)[^)\]]*\b(?:"
    r"deluxe|remaster(?:ed)?|expanded|anniversary|bonus|"
    r"edition|explicit|special|extended|version|reissue|mono|stereo"
    r")\b[^)\]]*[)\]]",
    re.IGNORECASE,
)
_DASH_EDITION_RE = re.compile(
    r"\s+[-–—]\s+(?!.*\blive\b)(?!.*\w['\u2019]s\s+version\b).*\b(?:"
    r"deluxe|remaster(?:ed)?|expanded|anniversary|bonus|"
    r"edition|explicit|special|extended|version|reissue|mono|stereo"
    r")\b.*$",
    re.IGNORECASE,
)
_PUNCT_UNDERSCORE_RE = re.compile(r"[\W_]+", re.UNICODE)
_WS_RE = re.compile(r"\s+")
_APOSTROPHE_RE = re.compile(r"['\u2018\u2019`]")
_AND_WORDS = frozenset({"&", "+", "and"})
_COMPILATION_ARTISTS = frozenset({"various artists", "various", "va"})

_NUMWORDS: dict[str, str] = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12",
}
_NUMWORD_RE = re.compile(
    r"\b(?:" + "|".join(_NUMWORDS) + r")\b"
)
_THE_WORD_RE = re.compile(r"\bthe\b")


def _fold(text: str) -> str:
    """NFKD-decompose, strip combining marks, and Unicode casefold."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.casefold()


def normalize(text: str | None) -> str:
    """NFKD, strip diacritics, casefold, replace punctuation/underscores
    with spaces, and collapse whitespace."""
    if not text:
        return ""
    folded = _fold(text)
    cleaned = _PUNCT_UNDERSCORE_RE.sub(" ", folded)
    return _WS_RE.sub(" ", cleaned).strip()


def strip_feat(artist: str | None) -> str:
    """The artist name without a featured-artist tail ("A feat. B", "A (ft. B)")."""
    return _FEAT_RE.sub("", artist or "")


def norm_artist(artist: str | None) -> str:
    """Normalize an artist name: strip feat. tail, drop leading 'the '
    only when non-empty remainder survives (keeps 'The The' -> 'the')."""
    if not artist:
        return ""
    base = strip_feat(artist)
    out = normalize(base)
    if out.startswith("the "):
        rest = out[4:].strip()
        if rest:
            return rest
    return out


def norm_album(album: str | None) -> str:
    """Normalize an album title: strip non-live edition tags (parenthetical/
    bracketed and Spotify dash-delimited suffixes), preserving '(Live)' and
    '(Live Version)' so live records never collide with studio albums, and a
    possessive version ('(Taylor's Version)'), a re-recording."""
    if not album:
        return ""
    stripped = _PARENS_EDITION_RE.sub("", album)
    stripped = _DASH_EDITION_RE.sub("", stripped)
    return normalize(stripped)


def fold_and(text: str) -> str:
    """*text* with each standalone ``&``, ``+`` or ``and`` (any case) written as the
    word ``and``, so the three connectors read alike. One inside a word ("Rock&Roll",
    "Band", "C++") is left alone. ``normalize`` would drop ``&`` and ``+`` as
    punctuation, so fold before it."""
    return " ".join("and" if w.casefold() in _AND_WORDS else w for w in text.split())


def identity_name(text: str | None) -> str:
    """A name as album identity compares it: folded, apostrophes dropped, connectors
    one word (``fold_and``), other punctuation a space. Unlike ``norm_artist``/
    ``norm_album`` it keeps edition qualifiers and a leading "the", which tell albums
    and artists apart."""
    if not text:
        return ""
    return normalize(fold_and(_APOSTROPHE_RE.sub("", _fold(text))))


MANUAL_KEY_PREFIX = "manual:"


def manual_key(artist: str, album: str) -> str:
    """The want key of an album asked for by name rather than by id. Its title is read as
    album identity reads it (``identity_name``), so an edition (Taylor's Version, a
    Platinum Edition) is its own want."""
    return f"{MANUAL_KEY_PREFIX}{norm_artist(artist)}:{identity_name(album)}"


def request_key(rgid: str) -> str:
    """The want key of an album the user asked for by its MusicBrainz release group."""
    return f"request:rg:{rgid}"


def library_want_key(kind: str, backend: str, album_id: int) -> str:
    """The want key of a library-seeded want (``gapfill`` or ``upgrade``),
    namespaced by the active library backend so album IDs never collide across backends."""
    be = (backend or "beets").strip().lower() or "beets"
    return f"{kind}:{be}:{album_id}"


def parse_library_want_key(key: str, prefix: str) -> tuple[str, int] | None:
    """Parse ``<prefix>:<backend>:<album_id>`` (e.g. ``upgrade:beets:42``)."""
    parts = (key or "").split(":")
    if len(parts) != 3 or parts[0] != prefix or not parts[1]:
        return None
    try:
        return parts[1].strip().lower(), int(parts[2])
    except ValueError:
        return None


def spotify_want_key(album_id: str, artist: str, album: str) -> str:
    """The want key of an album in the Spotify cache: its Spotify id, or its name
    (``manual_key``) when the cache has no id for it."""
    return album_id or manual_key(artist, album)


def blocklist_norm(text: str | None) -> str:
    """Canonical blocklist key matching beets' normalization rules:
    strip feat. tail, NFKD+casefold, map English number words 0..12,
    drop standalone 'the' only when non-empty remains ('The The' -> 'thethe'),
    and strip all non-alphanumeric characters including underscores."""
    if not text:
        return ""
    s = strip_feat(text)
    s = _fold(s)
    s = _NUMWORD_RE.sub(lambda m: _NUMWORDS[m.group(0)], s)
    candidate = _THE_WORD_RE.sub("", s)
    if _PUNCT_UNDERSCORE_RE.sub("", candidate):
        s = candidate
    return _PUNCT_UNDERSCORE_RE.sub("", s)


def period_start(mb_date: str) -> str:
    """First day a year- or month-precision MusicBrainz date can mean
    ("2026" -> "2026-01-01", "2026-09" -> "2026-09-01")."""
    d = mb_date[:10]
    return d + "0000-01-01"[len(d):]


def period_end(mb_date: str) -> str:
    """Last day a year- or month-precision MusicBrainz date can mean
    ("2026" -> "2026-12-31", "2026-09" -> "2026-09-31"), comparable as a
    string with full dates."""
    d = mb_date[:10]
    return d + "0000-12-31"[len(d):]


def compile_playlist_exclude(pattern: str) -> re.Pattern[str] | None:
    """Compile HUNTARR_PLAYLIST_EXCLUDE; an invalid regex is logged and ignored."""
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        log.warning("ignoring invalid HUNTARR_PLAYLIST_EXCLUDE regex %r: %s", pattern, exc)
        return None


def extract_match_tokens(norm_text: str | None) -> list[str]:
    """Extract search/match tokens from normalized text.

    Prefers tokens with ``len > 2``, falling back to ALL non-empty tokens
    when none exceed length 2 (handles U2, R.E.M., The XX, OK Go, 21, IV, X).
    """
    if not norm_text:
        return []
    tokens = [t for t in norm_text.split() if t]
    long_tokens = [t for t in tokens if len(t) > 2]
    return long_tokens if long_tokens else tokens


def tokens_match_path(
    tokens: list[str],
    hay_norm: str | None,
    require_all: bool = False,
) -> bool:
    """Match tokens against normalized haystack using whole-token set membership
    plus joined-initialism check (e.g. ``"rem"`` for ``["r", "e", "m"]``).

    Fails closed (returns False) when ``tokens`` or ``hay_norm`` is empty.
    """
    if not tokens or not hay_norm:
        return False
    hay_words = set(hay_norm.split())
    if not hay_words:
        return False
    matched = (
        all(t in hay_words for t in tokens)
        if require_all
        else any(t in hay_words for t in tokens)
    )
    if matched:
        return True
    if len(tokens) >= 2 and all(len(t) == 1 for t in tokens):
        return "".join(tokens) in hay_words
    return False


def resolve_under(base: Path, candidate: Path) -> Path | None:
    """Resolve symlinks on *candidate* and verify strict containment under
    *base.resolve()*. Rejects NUL bytes and returns None on any violation."""
    try:
        b_raw = os.fsdecode(os.fspath(base))
        c_raw = os.fsdecode(os.fspath(candidate))
        if "\x00" in b_raw or "\x00" in c_raw:
            return None
        resolved_base = Path(b_raw).resolve()
        resolved_cand = Path(c_raw).resolve()
        if not resolved_cand.is_relative_to(resolved_base):
            return None
        return resolved_cand
    except (OSError, ValueError):
        return None


def is_safe_segment(s: str) -> bool:
    """Whether *s* is one path segment: not empty, ``.`` or ``..``, and free of
    ``/`` and NUL."""
    return bool(s) and "/" not in s and s not in (".", "..") and "\x00" not in s


def walk_confined(root: Path, *, max_files: int = 400) -> list[dict[str, Any]]:
    """The files under *root*, up to *max_files*, skipping any symlink escaping *root*."""
    files: list[dict[str, Any]] = []
    for r, _d, fs in os.walk(root):
        for f in sorted(fs):
            fp = Path(r) / f
            if resolve_under(root, fp) is None:
                continue
            try:
                size = fp.stat().st_size
            except OSError:
                size = 0
            files.append({
                "name": str(fp.relative_to(root)),
                "size": size,
                "audio": fp.suffix.lower() in AUDIO_EXTENSIONS,
            })
            if len(files) >= max_files:
                return files
    return files


def _match_prefix(s: str, prefix: str) -> str | None:
    p = prefix.rstrip("/")
    if not p:
        return s.lstrip("/") if s.startswith("/") else None
    if s == p:
        return ""
    if s.startswith(p + "/"):
        return s[len(p) + 1:].lstrip("/")
    return None


def _resolve_mapped_root(raw: str, base: Path, beets_root: str) -> Path | None:
    for prefix in dict.fromkeys((beets_root, str(base))):
        rel = _match_prefix(raw, prefix)
        if rel is not None:
            cand = base / rel if rel else base
            return resolve_under(base, cand)
    return None


def container_to_host_path(
    cfg: Any,
    raw_path: str | bytes | None,
    allow_quarantine: bool = False,
) -> Path | None:
    """Map a beets-container path (under ``cfg.effective_beets_music_root``, or
    ``cfg.effective_beets_quarantine_root`` when *allow_quarantine* is True) onto
    huntarr's host mount, strictly confined beneath ``cfg.music_root`` /
    ``cfg.quarantine_dir``.

    Returns None for unmapped paths, NUL bytes, or path traversals.
    """
    if raw_path is None:
        return None
    s = os.fsdecode(raw_path) if isinstance(raw_path, (bytes, bytearray)) else str(raw_path)
    if not s or "\x00" in s:
        return None

    hit = _resolve_mapped_root(s, Path(cfg.music_root), cfg.effective_beets_music_root)
    if hit is not None:
        return hit

    if allow_quarantine:
        return _resolve_mapped_root(
            s, Path(cfg.quarantine_dir), cfg.effective_beets_quarantine_root
        )

    return None


def dir_leaf(path: str | None) -> str:
    """Return the final non-empty path component across POSIX or Windows slashes."""
    if not path:
        return ""
    cleaned = str(path).rstrip("/\\").replace("\\", "/")
    return cleaned.rsplit("/", 1)[-1] if cleaned else ""


def extract_year(date_str: str | None) -> int:
    """Extract a leading 4-digit year from an ISO-like date string, or 0."""
    if not date_str:
        return 0
    s = str(date_str).strip()
    return int(s[:4]) if len(s) >= 4 and s[:4].isdigit() else 0


# A Discover download's want: one peer's folder, tracked until its transfer ends and
# never hunted, since its name is a folder's, not an album's.
BROWSE_KEY_PREFIX = "browse:"

# Keys of wants bound to one beets album or one browse download: never merged with
# another want for the same album.
_BOUND_KEY_PREFIXES = ("upgrade:", "gapfill:", "recovery:", BROWSE_KEY_PREFIX)


def browse_key(username: str, leaf: str) -> str:
    """The want key of a Discover download of *leaf* from *username*."""
    return f"{BROWSE_KEY_PREFIX}{username}:{leaf[:80]}"


def extract_rgid_from_key(key: str | None) -> str | None:
    """Extract a MusicBrainz release-group ID from a want key, if present."""
    if not key:
        return None
    s = str(key)
    for prefix in ("request:rg:", "release:rg:"):
        if s.startswith(prefix):
            val = s[len(prefix):].strip()
            return val or None
    return None


def bound_kind(key: str) -> str:
    """What a bound want key is for (``'upgrade'``, ``'gapfill'``, ``'recovery'``,
    ``'browse'``), or ``''`` for an album wanted as such. Its key, not its sources, says
    so: clearing an upgrade want's program never makes it a lossy hunt."""
    for prefix in _BOUND_KEY_PREFIXES:
        if key.startswith(prefix):
            return prefix[:-1]
    return ""


def lossless_only(key: str) -> bool:
    """Whether only a lossless copy satisfies the want: an upgrade want, by its key, so
    clearing its program and retrying it never makes it a lossy hunt."""
    return bound_kind(key) == "upgrade"


def split_source_label(label: str) -> tuple[str, str]:
    """A want source label is ``kind`` or ``kind:name``: ``'playlist:Road Trip'`` →
    ``('playlist', 'Road Trip')``, ``'drop'`` → ``('drop', '')``."""
    kind, _, name = label.partition(":")
    return kind, name


@dataclass(frozen=True)
class AlbumIdentity:
    """Canonical identity of a wanted album across its want keys: the MusicBrainz
    release group (``rgid``), or artist + title (``names``, see ``identity_name``) and
    ``year``, at a size (``tracks``). Empty fields, year 0 and 0 tracks are unknown. A
    compilation, a name that normalises to nothing and a bound key have no name identity;
    a bound key matches nothing.

    Two keys merge into one want only when they surely name one album: duplicates are
    safe, wrong merges aren't. A title-track single, EP or maxi-single and its album share
    artist, title and year, so names match only at close sizes: the same album listed with
    or without a few bonus tracks. An unknown size is no evidence either way."""

    rgid: str
    names: str
    year: int
    tracks: int

    @staticmethod
    def stored(key: str, artist: str, album: str) -> tuple[str, str]:
        """The ``(rgid, names)`` a want stores (``ident_rgid``, ``ident_names``); its year
        and size are its own columns."""
        if key.startswith(_BOUND_KEY_PREFIXES):
            return "", ""
        a = identity_name(_FEAT_RE.sub("", artist or ""))
        b = identity_name(album)
        named = a and b and a not in _COMPILATION_ARTISTS
        return extract_rgid_from_key(key) or "", f"{a}|{b}" if named else ""

    @classmethod
    def of(cls, key: str, artist: str, album: str, year: int, tracks: int | None) -> AlbumIdentity:
        return cls(*cls.stored(key, artist, album), year or 0, tracks or 0)

    def matches(self, other: AlbumIdentity) -> bool:
        """The same album: the same release group when both know theirs, else the same
        names in the same known year where neither size is under three quarters of the
        other."""
        if self.rgid and other.rgid:
            return self.rgid == other.rgid
        small, large = sorted((self.tracks, other.tracks))
        return (
            bool(self.names)
            and self.names == other.names
            and 0 != self.year == other.year
            and not (small and 4 * small < 3 * large)
        )


def grab_provider(username: str | None) -> str:
    """Classify a want's ``grabbed_username`` into its acquisition provider.

    Returns ``"prowlarr"``, ``"ytmusic"``, ``"soulseek"``, or ``""``.
    """
    u = (username or "").strip()
    if not u:
        return ""
    if u.startswith("prowlarr:"):
        return "prowlarr"
    if u == "ytmusic" or u.startswith("ytmusic:"):
        return "ytmusic"
    return "soulseek"


def is_external_grab(username: str | None) -> bool:
    """True when *username* denotes a non-Soulseek grab (Prowlarr or YouTube Music).

    External grabs must never be sent to ``slskd.cancel_dir()``, never recorded
    in Soulseek ``peer_stats``, and never auto-banned as Soulseek peers.
    """
    return grab_provider(username) in ("prowlarr", "ytmusic")


def tail_file(path: str | os.PathLike[str], lines: int = 200, max_bytes: int = 262_144) -> str:
    """Read the last *lines* lines of *path* (bounded by *max_bytes*)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(raw.splitlines()[-lines:])


def escape_like(term: str, escape: str = "\\") -> str:
    """Escape LIKE metacharacters (escape char, %, _) for ``LIKE ? ESCAPE '\\'``."""
    return (
        term.replace(escape, escape + escape)
        .replace("%", escape + "%")
        .replace("_", escape + "_")
    )


def chunked(seq: Iterable[T], size: int = 400) -> Iterator[list[T]]:
    """Yield slices of *seq* of at most *size* items (safe below SQLite's limit)."""
    if size <= 0:
        raise ValueError("chunk size must be positive")
    buf: list[T] = []
    for item in seq:
        buf.append(item)
        if len(buf) >= size:
            yield buf
            buf = []
    if buf:
        yield buf


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """Atomically write *data* to *path* via a sibling temp file + fsync + replace.

    When *mode* is provided (e.g. ``0o600`` for secrets), the file is created
    directly with that mode before any bytes are written.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    create_mode = 0o644 if mode is None else mode
    fd = -1
    tmp: Path | None = None
    for _ in range(16):
        cand = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_EXCL, create_mode)
            tmp = cand
            break
        except FileExistsError:
            continue
    if tmp is None or fd < 0:
        raise OSError(f"could not allocate unique temp file for {path}")

    f = None
    try:
        f = os.fdopen(fd, "wb")
        fd = -1  # owned by file object now
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        if mode is not None:
            os.fchmod(f.fileno(), mode)
        f.close()
        f = None
        os.replace(tmp, path)
    except Exception:
        if f is not None:
            with contextlib.suppress(OSError):
                f.close()
        elif fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    # Make the rename itself durable. Best effort: some filesystems cannot
    # open or fsync a directory, and the new contents are already in place.
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def atomic_write_text(
    path: Path,
    text: str,
    mode: int | None = None,
    encoding: str = "utf-8",
) -> None:
    """Atomically write UTF-8 text to *path*."""
    atomic_write_bytes(path, text.encode(encoding), mode=mode)


def atomic_write_json(
    path: Path,
    obj: Any,
    mode: int | None = None,
    indent: int | None = 2,
) -> None:
    """Atomically serialize *obj* as JSON and write to *path*."""
    atomic_write_text(path, json.dumps(obj, indent=indent), mode=mode)


def read_json_dict(path: Path) -> dict[str, Any]:
    """The JSON object stored at *path*, or ``{}`` when it is missing,
    unreadable, or not an object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


__all__ = [
    "ARTIST_SOURCE_KINDS",
    "AUDIO_EXTENSIONS",
    "BROWSE_KEY_PREFIX",
    "DEFAULT_SOURCE_KIND_RANK",
    "LOSSLESS_EXTENSIONS",
    "LOSSLESS_FORMATS",
    "LOSSLESS_SQL",
    "MANUAL_KEY_PREFIX",
    "OPEN_STATUSES",
    "PRIORITY_DEFAULT",
    "PRIORITY_MAX",
    "PRIORITY_MIN",
    "PRIORITY_OPERATOR",
    "PRIORITY_URGENT",
    "PROGRAM_KINDS",
    "SOURCE_KIND_RANK",
    "WANT_STATUSES",
    "AlbumIdentity",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "backoff_delay",
    "blocklist_norm",
    "bound_kind",
    "browse_key",
    "chunked",
    "clamp_priority",
    "compile_playlist_exclude",
    "container_to_host_path",
    "counted_misses",
    "dir_leaf",
    "env_get",
    "escape_like",
    "extract_match_tokens",
    "extract_rgid_from_key",
    "extract_year",
    "fold_and",
    "grab_provider",
    "identity_name",
    "is_external_grab",
    "is_safe_segment",
    "library_want_key",
    "lossless_only",
    "manual_key",
    "misses_exhausted",
    "norm_album",
    "norm_artist",
    "normalize",
    "parse_library_want_key",
    "period_end",
    "read_json_dict",
    "request_key",
    "resolve_under",
    "split_source_label",
    "spotify_want_key",
    "strip_feat",
    "tail_file",
    "tokens_match_path",
    "walk_confined",
]
