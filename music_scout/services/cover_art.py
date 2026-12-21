"""Cover art resolution: library sidecar, embedded audio tags, and Cover Art Archive (Layer 4)."""
from __future__ import annotations

import base64
import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Any

import requests

from music_scout.core import domain
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import LibraryBackendError
from music_scout.data.library.libquery import facade as libquery
from music_scout.infra import http_client

_ART_MAX_BYTES = 5 * 1024 * 1024
_ART_ALLOWED_TYPES = frozenset({
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/gif",
})
_CAA_MISS_TTL_S = 604_800  # 7 days

ART_CLIENT = http_client.PoliteClient(
    component="music-scout-art", timeout=10.0, limiter=http_client.RateLimiter(0.0)
)


def detect_image_mime(data: bytes) -> str | None:
    """Sniff JPEG/PNG/WEBP/GIF magic bytes, or return None."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def extract_embedded_art_from_file(path: Path) -> tuple[bytes, str] | None:
    """Return ``(bytes, content_type)`` for embedded cover art in an audio file, or None."""
    try:
        import mutagen
        from mutagen.flac import Picture
    except ImportError:
        return None
    try:
        audio: Any = mutagen.File(str(path))
    except Exception:  # noqa: BLE001
        return None
    if audio is None:
        return None

    candidates: list[tuple[bytes, str]] = []
    # FLAC native PICTURE metadata blocks
    for pic in getattr(audio, "pictures", None) or ():
        data = bytes(getattr(pic, "data", b"") or b"")
        mime = str(getattr(pic, "mime", "") or "").lower()
        if data:
            candidates.append((data, mime))

    tags = getattr(audio, "tags", None)
    if tags is not None:
        # MP4 / M4A (AAC, ALAC): covr atom
        if "covr" in tags:
            for item in tags["covr"]:
                data = bytes(item)
                fmt = getattr(item, "imageformat", None)
                mime = "image/png" if fmt == 14 else "image/jpeg" if fmt == 13 else ""
                if data:
                    candidates.append((data, mime))
        # ID3 (MP3 / AIFF): APIC frames
        if hasattr(tags, "getall"):
            for frame in tags.getall("APIC"):
                data = bytes(getattr(frame, "data", b"") or b"")
                mime = str(getattr(frame, "mime", "") or "").lower()
                if data:
                    candidates.append((data, mime))
        # Vorbis / Opus: METADATA_BLOCK_PICTURE (base64-encoded FLAC Picture)
        for key in ("metadata_block_picture", "METADATA_BLOCK_PICTURE"):
            if key in tags:
                for raw in tags[key]:
                    try:
                        pic = Picture(base64.b64decode(raw))
                        if pic.data:
                            candidates.append((bytes(pic.data), str(pic.mime or "").lower()))
                    except Exception:  # noqa: BLE001
                        continue

    for data, mime in candidates:
        if not data or len(data) > _ART_MAX_BYTES:
            continue
        sniffed = detect_image_mime(data) or ""
        ctype = sniffed or (mime if mime in _ART_ALLOWED_TYPES else "")
        if ctype in _ART_ALLOWED_TYPES:
            return data, ("image/jpeg" if ctype == "image/jpg" else ctype)
    return None


def embedded_album_art(cfg: MusicScoutConfig, album_id: int) -> tuple[bytes, str] | None:
    """Check up to 3 item files under ``music_root`` for embedded album art."""
    try:
        paths = libquery.album_item_paths(cfg, album_id)
    except (LibraryBackendError, sqlite3.Error, OSError):
        return None
    for raw in paths[:3]:
        hp = domain.container_to_host_path(cfg, raw)
        if hp is None or not hp.is_file():
            continue
        hit = extract_embedded_art_from_file(hp)
        if hit is not None:
            return hit
    return None


def library_album_art(cfg: MusicScoutConfig, album_id: int) -> tuple[Path | None, tuple[bytes, str] | None]:
    """Return ``(sidecar_path, None)`` or ``(None, (bytes, ctype))`` or ``(None, None)``."""
    p = libquery.album_art_path(cfg, album_id)
    if p is not None:
        return p, None
    return None, embedded_album_art(cfg, album_id)


def fetch_caa_art(
    cfg: MusicScoutConfig,
    rgid: str,
    *,
    client: http_client.PoliteClient | None = None,
) -> tuple[bytes, str] | None:
    """Fetch Cover Art Archive art for *rgid* with local file & negative ``.miss`` caching."""
    art_dir = cfg.state_dir / "art"
    art_dir.mkdir(parents=True, exist_ok=True)
    cached = art_dir / f"{rgid}.jpg"
    miss = art_dir / f"{rgid}.miss"
    if not cached.exists():
        try:
            if time.time() - miss.stat().st_mtime < _CAA_MISS_TTL_S:
                return None
        except OSError:
            pass
    if not cached.exists():
        got = False
        sess = (client or ART_CLIENT).session(cfg)
        for size in ("250", "500"):
            try:
                resp = sess.get(
                    f"https://coverartarchive.org/release-group/{rgid}/front-{size}",
                    timeout=10.0,
                    stream=True,
                    raise_for_status=False,
                )
            except (http_client.HttpError, requests.RequestException):
                continue
            try:
                if resp.status_code == 404:
                    break
                if resp.status_code != 200:
                    continue
                ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ct not in _ART_ALLOWED_TYPES:
                    continue
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > _ART_MAX_BYTES:
                    continue
                buf = bytearray()
                too_big = False
                for chunk in resp.iter_content(65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > _ART_MAX_BYTES:
                        too_big = True
                        break
                if too_big or not buf:
                    continue
                raw_bytes = bytes(buf)
                if detect_image_mime(raw_bytes) is None:
                    continue
                domain.atomic_write_bytes(cached, raw_bytes)
                got = True
                break
            finally:
                resp.close()
        if not got:
            with contextlib.suppress(OSError):
                miss.touch()
            return None
    try:
        cached_bytes = cached.read_bytes()
    except OSError:
        return None
    return cached_bytes, (detect_image_mime(cached_bytes) or "image/jpeg")


__all__ = [
    "ART_CLIENT",
    "detect_image_mime",
    "embedded_album_art",
    "extract_embedded_art_from_file",
    "fetch_caa_art",
    "library_album_art",
]
