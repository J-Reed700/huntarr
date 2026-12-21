"""YouTube Music sign-in cookie jar: parse, store (0600), report, delete.

Layer 3 — imports Layer 0 only (domain, lock).

Accepts a Netscape `cookies.txt` export or a pasted `Cookie:` header from
`music.youtube.com`, stored `0600` in `/state/yt_cookies.txt`, never logged
or echoed back. yt-dlp runs read private copies of the jar
(see ``ytdlp.run_ytdlp``) kept in ``cookie_copy_dir``; deleting the jar
deletes them too.
"""
from __future__ import annotations

import contextlib
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from music_scout.core import domain, lock

_COOKIES_LOCK = threading.Lock()

_AUTH_COOKIE_NAMES = frozenset({
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "LOGIN_INFO",
    "HSID",
    "SID",
})

# Private cookie-jar copies live in this folder beside the canonical jar.
_COOKIE_COPY_DIR = "yt_cookie_copies"
COOKIE_COPY_PREFIX = "music_scout_ytcookies_"


def cookie_copy_dir(cookies_path: Path) -> Path:
    return cookies_path.parent / _COOKIE_COPY_DIR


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
            with contextlib.suppress(OSError):
                probe_cache.unlink(missing_ok=True)
    return cookies_status(cookies_path)


def delete_cookies(cookies_path: Path | None, probe_cache: Path | None = None) -> None:
    """Remove the cookie jar, every private copy of it (live runs have
    already loaded theirs) and the probe cache."""
    if cookies_path is not None:
        cp = Path(cookies_path)
        if cp.parent.is_dir():
            lock_path = cp.parent / f".{cp.name}.lock"
            with _COOKIES_LOCK, lock.hold(lock_path, blocking=True):
                for path in (cp, *cookie_copy_dir(cp).glob(f"{COOKIE_COPY_PREFIX}*")):
                    try:
                        if path.is_dir() and not path.is_symlink():
                            shutil.rmtree(path)
                        else:
                            path.unlink(missing_ok=True)
                    except OSError:
                        pass
                if probe_cache is not None:
                    with contextlib.suppress(OSError):
                        probe_cache.unlink(missing_ok=True)
            return
        with contextlib.suppress(OSError):
            cp.unlink(missing_ok=True)
    if probe_cache is not None:
        with contextlib.suppress(OSError):
            probe_cache.unlink(missing_ok=True)
