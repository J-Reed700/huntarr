"""Download bundles — take music out of the library as files (Layer 4)."""
from __future__ import annotations

import enum
import json
import logging
import os
import re
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from huntarr import domain, libquery
from huntarr.config import HuntarrConfig
from huntarr.refusal import Refusal, Refused
from huntarr.state import HuntarrState

log = logging.getLogger(__name__)

MIN_FREE_HEADROOM_BYTES = 2 * (1 << 30)
MAX_ACTIVE_PER_USER = 2
VIEWER_MAX_PENDING_BYTES = 10 * (1 << 30)
VIEWER_MAX_TOTAL_BYTES = 20 * (1 << 30)

_SAFE = re.compile(r"[\\/:*?\"<>|\x00-\x1f]")


class DownloadErrorCode(enum.Enum):
    """Why a bundle request was refused."""

    NOTHING_TO_DOWNLOAD = "nothing_to_download"
    TOO_LARGE = "too_large"
    TOO_MANY_FILES = "too_many_files"
    INSUFFICIENT_SPACE = "insufficient_space"
    TOO_MANY_ACTIVE = "too_many_active"
    VIEWER_PENDING_QUOTA = "viewer_pending_quota"
    VIEWER_TOTAL_QUOTA = "viewer_total_quota"


def _refused(kind: Refusal, code: DownloadErrorCode, message: str) -> Refused:
    return Refused(kind, message, ok=False, code=code.value)


def _dir(cfg: HuntarrConfig) -> Path:
    d = cfg.state_dir / "downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _bundles(cfg: HuntarrConfig) -> list[dict]:
    with HuntarrState(cfg.state_db) as st:
        return st.bundles.all()


def _unlink_artifacts(
    cfg: HuntarrConfig,
    bid: str,
    suffixes: tuple[str, ...] = (".zip", ".zip.part", ".files.json"),
) -> None:
    base = _dir(cfg)
    for suffix in suffixes:
        with suppress(OSError):
            os.remove(base / f"{bid}{suffix}")


def _expired(bundle: dict, now: float) -> bool:
    exp = bundle.get("expires_ts") or 0
    return bundle.get("status") == "ready" and exp > 0 and now > exp


def _safe(name: str) -> str:
    return (_SAFE.sub("_", name).strip(" .") or "_")[:120]


def _unique_arc(arc: str, used: set[str]) -> str:
    key = arc.casefold()
    if key not in used:
        used.add(key)
        return arc
    p = Path(arc)
    stem = str(p.with_suffix(""))
    ext = p.suffix
    n = 2
    while True:
        cand = f"{stem} ({n}){ext}"
        if cand.casefold() not in used:
            used.add(cand.casefold())
            return cand
        n += 1


class _Cancelled(Exception):
    pass


class DownloadBundleWorker:
    """Bounded background ZIP builder lifecycle for download bundles."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._cancel: set[str] = set()
        self._cfg: HuntarrConfig | None = None

    @contextmanager
    def registry(self, cfg: HuntarrConfig) -> Iterator[list[dict]]:
        with self._lock, HuntarrState(cfg.state_db) as st, st.transaction():
            items = st.bundles.all()
            before = {b["id"]: json.dumps(b, sort_keys=True) for b in items}
            yield items
            for bid in before.keys() - {b["id"] for b in items}:
                st.bundles.delete(bid)
            for b in items:
                if before.get(b["id"]) != json.dumps(b, sort_keys=True):
                    st.bundles.put(b)

    def update(
        self,
        cfg: HuntarrConfig,
        bid: str,
        change: Callable[[dict], dict] | None = None,
        **fields,
    ) -> None:
        with self._lock, HuntarrState(cfg.state_db) as st, st.transaction():
            b = st.bundles.get(bid)
            if b is None:
                return
            b.update(fields)
            if change is not None:
                b.update(change(b))
            st.bundles.put(b)

    def ensure(self, cfg: HuntarrConfig) -> None:
        with self._lock:
            self._cfg = cfg
            self._stop.clear()
            if self._worker and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._loop, name="dl-builder", daemon=True
            )
            self._worker.start()

    def start(self, cfg: HuntarrConfig) -> None:
        self.ensure(cfg)
        self.wake()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            t = self._worker
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self._stop.clear()
        self._wake.clear()

    def cancel(self, bid: str) -> None:
        with self._lock:
            self._cancel.add(bid)

    def clear_cancel(self, bid: str) -> None:
        with self._lock:
            self._cancel.discard(bid)

    def is_cancelled(self, bid: str) -> bool:
        with self._lock:
            return bid in self._cancel

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=30)
            self._wake.clear()
            if self._stop.is_set():
                return
            cfg = self._cfg
            if cfg is None:
                continue
            while not self._stop.is_set():
                with self.registry(cfg) as items:
                    b = next((x for x in items if x["status"] == "queued"), None)
                    if b:
                        b["status"] = "building"
                        b["started_ts"] = int(time.time())
                if not b:
                    break
                self.build(cfg, b["id"])

    def build(self, cfg: HuntarrConfig, bid: str) -> None:
        ttl_s = cfg.dl_ttl_seconds
        final = _dir(cfg) / f"{bid}.zip"
        part = _dir(cfg) / f"{bid}.zip.part"
        done_b = done_n = skipped_n = 0
        last = 0.0
        used_arcs: set[str] = set()
        try:
            try:
                with open(_dir(cfg) / f"{bid}.files.json", encoding="utf-8") as f:
                    files = json.load(f)
            except (OSError, json.JSONDecodeError) as exc:
                self.update(cfg, bid, status="failed", error=f"manifest: {exc}")
                return
            with zipfile.ZipFile(
                part, "w", compression=zipfile.ZIP_STORED, allowZip64=True
            ) as z:
                for fe in files:
                    if self.is_cancelled(bid):
                        raise _Cancelled()
                    src = fe["src"]
                    try:
                        st = os.stat(src)
                        fin = open(src, "rb")  # noqa: SIM115
                    except OSError:
                        skipped_n += 1
                        continue
                    with fin:
                        dt = time.localtime(st.st_mtime)[:6]
                        if dt[0] < 1980:
                            dt = (1980, 1, 1, 0, 0, 0)
                        arc = _unique_arc(fe["arc"], used_arcs)
                        info = zipfile.ZipInfo(arc, date_time=dt)
                        info.compress_type = zipfile.ZIP_STORED
                        info.file_size = st.st_size
                        with z.open(info, "w", force_zip64=True) as out:
                            while True:
                                if self.is_cancelled(bid):
                                    raise _Cancelled()
                                buf = fin.read(1 << 20)
                                if not buf:
                                    break
                                out.write(buf)
                                done_b += len(buf)
                                if time.time() - last > 1.0:
                                    self.update(
                                        cfg,
                                        bid,
                                        bytes_done=done_b,
                                        files_done=done_n,
                                        files_skipped=skipped_n,
                                    )
                                    last = time.time()
                    done_n += 1
            with self.registry(cfg) as items:
                exists = any(b["id"] == bid for b in items)
                if not exists or bid in self._cancel:
                    raise _Cancelled()
                os.replace(part, final)
                now = int(time.time())
                for b in items:
                    if b["id"] == bid:
                        b.update(
                            status="ready",
                            bytes_done=done_b,
                            files_done=done_n,
                            files_skipped=skipped_n,
                            finished_ts=now,
                            expires_ts=now + ttl_s,
                            bytes_total=max(done_b, 1),
                        )
            log.info(
                "download bundle %s ready: %d files (%d skipped), %.1f MB",
                bid,
                done_n,
                skipped_n,
                done_b / 1e6,
            )
        except _Cancelled:
            self.update(
                cfg,
                bid,
                status="cancelled",
                bytes_done=done_b,
                files_done=done_n,
                files_skipped=skipped_n,
            )
        except Exception as exc:  # noqa: BLE001
            log.error("download bundle %s failed: %s", bid, exc)
            self.update(
                cfg,
                bid,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                bytes_done=done_b,
                files_done=done_n,
                files_skipped=skipped_n,
            )
        finally:
            self.clear_cancel(bid)
            _unlink_artifacts(cfg, bid, (".zip.part", ".files.json"))


_DEFAULT_WORKER = DownloadBundleWorker()
_lock = _DEFAULT_WORKER._lock
_wake = _DEFAULT_WORKER._wake
_cancel = _DEFAULT_WORKER._cancel


@contextmanager
def _registry(cfg: HuntarrConfig) -> Iterator[list[dict]]:
    with _DEFAULT_WORKER.registry(cfg) as items:
        yield items


def _import_legacy_index(cfg: HuntarrConfig) -> None:
    legacy = _dir(cfg) / "index.json"
    try:
        data = json.loads(legacy.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning(
            "download registry: cannot read %s, left for the next start: %s",
            legacy,
            exc,
        )
        return
    except ValueError:
        log.warning("download registry: %s is not JSON; its bundles are dropped", legacy)
        data = []
    with HuntarrState(cfg.state_db) as st, st.transaction():
        for b in data if isinstance(data, list) else []:
            if isinstance(b, dict) and isinstance(b.get("id"), str) and b["id"]:
                st.bundles.add_missing(b)
    try:
        legacy.unlink()
    except OSError as exc:
        log.warning(
            "download registry: imported %s but cannot remove it: %s", legacy, exc
        )


def resolve(
    cfg: HuntarrConfig,
    *,
    item_ids: Sequence[int] = (),
    album_ids: Sequence[int] = (),
    artists: Sequence[str] = (),
) -> dict:
    """Files for a selection, with archive path mirroring beets' layout."""
    max_files = cfg.dl_max_files
    chunks = libquery.download_selection_rows(
        cfg,
        item_ids=item_ids,
        album_ids=album_ids,
        artists_list=artists,
        max_files=max_files,
    )
    files: dict[int, dict] = {}
    arts: dict[int, tuple[str, str]] = {}
    for r in chunks:
        if len(files) > max_files:
            break
        if r["id"] in files:
            continue
        hp = domain.container_to_host_path(cfg, r["path"])
        if not hp:
            continue
        artist = _safe(r["albumartist"] or r["artist"] or "Unknown Artist")
        album = _safe(
            (r["album"] or "Unknown Album") + (f" ({r['year']})" if r["year"] else "")
        )
        ext = hp.suffix or ("." + (r["format"] or "bin").lower())
        track_num = int(r["track"] or 0)
        num = (
            f"{int(r['disc']):d}-{track_num:02d}"
            if (r["disctotal"] or 1) > 1 and r["disc"]
            else f"{track_num:02d}"
        )
        arc = f"{artist}/{album}/{num} - {_safe(r['title'] or hp.stem)}{ext}"
        files[r["id"]] = {"id": r["id"], "src": str(hp), "arc": arc}
        if r["artpath"] and r["album_id"] not in arts:
            ap = domain.container_to_host_path(cfg, r["artpath"])
            if ap:
                arts[r["album_id"]] = (str(ap), f"{artist}/{album}/{_safe(ap.name)}")
    out = list(files.values())
    for aid, (src, arc) in arts.items():
        out.append({"id": -aid, "src": src, "arc": arc})
    total = 0
    missing = 0
    for f in out:
        try:
            f["bytes"] = os.path.getsize(f["src"])
            total += f["bytes"]
        except OSError:
            f["bytes"] = 0
            missing += 1
    return {
        "files": out,
        "bytes": total,
        "count": len(out) - missing,
        "missing": missing,
    }


def summary(cfg: HuntarrConfig) -> dict:
    items = _bundles(cfg)
    used = sum(
        b.get("bytes_done", 0)
        for b in items
        if b.get("status") in ("ready", "building")
    )
    return {
        "total": len(items),
        "building": sum(
            1 for b in items if b.get("status") in ("queued", "building")
        ),
        "ready": sum(1 for b in items if b.get("status") == "ready"),
        "used_bytes": used,
        "keep_bytes": cfg.dl_keep_bytes,
        "ttl_hours": cfg.dl_ttl_seconds // 3600,
        "max_bundle_bytes": cfg.dl_max_bundle_bytes,
    }


def list_bundles(cfg: HuntarrConfig) -> list[dict]:
    return sorted(_bundles(cfg), key=lambda b: b.get("created_ts", 0), reverse=True)


def get(cfg: HuntarrConfig, bid: str) -> dict | None:
    with HuntarrState(cfg.state_db) as st:
        return st.bundles.get(bid)


def bundle_file_info(cfg: HuntarrConfig, bundle: dict) -> tuple[Path, str] | None:
    bid = bundle.get("id")
    if not bid or bundle.get("status") != "ready" or _expired(bundle, time.time()):
        return None
    dl_dir = _dir(cfg)
    raw = bundle.get("path")
    cand = Path(raw) if isinstance(raw, str) and raw else (dl_dir / f"{bid}.zip")
    p = domain.resolve_under(dl_dir, cand)
    if p is None or not p.is_file():
        return None
    fname = f"{_safe(bundle.get('title') or bid)}.zip"
    return p, fname


def create(
    cfg: HuntarrConfig,
    *,
    title: str,
    requested_by: str,
    item_ids=(),
    album_ids=(),
    artists=(),
    role: str = "",
) -> dict:
    """Queue a bundle and return it; raise ``Refused`` if refused."""
    sweep(cfg)
    sel = resolve(cfg, item_ids=item_ids, album_ids=album_ids, artists=artists)
    if not sel["count"]:
        raise _refused(
            Refusal.INVALID,
            DownloadErrorCode.NOTHING_TO_DOWNLOAD,
            "nothing to download (no files found on disk)",
        )
    if sel["bytes"] > cfg.dl_max_bundle_bytes:
        raise _refused(
            Refusal.TOO_LARGE,
            DownloadErrorCode.TOO_LARGE,
            f"bundle would be {sel['bytes'] / (1 << 30):.1f} GB — cap is "
            f"{cfg.dl_max_bundle_bytes / (1 << 30):.0f} GB; split the selection",
        )
    if len(sel["files"]) > cfg.dl_max_files:
        raise _refused(
            Refusal.TOO_LARGE,
            DownloadErrorCode.TOO_MANY_FILES,
            f"too many files ({len(sel['files'])} > {cfg.dl_max_files})",
        )
    dl_dir = _dir(cfg)
    bid = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    now = int(time.time())
    b = {
        "id": bid,
        "title": (title or "download")[:160],
        "requested_by": requested_by,
        "created_ts": now,
        "status": "queued",
        "files": len(sel["files"]),
        "missing": sel["missing"],
        "bytes_total": sel["bytes"],
        "bytes_done": 0,
        "files_done": 0,
        "files_skipped": 0,
        "path": str(dl_dir / f"{bid}.zip"),
        "error": "",
        "expires_ts": now + cfg.dl_ttl_seconds,
        "served": 0,
        "selection": {
            "item_ids": list(item_ids)[:200],
            "album_ids": list(album_ids)[:200],
            "artists": list(artists)[:50],
        },
    }
    with _registry(cfg) as items:
        try:
            stv = os.statvfs(dl_dir)
            free_bytes = stv.f_bavail * stv.f_frsize
        except OSError:
            free_bytes = None
        if free_bytes is not None:
            pending_remaining = sum(
                max(
                    0,
                    int(x.get("bytes_total", 0) or 0) - int(x.get("bytes_done", 0) or 0),
                )
                for x in items
                if x.get("status") in ("queued", "building")
            )
            if free_bytes - pending_remaining - sel["bytes"] < MIN_FREE_HEADROOM_BYTES:
                raise _refused(
                    Refusal.NO_SPACE,
                    DownloadErrorCode.INSUFFICIENT_SPACE,
                    "insufficient free space in state directory"
                    " (need 2 GB headroom after pending bundles)",
                )
        user_active = [
            x
            for x in items
            if x.get("requested_by") == requested_by
            and x.get("status") in ("queued", "building")
        ]
        if len(user_active) >= MAX_ACTIVE_PER_USER:
            raise _refused(
                Refusal.OVER_QUOTA,
                DownloadErrorCode.TOO_MANY_ACTIVE,
                f"too many active bundles ({len(user_active)} >= {MAX_ACTIVE_PER_USER})",
            )
        if role == "viewer":
            pending_bytes = (
                sum(int(x.get("bytes_total", 0) or 0) for x in user_active)
                + sel["bytes"]
            )
            if pending_bytes > VIEWER_MAX_PENDING_BYTES:
                raise _refused(
                    Refusal.OVER_QUOTA,
                    DownloadErrorCode.VIEWER_PENDING_QUOTA,
                    "viewer pending bundle quota exceeded (10 GB max)",
                )
            viewer_total = (
                sum(
                    int(x.get("bytes_total", 0) or 0)
                    for x in items
                    if x.get("requested_by") == requested_by
                    and x.get("status") in ("queued", "building", "ready")
                )
                + sel["bytes"]
            )
            if viewer_total > VIEWER_MAX_TOTAL_BYTES:
                raise _refused(
                    Refusal.OVER_QUOTA,
                    DownloadErrorCode.VIEWER_TOTAL_QUOTA,
                    "viewer total bundle disk quota exceeded (20 GB max)",
                )
        _write_manifest(cfg, bid, sel["files"])
        items.append(b)
    _ensure_worker(cfg)
    _DEFAULT_WORKER.wake()
    return b


def _write_manifest(cfg: HuntarrConfig, bid: str, files: list[dict]) -> None:
    domain.atomic_write_json(_dir(cfg) / f"{bid}.files.json", files, indent=None)


def recover_on_startup(
    cfg: HuntarrConfig, *, worker: DownloadBundleWorker | None = None
) -> dict:
    """Recover bundle registry & temp files after an unclean shutdown."""
    target = worker if worker is not None else _DEFAULT_WORKER
    dl_dir = _dir(cfg)
    recovered_failed = 0
    removed_files = 0
    _import_legacy_index(cfg)
    with target._lock:
        with target.registry(cfg) as items:
            for b in items:
                if b.get("status") == "building":
                    b["status"] = "failed"
                    b["error"] = "interrupted by restart"
                    recovered_failed += 1
            known_ids = {b["id"] for b in items if b.get("id")}
            queued_ids = {
                b["id"] for b in items if b.get("status") == "queued" and b.get("id")
            }
        for p in list(dl_dir.iterdir()):
            name = p.name
            if name.endswith(".zip.part"):
                with suppress(OSError):
                    p.unlink()
                    removed_files += 1
            elif name.endswith(".zip"):
                if name[:-4] not in known_ids:
                    with suppress(OSError):
                        p.unlink()
                        removed_files += 1
            elif name.endswith(".files.json"):
                if name[:-11] not in queued_ids:
                    with suppress(OSError):
                        p.unlink()
                        removed_files += 1
        if queued_ids:
            if worker is None:
                _ensure_worker(cfg)
                target.wake()
            else:
                target.start(cfg)
    return {
        "failed": recovered_failed,
        "removed": removed_files,
        "queued": len(queued_ids),
    }


def cancel(cfg: HuntarrConfig, bid: str) -> dict:
    unlink_manifest = False
    with _registry(cfg) as items:
        b = next((x for x in items if x["id"] == bid), None)
        if not b:
            return {"ok": False, "error": "unknown bundle"}
        if b["status"] == "building":
            _DEFAULT_WORKER.cancel(bid)
        elif b["status"] == "queued":
            b["status"] = "cancelled"
            unlink_manifest = True
        status = b["status"]
    if unlink_manifest:
        _unlink_artifacts(cfg, bid, (".files.json",))
    return {"ok": True, "status": status}


def delete(cfg: HuntarrConfig, bid: str) -> dict:
    with _registry(cfg) as items:
        b = next((x for x in items if x["id"] == bid), None)
        if not b:
            return {"ok": False, "error": "unknown bundle"}
        if b["status"] == "building":
            _DEFAULT_WORKER.cancel(bid)
        items[:] = [x for x in items if x["id"] != bid]
    _unlink_artifacts(cfg, bid)
    return {"ok": True}


def mark_served(cfg: HuntarrConfig, bid: str) -> None:
    _update(
        cfg,
        bid,
        lambda b: {"served": b.get("served", 0) + 1, "last_served_ts": int(time.time())},
    )


def sweep(cfg: HuntarrConfig) -> dict:
    keep_bytes = cfg.dl_keep_bytes
    now = time.time()
    removed = 0
    with _registry(cfg) as items:
        keep = []
        for b in items:
            if _expired(b, now):
                removed += 1
                continue
            created = b.get("created_ts") or 0
            if (
                b.get("status") in ("failed", "cancelled")
                and created > 0
                and now - created > 3600
            ):
                removed += 1
                continue
            keep.append(b)
        ready = sorted(
            [b for b in keep if b.get("status") == "ready"],
            key=lambda b: b.get("created_ts", 0),
        )
        used = sum(
            b.get("bytes_done", 0)
            for b in keep
            if b.get("status") in ("ready", "building")
        )
        while used > keep_bytes and ready:
            victim = ready.pop(0)
            keep = [b for b in keep if b["id"] != victim["id"]]
            used -= victim.get("bytes_done", 0)
            removed += 1
        gone = {b["id"] for b in items} - {b["id"] for b in keep}
        items[:] = keep
    for bid in gone:
        _unlink_artifacts(cfg, bid)
    return {"removed": removed}


def _ensure_worker(cfg: HuntarrConfig) -> None:
    _DEFAULT_WORKER.ensure(cfg)


def start_worker(cfg: HuntarrConfig) -> None:
    _DEFAULT_WORKER.start(cfg)


def stop_worker(timeout: float = 2.0) -> None:
    _DEFAULT_WORKER.stop(timeout=timeout)


def _update(
    cfg: HuntarrConfig,
    bid: str,
    change: Callable[[dict], dict] | None = None,
    **fields,
) -> None:
    _DEFAULT_WORKER.update(cfg, bid, change, **fields)


def _is_cancelled(bid: str) -> bool:
    return _DEFAULT_WORKER.is_cancelled(bid)


def _build(cfg: HuntarrConfig, bid: str) -> None:
    _DEFAULT_WORKER.build(cfg, bid)


def track_file(cfg: HuntarrConfig, item_id: int) -> tuple[Path, str] | None:
    r = libquery.track_file_row(cfg, item_id)
    if not r:
        return None
    hp = domain.container_to_host_path(cfg, r["path"])
    if not hp or not hp.is_file():
        return None
    name = (
        f"{_safe(r['artist'] or '')} - {(r['track'] or 0):02d} "
        f"{_safe(r['title'] or hp.stem)}{hp.suffix}"
    ).strip(" -")
    return hp, name
