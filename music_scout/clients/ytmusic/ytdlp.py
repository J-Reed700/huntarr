"""Running yt-dlp: the command, its proxy and private cookie jar, and the
lock-held run folders its runs work in.

Layer 3 — imports Layer 0-1 only (config, http_client, lock, proc_registry).
"""
from __future__ import annotations

import logging
import os
import secrets
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from music_scout.clients.ytmusic.cookies import COOKIE_COPY_PREFIX, cookie_copy_dir
from music_scout.core import lock
from music_scout.core.config import MusicScoutConfig
from music_scout.infra import http_client, proc_registry

log = logging.getLogger("music_scout.ytmusic")

# A run's private folder (staging, cookie copy) holds this lock file while
# the run lasts; the orphan sweep removes only folders whose lock it can take.
RUN_LOCK = ".lock"
# A second guard: a folder younger than this is kept even when unlocked, as
# its run may not hold the lock yet. Far beyond the longest yt-dlp run (900 s).
_ORPHAN_AGE_S = 3600.0
# yt-dlp reads its proxy from the environment, which (unlike argv) other
# processes cannot see. An inherited bypass list would let traffic skip it.
_PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_NO_PROXY_ENV_VARS = ("NO_PROXY", "no_proxy")

# yt-dlp says this for every music.youtube.com playlist. The URL stays on
# music.youtube.com regardless: that host picks the music clients, which are
# what offer the Premium 256k AAC format 141.
_BENIGN_YTDLP_WARNINGS = ("YouTube Music is not directly supported. Redirecting to",)


def ytdlp_available() -> bool:
    return shutil.which("yt-dlp") is not None


def _base_ytdlp_cmd() -> list[str]:
    cmd = ["yt-dlp", "--no-progress"]
    if shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])
    elif shutil.which("deno"):
        cmd.extend(["--js-runtimes", "deno"])
    return cmd


def sweep_orphans(parent: Path, pattern: str) -> None:
    """Remove *pattern* entries of *parent* left behind by a process killed
    mid-run. A live run holds its folder's ``RUN_LOCK``, so a folder goes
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
                with lock.hold_advisory(path / RUN_LOCK):
                    shutil.rmtree(path)
            else:
                path.unlink()
        except (OSError, lock.LockBusy):
            continue
        log.info("removed orphaned yt-dlp leftover %s", path)


@contextmanager
def run_folder(parent: Path, prefix: str, *, mode: int) -> Iterator[Path]:
    """A new folder *prefix*<random> in *parent* for one run, holding its
    ``RUN_LOCK`` until the run ends so no sweep takes it for an orphan
    (where the filesystem can lock), and removed then unless the run has
    moved it away."""
    path = parent / f"{prefix}{secrets.token_hex(6)}"
    path.mkdir(mode=mode)
    try:
        with lock.hold_advisory(path / RUN_LOCK):
            yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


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
    copies = cookie_copy_dir(cookies_path)
    if copies.is_dir():
        sweep_orphans(copies, f"{COOKIE_COPY_PREFIX}*")
    data: bytes | None = None
    with suppress(FileNotFoundError, IsADirectoryError):
        data = cookies_path.read_bytes()
    if data is None:
        yield None
        return
    copies.mkdir(mode=0o700, exist_ok=True)
    with run_folder(copies, COOKIE_COPY_PREFIX, mode=0o700) as run:
        copy = run / "cookies.txt"
        with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
            fh.write(data)
        yield copy


def _log_ytdlp_warnings(stderr: str) -> None:
    """Log each distinct yt-dlp warning once (e.g. a missing JS runtime),
    except the ones every grab prints and nobody needs to act on."""
    for line in dict.fromkeys(raw.strip() for raw in stderr.splitlines()):
        if line.startswith("WARNING:") and not any(b in line for b in _BENIGN_YTDLP_WARNINGS):
            log.warning("yt-dlp %s", line)


def run_ytdlp(
    cfg: MusicScoutConfig, args: list[str], *, timeout: float, die_with_parent: bool
) -> subprocess.CompletedProcess[str]:
    """Run yt-dlp through ``proc_registry.run_group``: tracked from spawn until
    collected, its whole process group (ffmpeg, JS runtime) killed on timeout
    or interruption. With *die_with_parent* yt-dlp also dies with this
    process: for a pass or job subprocess. PID 1 (the web UI) passes False:
    its death ends the container anyway. The proxy is passed through the
    environment, never argv, and redacted from the output; cookies go
    through a private copy of the jar."""
    env = dict(os.environ)
    if cfg.ytmusic_proxy:
        env.update(dict.fromkeys(_PROXY_ENV_VARS, cfg.ytmusic_proxy))
        for var in _NO_PROXY_ENV_VARS:
            env.pop(var, None)
    with _private_cookie_jar(cfg.ytmusic_cookies_file) as jar:
        cmd = _base_ytdlp_cmd() + (["--cookies", str(jar)] if jar else []) + args
        proc = proc_registry.run_group(
            cmd,
            timeout=timeout,
            die_with_parent=die_with_parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
    out = http_client.redact_known_url(proc.stdout, cfg.ytmusic_proxy)
    err = http_client.redact_known_url(proc.stderr, cfg.ytmusic_proxy)
    _log_ytdlp_warnings(err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
