"""YouTube Music Tier-3 fallback client (official album/single matcher + yt-dlp).

Layer 3 — imports Layer 0-1 only (config, domain, http_client).

Design invariants:
  * Searches YouTube Music official Albums & Singles (never arbitrary YouTube
    videos) and verifies normalized artist + album + track-count fit.
  * Never satisfies lossless upgrade wants (callers enforce `Want.lossless_only`).
  * Supports optional YouTube Premium sign-in via Netscape `cookies.txt` or a
    pasted `Cookie:` header from `music.youtube.com` (stored `0600` in
    `/state/yt_cookies.txt`, never logged or echoed back).
  * Unlocks 256 kbps AAC (format 141, native `.m4a`, zero re-encode) when
    signed into YouTube Premium, falling back gracefully to 160 kbps Opus (251)
    or 128 kbps AAC (140) on free accounts.
  * Stages downloads inside a dot-prefixed temp folder inside `ytmusic_drop_dir`
    and atomically renames into place only after all tracks finish, so external
    beets watchers never see half-downloaded folders.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from huntarr import domain, http_client, lock, matching, proc_registry
from huntarr.config import HuntarrConfig

log = logging.getLogger("huntarr.ytmusic")

_COOKIES_LOCK = threading.Lock()

# The longest one album download may run (the yt-dlp timeout).
MAX_DOWNLOAD_SECONDS = 900

# Reliable, always-available official YouTube Music audio track used ONLY for
# read-only format-availability probing (detects whether Premium format 141 is unlocked).
_PROBE_TRACK_URL = "https://music.youtube.com/watch?v=dQw4w9WgXcQ"

_AUTH_COOKIE_NAMES = frozenset({
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "LOGIN_INFO",
    "HSID",
    "SID",
})

_JUNK_WORDS = frozenset({
    "karaoke",
    "nightcore",
    "slowed",
    "reverb",
    "8d",
    "tribute",
    "lullaby",
    "ringtone",
    "backing",
})

# Artist points of an album match: the wanted artist alone, or among the
# credited artists of a collaboration (``matching.credit_match``).
_CREDIT_SCORES = {"same": 40.0, "collab": 32.0}

_SAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# A pass-driven download must end this long before the pass deadline so the
# rest of the pass (sync, artist watch, mirror) still runs.
_DEADLINE_MARGIN_S = 60.0
_STAGING_PREFIX = ".huntarr_yt_"
# Private cookie-jar copies live in this folder beside the canonical jar.
_COOKIE_COPY_DIR = "yt_cookie_copies"
_COOKIE_COPY_PREFIX = "huntarr_ytcookies_"
# A run's private folder (staging, cookie copy) holds this lock file while
# the run lasts; the orphan sweep removes only folders whose lock it can take.
_RUN_LOCK = ".lock"
# A second guard: a folder younger than this is kept even when unlocked, as
# its run may not hold the lock yet. Far beyond the longest yt-dlp run (900 s).
_ORPHAN_AGE_S = 3600.0
# yt-dlp reads its proxy from the environment, which (unlike argv) other
# processes cannot see. An inherited bypass list would let traffic skip it.
_PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_NO_PROXY_ENV_VARS = ("NO_PROXY", "no_proxy")
_PR_SET_PDEATHSIG = 1  # <linux/prctl.h>
# A proxy password shorter than this is hidden in yt-dlp output only where it
# sits in a URL, since on its own it matches too much other text.
_MIN_BARE_PASSWORD_LEN = 6

# yt-dlp says this for every music.youtube.com playlist. The URL stays on
# music.youtube.com regardless: that host picks the music clients, which are
# what offer the Premium 256k AAC format 141.
_BENIGN_YTDLP_WARNINGS = ("YouTube Music is not directly supported. Redirecting to",)


class YtMusicError(RuntimeError):
    """Raised when YouTube Music search, probe, or download fails."""


class YtMusicDeferred(YtMusicError):
    """No verdict on the candidate (the pass deadline cut the download short,
    or yt-dlp could not be run): retry later without marking it tried."""


class YtMusicUnavailable(YtMusicDeferred):
    """Downloads cannot work here at all (yt-dlp missing or not executable,
    no writable drop folder): no candidate is to blame, and no other
    download would fare better until the setup is fixed."""


@dataclass(frozen=True)
class YtAlbumCandidate:
    browse_id: str
    playlist_id: str
    title: str
    credits: tuple[str, ...]  # one entry per credited artist, as YouTube Music lists them
    year: int | None
    track_count: int
    kind: str  # "album" | "single" | "ep"
    url: str
    score: float
    thumbnail: str = ""
    tracks: tuple[str, ...] = ()

    @property
    def artist(self) -> str:
        """The credits as one display name ("Tony Bennett, Lady Gaga")."""
        return ", ".join(self.credits)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "artist": self.artist}


@dataclass(frozen=True)
class YtGrabResult:
    playlist_id: str
    artist: str
    album: str
    dir_path: str
    track_count: int
    files: tuple[str, ...]
    premium_audio: bool
    format_note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---- Cookie jar helpers (0600, never leaked) --------------------------------


def _is_youtube_domain(dom: str) -> bool:
    d = dom.strip().lower().lstrip(".")
    return d == "youtube.com" or d.endswith(".youtube.com") or d == "google.com" or d.endswith(".google.com")


def _parse_netscape_line(line: str) -> tuple[str, str, str, str] | None:
    """Parse one Netscape cookie-jar line for YouTube/Google domains.

    Returns ``(domain, name, value, normalized_row)`` or ``None`` if ignored.
    """
    s = line.strip()
    if not s:
        return None
    if s.startswith("#HttpOnly_"):
        parts = s[len("#HttpOnly_"):].split("\t")
        prefix = "#HttpOnly_"
    elif s.startswith("#"):
        return None
    else:
        parts = s.split("\t")
        prefix = ""
    if len(parts) < 7:
        return None
    dom = parts[0].strip()
    name = parts[5].strip()
    val = parts[6].strip()
    if not (dom and name and val and _is_youtube_domain(dom)):
        return None
    return dom, name, val, prefix + "\t".join(parts[:7])


def parse_cookies_input(raw: str) -> str:
    """Normalize either a Netscape `cookies.txt` export OR a raw browser `Cookie:`
    header copied from `music.youtube.com` DevTools into a clean Netscape jar.

    Raises ValueError when input is empty or contains no YouTube/Google auth cookies.
    """
    text = (raw or "").strip()
    if not text:
        raise ValueError("cookie input is empty")

    # Detect Netscape cookie jar lines (7 tab-separated columns)
    netscape_rows: list[str] = []
    seen_names: set[str] = set()
    for line in text.splitlines():
        parsed = _parse_netscape_line(line)
        if parsed is not None:
            _dom, name, _val, row = parsed
            seen_names.add(name)
            netscape_rows.append(row)

    if netscape_rows:
        if not (seen_names & _AUTH_COOKIE_NAMES):
            raise ValueError(
                "cookies.txt has no YouTube sign-in cookies (missing SAPISID / LOGIN_INFO) — "
                "make sure you are signed into music.youtube.com before exporting"
            )
        return "# Netscape HTTP Cookie File\n" + "\n".join(netscape_rows) + "\n"

    # Otherwise parse a pasted HTTP `Cookie:` header (`NAME=VALUE; NAME2=VALUE2`)
    header = text
    if header.lower().startswith("cookie:"):
        header = header.split(":", 1)[1].strip()
    pairs: list[tuple[str, str]] = []
    for chunk in header.split(";"):
        chunk = chunk.strip()
        if "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v and "\t" not in k and "\n" not in k and "\t" not in v and "\n" not in v:
            pairs.append((k, v))
            seen_names.add(k)

    if not pairs or not (seen_names & _AUTH_COOKIE_NAMES):
        raise ValueError(
            "expected a Netscape cookies.txt export or a Cookie header from music.youtube.com "
            "containing YouTube auth cookies (SAPISID / LOGIN_INFO)"
        )

    expiry = str(int(time.time()) + 365 * 86_400)
    out = ["# Netscape HTTP Cookie File"]
    for k, v in pairs:
        secure = "TRUE" if k.startswith("__Secure-") else "FALSE"
        out.append(f".youtube.com\tTRUE\t/\t{secure}\t{expiry}\t{k}\t{v}")
    return "\n".join(out) + "\n"


def cookies_status(cookies_path: Path | None) -> dict[str, Any]:
    """Return sanitized metadata about the stored YouTube cookie jar (never leaks values)."""
    empty = {
        "connected": False,
        "cookie_count": 0,
        "has_auth_cookies": False,
        "mtime": None,
    }
    if cookies_path is None or not cookies_path.is_file():
        return empty
    count = 0
    names: set[str] = set()
    try:
        st = cookies_path.stat()
        for line in cookies_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parsed = _parse_netscape_line(line)
            if parsed is not None:
                count += 1
                names.add(parsed[1])
        has_auth = bool(names & _AUTH_COOKIE_NAMES)
        return {
            "connected": has_auth and count > 0,
            "cookie_count": count,
            "has_auth_cookies": has_auth,
            "mtime": int(st.st_mtime),
        }
    except OSError:
        return empty


def save_cookies(cookies_path: Path, raw: str, probe_cache: Path | None = None) -> dict[str, Any]:
    """Validate and atomically save YouTube cookies with 0600 permissions under a file lock."""
    normalized = parse_cookies_input(raw)
    cookies_path = Path(cookies_path)
    cookies_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cookies_path.parent / f".{cookies_path.name}.lock"
    with _COOKIES_LOCK, lock.hold(lock_path, blocking=True):
        domain.atomic_write_text(cookies_path, normalized, mode=0o600)
        if probe_cache is not None:
            try:
                probe_cache.unlink(missing_ok=True)
            except OSError:
                pass
    return cookies_status(cookies_path)


def delete_cookies(cookies_path: Path | None, probe_cache: Path | None = None) -> None:
    """Remove the cookie jar, every private copy of it (live runs have
    already loaded theirs) and the probe cache."""
    if cookies_path is not None:
        cp = Path(cookies_path)
        if cp.parent.is_dir():
            lock_path = cp.parent / f".{cp.name}.lock"
            with _COOKIES_LOCK, lock.hold(lock_path, blocking=True):
                for path in (cp, *_cookie_copy_dir(cp).glob(f"{_COOKIE_COPY_PREFIX}*")):
                    try:
                        if path.is_dir() and not path.is_symlink():
                            shutil.rmtree(path)
                        else:
                            path.unlink(missing_ok=True)
                    except OSError:
                        pass
                if probe_cache is not None:
                    try:
                        probe_cache.unlink(missing_ok=True)
                    except OSError:
                        pass
            return
        try:
            cp.unlink(missing_ok=True)
        except OSError:
            pass
    if probe_cache is not None:
        try:
            probe_cache.unlink(missing_ok=True)
        except OSError:
            pass


def probe_cache_path(cfg: HuntarrConfig) -> Path:
    return cfg.state_dir / "yt_probe.json"


def read_probe_cache(cfg: HuntarrConfig) -> dict[str, Any] | None:
    p = probe_cache_path(cfg)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ---- Binary & runtime checks ------------------------------------------------


def ytdlp_available() -> bool:
    return shutil.which("yt-dlp") is not None


def _base_ytdlp_cmd() -> list[str]:
    cmd = ["yt-dlp", "--no-progress"]
    if shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])
    elif shutil.which("deno"):
        cmd.extend(["--js-runtimes", "deno"])
    return cmd


def _sweep_orphans(parent: Path, pattern: str) -> None:
    """Remove *pattern* entries of *parent* left behind by a process killed
    mid-run. A live run holds its folder's ``_RUN_LOCK``, so a folder goes
    only once that lock can be taken: age alone is no proof, as the wall
    clock can jump. Anything younger than ``_ORPHAN_AGE_S`` stays too, as
    its run may not hold the lock yet; on a filesystem that cannot lock,
    that age check is the only guard. Plain files predate the run locks."""
    cutoff = time.time() - _ORPHAN_AGE_S
    for path in parent.glob(pattern):
        try:
            if path.lstat().st_mtime >= cutoff:
                continue
            if path.is_dir() and not path.is_symlink():
                with lock.hold_advisory(path / _RUN_LOCK):
                    shutil.rmtree(path)
            else:
                path.unlink()
        except (OSError, lock.LockBusy):
            continue
        log.info("removed orphaned yt-dlp leftover %s", path)


@contextmanager
def _run_folder(parent: Path, prefix: str, *, mode: int) -> Iterator[Path]:
    """A new folder *prefix*<random> in *parent* for one run, holding its
    ``_RUN_LOCK`` until the run ends so no sweep takes it for an orphan
    (where the filesystem can lock), and removed then unless the run has
    moved it away."""
    path = parent / f"{prefix}{secrets.token_hex(6)}"
    path.mkdir(mode=mode)
    try:
        with lock.hold_advisory(path / _RUN_LOCK):
            yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _cookie_copy_dir(cookies_path: Path) -> Path:
    return cookies_path.parent / _COOKIE_COPY_DIR


@contextmanager
def _private_cookie_jar(cookies_path: Path | None) -> Iterator[Path | None]:
    """yt-dlp rewrites its ``--cookies`` jar on exit, so each run gets a
    private 0600 copy in its own run folder, inside a 0700 folder beside the
    canonical jar, deleted afterwards (or swept by a later run, jar or not,
    if this process is killed first). ``save_cookies`` replaces the
    canonical file atomically, so a plain read is consistent."""
    if cookies_path is None:
        yield None
        return
    copies = _cookie_copy_dir(cookies_path)
    if copies.is_dir():
        _sweep_orphans(copies, f"{_COOKIE_COPY_PREFIX}*")
    data: bytes | None = None
    try:
        data = cookies_path.read_bytes()
    except (FileNotFoundError, IsADirectoryError):
        pass
    if data is None:
        yield None
        return
    copies.mkdir(mode=0o700, exist_ok=True)
    with _run_folder(copies, _COOKIE_COPY_PREFIX, mode=0o700) as run:
        copy = run / "cookies.txt"
        with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
            fh.write(data)
        yield copy


def _redact_proxy(cfg: HuntarrConfig, text: str) -> str:
    """Hide the proxy URL (it may embed credentials) in yt-dlp output, and
    its password, plain or %-encoded, wherever it sits in a URL
    (":<password>@"). A password of ``_MIN_BARE_PASSWORD_LEN`` or more
    characters is hidden on its own too; a shorter one would hide every word
    that happens to contain it."""
    proxy = cfg.ytmusic_proxy
    if not proxy:
        return text
    hidden = {proxy: "<proxy>"}
    try:
        password = urllib.parse.urlsplit(proxy).password
    except ValueError:
        password = None
    if password:
        plain = urllib.parse.unquote(password)
        for form in (password, plain, urllib.parse.quote(plain), urllib.parse.quote(plain, safe="")):
            hidden.setdefault(f":{form}@", ":<redacted>@")
            if len(plain) >= _MIN_BARE_PASSWORD_LEN:
                hidden.setdefault(form, "<redacted>")
    for secret in sorted(hidden, key=len, reverse=True):
        text = text.replace(secret, hidden[secret])
    return text


def _log_ytdlp_warnings(stderr: str) -> None:
    """Log each distinct yt-dlp warning once (e.g. a missing JS runtime),
    except the ones every grab prints and nobody needs to act on."""
    for line in dict.fromkeys(raw.strip() for raw in stderr.splitlines()):
        if line.startswith("WARNING:") and not any(b in line for b in _BENIGN_YTDLP_WARNINGS):
            log.warning("yt-dlp %s", line)


def _die_with_parent_hook() -> Callable[[], None] | None:
    """A pre-exec hook (Linux only) that has the kernel SIGKILL yt-dlp when
    the thread that started it dies; ``_run_ytdlp`` blocks that thread until
    yt-dlp exits, so in effect when this process dies. yt-dlp runs in its own
    session, so a force cancel (SIGKILL to the job's process group) or any
    exit that skips cleanup would otherwise leave it running. yt-dlp's own
    children (ffmpeg, the JS runtime) are not covered; they end within
    seconds once yt-dlp is gone.

    Best effort: a failed ``prctl`` (e.g. under a seccomp filter) is ignored
    rather than blocking downloads. The hook only calls ``prctl`` and
    ``getppid`` and takes no lock another thread could hold at fork time, so
    the stdlib's warning about ``preexec_fn`` with threads does not bite."""
    if not sys.platform.startswith("linux"):
        return None
    prctl = ctypes.CDLL(None).prctl
    option, sig = ctypes.c_int(_PR_SET_PDEATHSIG), ctypes.c_ulong(signal.SIGKILL)
    parent = os.getpid()

    def _hook() -> None:
        prctl(option, sig)
        if os.getppid() != parent:  # the parent died before prctl took effect
            os._exit(1)

    return _hook


@contextmanager
def _sigterm_raises_exit() -> Iterator[None]:
    """While yt-dlp runs in its own session, turn SIGTERM (job cancel,
    scheduler deadline kill) into ``SystemExit`` so callers' cleanup kills
    yt-dlp and removes staging. Handlers can only be set on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _exit(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, _exit)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


def _run_ytdlp(
    cfg: HuntarrConfig, args: list[str], *, timeout: float, die_with_parent: bool
) -> subprocess.CompletedProcess[str]:
    """Run yt-dlp in its own session, tracked in ``proc_registry`` from spawn
    until its exit status is collected, so the PID-1 reaper never takes it. On
    timeout or interruption the whole process group (ffmpeg, JS runtime) is
    killed before the exception propagates. With *die_with_parent* (Linux)
    yt-dlp also dies with this process: for a pass or job subprocess. PID 1
    (the web UI) passes False: its death ends the container anyway, and its
    threaded server should not run a pre-exec hook. The proxy is passed
    through the environment, never argv, and redacted from the output;
    cookies go through a private copy of the jar."""
    env = dict(os.environ)
    if cfg.ytmusic_proxy:
        env.update(dict.fromkeys(_PROXY_ENV_VARS, cfg.ytmusic_proxy))
        for var in _NO_PROXY_ENV_VARS:
            env.pop(var, None)
    with _sigterm_raises_exit(), _private_cookie_jar(cfg.ytmusic_cookies_file) as jar:
        cmd = _base_ytdlp_cmd() + (["--cookies", str(jar)] if jar else []) + args
        proc = proc_registry.spawn(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
            preexec_fn=_die_with_parent_hook() if die_with_parent else None,
        )
        try:
            with proc:
                try:
                    out, err = proc.communicate(timeout=timeout)
                except BaseException:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    raise
        finally:
            proc_registry.unregister(proc)
    out, err = _redact_proxy(cfg, out), _redact_proxy(cfg, err)
    _log_ytdlp_warnings(err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _make_ytm_client(cfg: HuntarrConfig):
    try:
        from ytmusicapi import YTMusic
    except ImportError as exc:
        raise YtMusicError("ytmusicapi is not installed in this image") from exc
    sess = http_client.build_requests_session(
        timeout=20.0,
        proxy=cfg.ytmusic_proxy or None,
    )
    return YTMusic(requests_session=sess)


# ---- Account / Premium probe ------------------------------------------------


def _probe_fail(cfg: HuntarrConfig, error: str, signed_in: bool) -> dict[str, Any]:
    res = {
        "ok": False,
        "premium": False,
        "max_audio": None,
        "best_format_id": None,
        "error": error,
        "checked_ts": int(time.time()),
        "signed_in": signed_in,
    }
    domain.atomic_write_json(probe_cache_path(cfg), res)
    return res


def probe_account(cfg: HuntarrConfig, *, test_url: str = _PROBE_TRACK_URL) -> dict[str, Any]:
    """Verify yt-dlp connectivity and whether YouTube Premium 256k AAC (format 141) is unlocked."""
    c_stat = cookies_status(cfg.ytmusic_cookies_file)
    signed_in = bool(c_stat["connected"])
    if not ytdlp_available():
        return _probe_fail(cfg, "yt-dlp binary is not installed in this container", signed_in)

    args = [
        "--dump-single-json",
        "--no-download",
        "--no-playlist",
        test_url,
    ]
    try:
        # Runs inside PID 1 (the web UI).
        proc = _run_ytdlp(cfg, args, timeout=45, die_with_parent=False)
    except subprocess.TimeoutExpired:
        return _probe_fail(cfg, "yt-dlp probe timed out (45s)", signed_in)
    except OSError as exc:
        return _probe_fail(cfg, f"could not run yt-dlp: {exc}", signed_in)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "yt-dlp probe failed").strip().splitlines()
        msg = err[-1][:240] if err else "yt-dlp probe failed"
        return _probe_fail(cfg, msg, signed_in)

    try:
        info = json.loads(proc.stdout)
    except ValueError as exc:
        raise YtMusicError(f"yt-dlp returned invalid JSON: {exc}") from exc

    formats = info.get("formats") or []
    audio_only = [
        f
        for f in formats
        if (f.get("vcodec") in (None, "none")) and (f.get("acodec") not in (None, "none"))
    ]
    has_141 = any(
        str(f.get("format_id") or "") == "141"
        or (str(f.get("ext") or "") == "m4a" and float(f.get("abr") or 0) >= 240.0)
        for f in audio_only
    )
    best = max(
        audio_only,
        key=lambda f: (
            1 if str(f.get("format_id") or "") == "141" else 0,
            float(f.get("abr") or f.get("tbr") or 0),
        ),
        default=None,
    )
    if has_141:
        max_audio = "256 kbps AAC (YouTube Premium · format 141)"
        best_id = "141"
    elif best:
        abr = int(round(float(best.get("abr") or best.get("tbr") or 0)))
        ext = best.get("ext") or best.get("acodec") or "audio"
        best_id = str(best.get("format_id") or "")
        max_audio = f"{abr} kbps {ext} (free tier · format {best_id})"
    else:
        max_audio = "unknown"
        best_id = None

    res = {
        "ok": True,
        "premium": has_141,
        "max_audio": max_audio,
        "best_format_id": best_id,
        "error": None,
        "checked_ts": int(time.time()),
        "signed_in": c_stat["connected"],
    }
    domain.atomic_write_json(probe_cache_path(cfg), res)
    return res


def status_summary(cfg: HuntarrConfig) -> dict[str, Any]:
    """Full sanitized YouTube Music status for Settings UI and /api/ytmusic/status."""
    c_stat = cookies_status(cfg.ytmusic_cookies_file)
    probe = read_probe_cache(cfg)
    drop = cfg.ytmusic_drop_dir
    drop_writable = bool(drop and drop.is_dir() and os.access(str(drop), os.W_OK))
    return {
        "enabled": cfg.ytmusic_fallback,
        "configured": cfg.ytmusic_configured,
        "ytdlp_available": ytdlp_available(),
        "drop_dir": str(drop) if drop else "",
        "drop_dir_writable": drop_writable,
        "after_misses": cfg.ytmusic_after_misses,
        "max_per_pass": cfg.ytmusic_max_per_pass,
        "proxy_configured": bool(cfg.ytmusic_proxy),
        "cookies": c_stat,
        "probe": probe,
    }


# ---- Strict YouTube Music official album/single matching --------------------


def _raw_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _has_unwanted_junk(want_album: str, cand_title: str) -> bool:
    extra_junk = (_raw_words(cand_title) & _JUNK_WORDS) - _raw_words(want_album)
    return bool(extra_junk)


def score_album_match(
    want_artist: str,
    want_album: str,
    cand_credits: tuple[str, ...],
    cand_title: str,
    *,
    want_year: int | None = None,
    cand_year: int | None = None,
    expected_tracks: int | None = None,
    cand_tracks: int | None = None,
) -> float:
    """Pure deterministic match score in [0.0, 100.0]; returns 0.0 for
    mismatches. *cand_credits* are the album's credited artists, one entry
    each (see ``matching.credit_match``)."""
    if _has_unwanted_junk(want_album, cand_title):
        return 0.0

    credit = matching.credit_match(want_artist, cand_credits)
    if credit is None:
        return 0.0
    artist_score = _CREDIT_SCORES[credit]

    walb = domain.norm_album(want_album)
    calb = domain.norm_album(cand_title)
    if not walb or not calb:
        return 0.0

    if walb == calb:
        album_score = 45.0
    else:
        wt = set(domain.extract_match_tokens(walb)) or set(walb.split())
        ct = set(domain.extract_match_tokens(calb)) or set(calb.split())
        if not wt or not ct:
            return 0.0
        jacc = len(wt & ct) / len(wt | ct)
        recall = len(wt & ct) / len(wt)
        if recall < 0.75 or jacc < 0.5:
            return 0.0
        album_score = 42.0 * (0.6 * recall + 0.4 * jacc)

    bonus = 0.0
    if want_year and cand_year:
        diff = abs(int(want_year) - int(cand_year))
        if diff == 0:
            bonus += 8.0
        elif diff == 1:
            bonus += 5.0
        elif diff > 5:
            bonus -= 6.0

    if expected_tracks and cand_tracks and expected_tracks > 0:
        ratio = cand_tracks / expected_tracks
        if 0.85 <= ratio <= 1.15:
            bonus += 7.0
        elif 0.5 <= ratio <= 1.5:
            bonus += 3.0
        elif ratio < 0.4 or ratio > 2.5:
            return 0.0

    return round(max(0.0, min(100.0, artist_score + album_score + bonus)), 2)


def _extract_artists(entry: dict[str, Any]) -> tuple[str, ...]:
    """The credited artists of a ytmusicapi result, one entry each. A result
    with no ``artists`` list but an ``artist`` string is credited to that
    whole string."""
    arts = entry.get("artists") or []
    names = tuple(str(a.get("name") or "").strip() for a in arts if isinstance(a, dict) and a.get("name"))
    whole = entry.get("artist")
    if not names and isinstance(whole, str) and whole.strip():
        return (whole.strip(),)
    return names


def _extract_year(raw: Any) -> int | None:
    if raw is None:
        return None
    y = domain.extract_year(str(raw))
    return y if y else None


def search_albums(
    cfg: HuntarrConfig,
    artist: str,
    album: str,
    *,
    year: int | None = None,
    expected_tracks: int | None = None,
    limit: int = 6,
    ytm_client: Any = None,
) -> list[YtAlbumCandidate]:
    """Search YouTube Music official Albums & Singles and return scored, verified candidates."""
    ytm = ytm_client or _make_ytm_client(cfg)
    query = f"{artist} {album}".strip()
    if not query:
        return []

    raw_hits: list[tuple[str, dict[str, Any]]] = []
    seen_browse: set[str] = set()
    try:
        for item in (ytm.search(query, filter="albums", limit=8) or []):
            bid = str(item.get("browseId") or "").strip()
            if not bid or bid in seen_browse:
                continue
            seen_browse.add(bid)
            raw_hits.append(("album", item))
    except Exception as exc:  # noqa: BLE001
        log.warning("ytmusic search (albums) failed for %r: %s", query, exc)

    # Singles and niche Release Radar drops often surface under `songs` with an
    # official `album.id` (MPREb_...) even when `albums` search omits them.
    try:
        for item in (ytm.search(query, filter="songs", limit=8) or []):
            alb = item.get("album") or {}
            bid = str(alb.get("id") or "").strip()
            if not bid or bid in seen_browse:
                continue
            seen_browse.add(bid)
            raw_hits.append(
                (
                    "single",
                    {
                        "browseId": bid,
                        "title": alb.get("name") or item.get("title") or "",
                        "artists": item.get("artists") or [],
                        "year": item.get("year"),
                        "thumbnails": item.get("thumbnails") or [],
                    },
                )
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("ytmusic search (songs) failed for %r: %s", query, exc)

    prelim: list[tuple[float, str, dict[str, Any]]] = []
    for filt, item in raw_hits:
        c_title = str(item.get("title") or "").strip()
        c_credits = _extract_artists(item)
        c_year = _extract_year(item.get("year"))
        sc = score_album_match(
            artist,
            album,
            c_credits,
            c_title,
            want_year=year,
            cand_year=c_year,
        )
        if sc >= 55.0:
            prelim.append((sc, filt, item))

    prelim.sort(key=lambda x: x[0], reverse=True)
    candidates: list[YtAlbumCandidate] = []
    for _, filt, item in prelim[: max(limit, 4)]:
        bid = str(item["browseId"])
        try:
            detail = ytm.get_album(bid) or {}
        except Exception as exc:  # noqa: BLE001
            log.debug("ytmusic get_album(%s) failed: %s", bid, exc)
            continue
        pl_id = str(detail.get("audioPlaylistId") or "").strip()
        if not pl_id:
            continue
        c_title = str(detail.get("title") or item.get("title") or "").strip()
        c_credits = _extract_artists(detail) or _extract_artists(item)
        c_year = _extract_year(detail.get("year") or item.get("year"))
        tracks_raw = detail.get("tracks") or []
        track_titles = tuple(str(t.get("title") or "").strip() for t in tracks_raw if t.get("title"))
        track_count = int(detail.get("trackCount") or len(tracks_raw) or 0)
        final_score = score_album_match(
            artist,
            album,
            c_credits,
            c_title,
            want_year=year,
            cand_year=c_year,
            expected_tracks=expected_tracks,
            cand_tracks=track_count or None,
        )
        if final_score < 60.0:
            continue
        thumbs = detail.get("thumbnails") or item.get("thumbnails") or []
        thumb = str(thumbs[-1].get("url") or "") if thumbs and isinstance(thumbs[-1], dict) else ""
        kind = str(detail.get("type") or filt).lower()
        candidates.append(
            YtAlbumCandidate(
                browse_id=bid,
                playlist_id=pl_id,
                title=c_title,
                credits=c_credits,
                year=c_year,
                track_count=track_count,
                kind=kind,
                url=f"https://music.youtube.com/playlist?list={pl_id}",
                score=final_score,
                thumbnail=thumb,
                tracks=track_titles[:40],
            )
        )

    candidates.sort(key=lambda c: (-c.score, abs((c.track_count or 0) - (expected_tracks or c.track_count or 0))))
    return candidates[:limit]


# ---- Atomic, tagged album download ------------------------------------------


def _safe_folder_component(text: str, fallback: str) -> str:
    """*text* made safe as part of a folder name, at most 90 UTF-8 bytes so
    the whole name stays under the usual 255-byte NAME_MAX."""
    cleaned = _SAFE_NAME_RE.sub(" ", (text or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned.encode()[:90].decode(errors="ignore") if cleaned else fallback


def _download_timeout_s(track_count: int) -> float:
    """yt-dlp's own time limit for an album: 45 s a track, from 3 minutes up to
    ``MAX_DOWNLOAD_SECONDS``."""
    return float(min(MAX_DOWNLOAD_SECONDS, max(180, max(track_count, 1) * 45)))


def download_album(
    cfg: HuntarrConfig,
    candidate: YtAlbumCandidate,
    *,
    artist_override: str | None = None,
    album_override: str | None = None,
    dry_run: bool = False,
    deadline: float | None = None,
) -> YtGrabResult:
    """Download a verified YouTube Music album/single into `cfg.ytmusic_drop_dir` atomically.

    Downloads into a dot-prefixed temp folder first so external beets watchers
    cannot pick up half-finished albums; renames into place once complete.
    With a pass *deadline* (epoch seconds) the download is capped to end
    ``_DEADLINE_MARGIN_S`` before it; a cut-short or never-started download
    raises ``YtMusicDeferred``, as does a local failure before the download
    (no staging folder, yt-dlp cannot start). ``YtMusicUnavailable`` (a
    deferral) means no download can work until the setup is fixed. A local
    failure after the download is a ``YtMusicError``, so the album is not
    downloaded again on every pass.
    """
    if not ytdlp_available():
        raise YtMusicUnavailable("yt-dlp is not installed in this container")
    drop = cfg.ytmusic_drop_dir
    if drop is None or not drop.is_dir():
        raise YtMusicUnavailable(
            "HUNTARR_YTMUSIC_DROP_DIR is not configured or not mounted — "
            "mount your beets incoming downloads folder to enable YouTube Music grabs"
        )
    if not os.access(str(drop), os.W_OK):
        raise YtMusicUnavailable(f"drop directory {drop} is not writable")

    eff_artist = (artist_override or candidate.artist or "Unknown Artist").strip()
    eff_album = (album_override or candidate.title or "Unknown Album").strip()
    year_tag = f" ({candidate.year})" if candidate.year else ""
    folder_name = f"{_safe_folder_component(eff_artist, 'Artist')} - {_safe_folder_component(eff_album, 'Album')}{year_tag} [YTMusic]"
    final_dir = drop / folder_name
    if final_dir.exists():
        final_dir = drop / f"{folder_name}_{secrets.token_hex(2)}"

    if dry_run:
        return YtGrabResult(
            playlist_id=candidate.playlist_id,
            artist=eff_artist,
            album=eff_album,
            dir_path=str(final_dir),
            track_count=candidate.track_count,
            files=(),
            premium_audio=bool((read_probe_cache(cfg) or {}).get("premium")),
            format_note="dry-run",
        )

    timeout_s = _download_timeout_s(candidate.track_count)
    capped = False
    if deadline is not None:
        budget = deadline - time.time() - _DEADLINE_MARGIN_S
        if budget <= 0:
            raise YtMusicDeferred("too close to the pass deadline to start a YouTube Music download")
        if budget < timeout_s:
            timeout_s, capped = budget, True

    _sweep_orphans(drop, f"{_STAGING_PREFIX}*")
    staging_folder = ExitStack()
    try:
        staging = staging_folder.enter_context(_run_folder(drop, _STAGING_PREFIX, mode=0o777))
    except (OSError, lock.LockBusy) as exc:
        raise YtMusicDeferred(f"could not create a staging folder in {drop}: {exc}") from exc

    sleep_s = max(0.0, float(cfg.ytmusic_sleep_seconds))

    # Prefer 141 (YouTube Premium 256k AAC native m4a) -> 251 (160k Opus) -> 140 (128k AAC) -> bestaudio.
    # Extract audio with `--audio-format best` so native m4a/opus are kept without lossy transcoding!
    args = [
        "-f", "141/251/140/bestaudio[ext=m4a]/bestaudio",
        "--extract-audio",
        "--audio-format", "best",
        "--embed-metadata",
        "--embed-thumbnail",
        "--convert-thumbnails", "jpg",
        "--parse-metadata", "playlist_index:%(track_number)s",
        "--print", "after_move:%(format_id)s\t%(abr)s\t%(ext)s\t%(filepath)s",
        "--no-overwrites",
        "--yes-playlist",
        "-o", str(staging / "%(playlist_index)02d - %(title).120B.%(ext)s"),
    ]
    if sleep_s > 0:
        args.extend(["--sleep-interval", f"{sleep_s:.1f}", "--max-sleep-interval", f"{sleep_s + 2.0:.1f}"])
    args.append(candidate.url)

    try:
        try:
            proc = _run_ytdlp(cfg, args, timeout=timeout_s, die_with_parent=True)
        except subprocess.TimeoutExpired as exc:
            if capped:
                raise YtMusicDeferred(
                    f"yt-dlp stopped after {timeout_s:.0f}s to honour the pass deadline"
                ) from exc
            raise YtMusicError(f"yt-dlp timed out after {timeout_s:.0f}s") from exc
        except (FileNotFoundError, PermissionError) as exc:
            raise YtMusicUnavailable(f"could not run yt-dlp: {exc}") from exc
        except OSError as exc:
            raise YtMusicDeferred(f"could not run yt-dlp: {exc}") from exc
        audio_files = sorted(
            p.name
            for p in staging.iterdir()
            if p.is_file() and p.suffix.lower() in domain.AUDIO_EXTENSIONS
        )
        if proc.returncode != 0 and not audio_files:
            err_lines = (proc.stderr or proc.stdout or "yt-dlp failed").strip().splitlines()
            raise YtMusicError(err_lines[-1][:260] if err_lines else "yt-dlp download failed")
        if not audio_files:
            raise YtMusicError("yt-dlp finished with zero audio files")
        # The same rule reconcile uses to call an album owned: a download
        # below it would land in the library and never count as owned. A
        # non-zero exit with enough tracks means some were unavailable.
        if candidate.track_count and len(audio_files) / candidate.track_count < cfg.owned_coverage:
            raise YtMusicError(
                f"incomplete YouTube Music download ({len(audio_files)}/{candidate.track_count} tracks)"
            )

        # Parse format lines emitted by `--print after_move:...`
        fmt_ids: set[str] = set()
        exts: set[str] = set()
        for line in (proc.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                fmt_ids.add(parts[0].strip())
                exts.add(parts[2].strip())

        premium = "141" in fmt_ids
        fmt_note = (
            "256k AAC (Premium format 141)"
            if premium
            else f"formats={','.join(sorted(fmt_ids)) or ','.join(sorted(exts)) or 'bestaudio'}"
        )

        # Drop the run lock before the rename, so a process killed in between
        # never leaves it in the album folder. The unlink refreshes the staging
        # folder's mtime, so the sweep's age guard covers the moment it is
        # unlocked.
        with suppress(OSError):
            (staging / _RUN_LOCK).unlink()
        # Atomically expose the finished album folder to beets' watcher
        os.replace(str(staging), str(final_dir))
        return YtGrabResult(
            playlist_id=candidate.playlist_id,
            artist=eff_artist,
            album=eff_album,
            dir_path=str(final_dir),
            track_count=len(audio_files),
            files=tuple(audio_files),
            premium_audio=premium,
            format_note=fmt_note,
        )
    except OSError as exc:
        raise YtMusicError(f"could not finish the downloaded album locally: {exc}") from exc
    finally:
        staging_folder.close()
