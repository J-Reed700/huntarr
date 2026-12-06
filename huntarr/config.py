"""Huntarr settings — env-driven, one dataclass, no surprises.

Container filesystem contract (see docker-compose.yml):
    /state   huntarr's own volume — wants DB, spotify token, heartbeat, logs
    /beets   the beets config dir, for musiclibrary.db. Mounted rw ONLY
             because SQLite WAL readers need the -shm sidecar file; every
             connection huntarr opens is `mode=ro`. huntarr never writes here.

The one knob that matters operationally: HUNTARR_APPLY — 0 (default) is
shadow mode: full Spotify sync + beets diff + real slskd searches, but
nothing is enqueued and no playlist is written. Set 1 in .env to go live.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import shlex
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

from huntarr import lock, storage
from huntarr.domain import atomic_write_json, atomic_write_text, env_get
from huntarr.netaddr import IpNetwork, split_host

log = logging.getLogger("huntarr.config")

_VALID_WANT_SOURCES = frozenset({"saved_albums", "playlists"})
_ENV_PREFIXES = (
    "HUNTARR_",
    "HUNTER_",
    "SLSKD_",
    "NAVIDROME_",
    "PROWLARR_",
    "SPOTIFY_",
    "AUDIOMUSE_",
    "NOTIFY_",
    "BEETS_",
    "DOCKER_SOCK",
)
# Loopback only: a LAN reverse proxy must be listed in HUNTARR_TRUSTED_PROXIES,
# otherwise any LAN peer could forge X-Forwarded-For/-Proto/-Host.
_DEFAULT_TRUSTED_PROXIES: tuple[IpNetwork, ...] = (
    ipaddress.ip_network("127.0.0.1/32"),
    ipaddress.ip_network("::1/128"),
)
_DEFAULT_SESSION_LIFETIME_DAYS = 30


def _parse_networks(name: str, cidrs: tuple[str, ...]) -> tuple[IpNetwork, ...]:
    nets: list[IpNetwork] = []
    for cidr in cidrs:
        try:
            nets.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            log.warning("%s: ignoring invalid CIDR %r", name, cidr)
    return tuple(nets)


def _parse_allowed_hosts(name: str, entries: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """Allowlist entries as ``split_host`` pairs; a URL gives its host and any
    explicit port. An entry that is still no host is logged, and kept: it
    matches nothing, so a typo never empties the allowlist and opens it."""
    hosts = []
    for entry in entries:
        netloc = urlsplit(entry).netloc if "://" in entry else entry.partition("/")[0]
        host = split_host(netloc.rpartition("@")[2])
        if not host[0]:
            log.warning("%s: %r is not host[:port] and matches no request", name, entry)
        hosts.append(host)
    return tuple(hosts)


_DEFAULT_BACKOFF = (86_400, 259_200, 604_800)
# Yes/no words for boolean settings, matched case-insensitively; env vars and web forms share them.
TRUE_WORDS = frozenset({"1", "true", "yes", "on", "y", "enable", "enabled"})
FALSE_WORDS = frozenset({"0", "false", "no", "off", "n", "disable", "disabled"})
_CONVENTIONAL_QUARANTINE = Path("/quarantine")

_WRITE_LOCK = threading.Lock()
# The Spotify token file's in-process lock, apart from _WRITE_LOCK: an OAuth
# refresh holds it across a network call (refreshing_spotify_grant).
_TOKEN_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: tuple[tuple[Any, ...], HuntarrConfig] | None = None


def _env_str(name: str, default: str) -> str:
    # Empty or whitespace-only == unset: compose passes `${VAR:-}`
    # placeholders through as "" — use default rather than blanking.
    raw = env_get(name)
    if raw is None:
        return default
    stripped = raw.strip()
    return stripped if stripped else default


def _rejected(name: str, raw: str, problem: str, default: Any) -> None:
    log.warning("%s=%r ignored (%s); using the built-in default %r", name, raw, problem, default)


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        _rejected(name, raw, "not an integer", default)
        return default
    if not minimum <= value <= maximum:
        _rejected(name, raw, f"outside {minimum}-{maximum}", default)
        return default
    return value


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        _rejected(name, raw, "not a number", default)
        return default
    if not (math.isfinite(value) and minimum <= value <= maximum):
        _rejected(name, raw, f"outside {minimum}-{maximum}", default)
        return default
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    word = raw.lower()
    if word in TRUE_WORDS or word in FALSE_WORDS:
        return word in TRUE_WORDS
    _rejected(name, raw, "not a yes/no word", default)
    return default


def _env_int_tuple(
    name: str,
    default: tuple[int, ...],
    minimum: int = 0,
    maximum: int = 30 * 86_400,
) -> tuple[int, ...]:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
        except ValueError:
            _rejected(name, raw, f"{part!r} is not an integer", default)
            return default
        if not minimum <= v <= maximum:
            _rejected(name, raw, f"{v} is outside {minimum}-{maximum}", default)
            return default
        out.append(v)
    return tuple(out) if out else default


def _env_csv(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = (env_get(name) or "").strip()
    if not raw:
        return default
    items = tuple(p.strip() for p in raw.split(",") if p.strip())
    return items if items else default


def _env_quarantine() -> tuple[Path, bool]:
    """(quarantine_dir, enabled). An explicit HUNTARR_QUARANTINE_DIR is always enabled;
    unset or empty falls back to the conventional mount, enabled only when it exists."""
    raw = _env_str("HUNTARR_QUARANTINE_DIR", "")
    if raw:
        return Path(raw), True
    return _CONVENTIONAL_QUARANTINE, _CONVENTIONAL_QUARANTINE.exists()


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_apply(state_dir: Path) -> bool:
    """Live-togglable apply mode: /state/apply_override beats HUNTARR_APPLY."""
    override = state_dir / "apply_override"
    try:
        if override.exists():
            return override.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        pass
    return _env_bool("HUNTARR_APPLY", False)


def _read_spotify_app(state_dir: Path) -> tuple[str, str]:
    app = _read_json_dict(state_dir / "spotify_app.json")
    cid = app.get("client_id")
    sec = app.get("client_secret")
    if isinstance(cid, str) and isinstance(sec, str):
        cid_s, sec_s = cid.strip(), sec.strip()
        if cid_s and sec_s:
            return cid_s, sec_s
    return "", ""


def _env_spotify_app() -> tuple[str, str]:
    """The SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET pair, or ("", "") unless
    both are set."""
    env_id = _env_str("SPOTIFY_CLIENT_ID", "")
    env_secret = _env_str("SPOTIFY_CLIENT_SECRET", "")
    if env_id and env_secret:
        return env_id, env_secret
    if env_id or env_secret:
        log.warning("Ignoring incomplete SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET env pair")
    return "", ""


def _grant_owner(token: dict[str, Any], active_client_id: str) -> str:
    """The client id of the app the stored OAuth refresh token was issued to.
    A token that records none (stored before huntarr recorded it) counts as
    the active app's, optimistically, until a successful refresh records it."""
    owner = token.get("client_id")
    return owner if isinstance(owner, str) and owner else active_client_id


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def clear_config_cache() -> None:
    """Reset the in-process config cache (primarily for tests)."""
    global _CONFIG_CACHE
    with _CACHE_LOCK:
        _CONFIG_CACHE = None


def parse_tunable(key: str, raw: Any) -> int | bool:
    """Validate and coerce a single ``UI_TUNABLE`` setting.

    Rejects unknown keys, booleans for integer fields, non-integer floats,
    and out-of-range values with ``ValueError``.
    """
    if key not in HuntarrConfig.UI_TUNABLE:
        raise ValueError(f"unknown tunable: {key}")
    spec = HuntarrConfig.UI_TUNABLE[key]
    if spec is None:
        if isinstance(raw, bool):
            return raw
        raise ValueError(f"{key} must be a boolean")
    if isinstance(raw, bool):
        raise ValueError(f"{key} must be an integer, not bool")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError(f"{key} must be a whole integer")
        val = int(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise ValueError(f"{key} cannot be empty")
        try:
            val = int(s)
        except ValueError as exc:
            raise ValueError(f"{key} must be an integer") from exc
    else:
        raise ValueError(f"{key} must be an integer")
    lo, hi = spec
    if not (lo <= val <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return val


def save_tunables(cfg: "HuntarrConfig", patch: dict[str, Any]) -> dict[str, int | bool]:
    """Validate *patch* against ``UI_TUNABLE`` and atomically persist to
    ``settings.json``. Returns the dict of keys actually applied."""
    target = cfg.state_dir / "settings.json"
    with _WRITE_LOCK, lock.hold(cfg.state_dir / "settings.lock", blocking=True):
        current = _read_json_dict(target)
        applied: dict[str, int | bool] = {}
        for key, raw in patch.items():
            if key not in HuntarrConfig.UI_TUNABLE:
                continue
            try:
                val = parse_tunable(key, raw)
            except ValueError as exc:
                log.warning("ignoring invalid tunable %s: %s", key, exc)
                continue
            current[key] = applied[key] = val
        if applied:
            atomic_write_json(target, current, indent=2)
            clear_config_cache()
        return applied


def save_apply_override(cfg: "HuntarrConfig", enabled: bool) -> None:
    """Atomically write ``apply_override`` ('1' or '0')."""
    target = cfg.state_dir / "apply_override"
    with _WRITE_LOCK:
        atomic_write_text(target, "1" if enabled else "0")
        clear_config_cache()


@contextmanager
def _token_file_lock(token_path: Path) -> Iterator[None]:
    """The in-process and cross-process locks every write to the Spotify
    token file holds, so web UI and CLI/pass writes never clobber each other."""
    with _TOKEN_LOCK, lock.hold(token_path.parent / f".{token_path.name}.lock", blocking=True):
        yield


def _hand_grant_to(token_file: Path, client_id: str) -> None:
    """Drop the stored OAuth refresh token if it records an app other than
    *client_id*, the app pair about to become active: Spotify refreshes a
    token only for the app that obtained it. A token that records no app
    stays (see ``_grant_owner``), and so does the sp_dc cookie, which belongs
    to no app. Caller holds ``_token_file_lock``."""
    token = _read_json_dict(token_file)
    if not token.get("refresh_token") or _grant_owner(token, client_id) == client_id:
        return
    rest = {k: v for k, v in token.items() if k not in ("refresh_token", "client_id")}
    if rest:
        atomic_write_json(token_file, rest, mode=0o600, indent=2)
    else:
        token_file.unlink(missing_ok=True)


def save_spotify_app(
    cfg: "HuntarrConfig",
    client_id: str,
    client_secret: str,
) -> None:
    """Atomically persist ``spotify_app.json`` with ``0o600`` permissions,
    dropping a stored OAuth refresh token recorded for another app."""
    cid = (client_id or "").strip()
    sec = (client_secret or "").strip()
    if not cid or not sec:
        raise ValueError("client_id and client_secret must be non-empty")
    target = cfg.state_dir / "spotify_app.json"
    with _token_file_lock(cfg.token_file):
        _hand_grant_to(cfg.token_file, cid)
        atomic_write_json(
            target,
            {"client_id": cid, "client_secret": sec},
            mode=0o600,
            indent=2,
        )
        clear_config_cache()


def delete_spotify_app(cfg: "HuntarrConfig") -> None:
    """Remove the UI-saved ``spotify_app.json``, so the env pair (if any)
    applies. When a saved pair was in use, a stored OAuth refresh token
    recorded for another app than the env one is dropped."""
    with _token_file_lock(cfg.token_file):
        # The file, not cfg's snapshot, says whether a pair is saved: decided
        # under the lock save_spotify_app also takes.
        if _read_spotify_app(cfg.state_dir)[0]:
            _hand_grant_to(cfg.token_file, _env_spotify_app()[0])
        try:
            (cfg.state_dir / "spotify_app.json").unlink()
        except FileNotFoundError:
            pass
        clear_config_cache()


def save_spotify_token(
    target: "Path | HuntarrConfig",
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Atomically merge-write ``spotify_token.json`` with ``0o600`` permissions
    under a cross-process flock so ``sp_dc`` and ``refresh_token`` never clobber
    each other across web UI and CLI/pass processes."""
    token_path = target.token_file if isinstance(target, HuntarrConfig) else Path(target)
    with _token_file_lock(token_path):
        current = _read_json_dict(token_path)
        merged = {**current, **updates}
        atomic_write_json(token_path, merged, mode=0o600, indent=2)
        clear_config_cache()
        return merged


def save_spotify_grant(
    target: "Path | HuntarrConfig",
    refresh_token: str,
    client_id: str,
) -> dict[str, Any]:
    """Store a newly obtained OAuth refresh token (the exchange, ``huntarr
    auth``) with the client id of the app it was issued to, the only app
    that can refresh it."""
    return save_spotify_token(target, {"refresh_token": refresh_token, "client_id": client_id})


@contextmanager
def refreshing_spotify_grant(token_file: Path) -> Iterator[Callable[[str, str, str], None]]:
    """Hold the token file's locks across an OAuth refresh: Spotify may rotate
    the refresh token, so a second process refreshing at the same time would
    post the token the first just replaced. Read the token file inside. Yields
    ``record(refreshed, refresh_token, client_id)``, which records what the
    refresh proved (``_record_refreshed_grant``) under the held locks."""
    with _token_file_lock(token_file):
        yield lambda refreshed, refresh_token, client_id: _record_refreshed_grant(
            token_file, refreshed, refresh_token, client_id
        )


def _record_refreshed_grant(token_file: Path, refreshed: str, refresh_token: str, client_id: str) -> None:
    """Record what a successful OAuth refresh of *refreshed* proved: the app
    *client_id* owns it, and Spotify may have rotated it to *refresh_token*.
    Written only while the file still holds *refreshed*, so a token
    disconnected, relinked or dropped meanwhile stays as that writer left it.
    Caller holds ``_token_file_lock``."""
    current = _read_json_dict(token_file)
    if current.get("refresh_token") != refreshed:
        return
    if (refresh_token, client_id) == (refreshed, current.get("client_id")):
        return
    atomic_write_json(
        token_file,
        {**current, "refresh_token": refresh_token, "client_id": client_id},
        mode=0o600,
        indent=2,
    )
    clear_config_cache()


def delete_spotify_token(target: "Path | HuntarrConfig") -> None:
    """Remove ``spotify_token.json`` under the same cross-process flock."""
    token_path = target.token_file if isinstance(target, HuntarrConfig) else Path(target)
    with _token_file_lock(token_path):
        try:
            token_path.unlink()
        except FileNotFoundError:
            pass
        clear_config_cache()


# --- Normalized beets-container accessors (also accept SimpleNamespace) ---
# A blank or missing value falls back to the HuntarrConfig field default.

def _stripped(cfg: Any, name: str) -> str:
    val = getattr(cfg, name, None)
    return val.strip() if isinstance(val, str) else ""


def beets_python_bin(cfg: Any) -> str:
    return _stripped(cfg, "beets_python") or HuntarrConfig.beets_python


def beets_automation_dir_str(cfg: Any) -> str:
    return (
        _stripped(cfg, "beets_automation_container_dir").rstrip("/")
        or HuntarrConfig.beets_automation_container_dir
    )


def beets_exec_user_str(cfg: Any) -> str:
    return _stripped(cfg, "beets_exec_user")


def beets_job_script(cfg: Any, name: str) -> str:
    return f"{beets_automation_dir_str(cfg)}/jobs/{name.lstrip('/')}"


@dataclass(frozen=True)
class HuntarrConfig:
    # --- Spotify -----------------------------------------------------------
    spotify_client_id: str
    spotify_client_secret: str
    spotify_creds_saved: bool            # the active pair is the one saved in the UI
    token_file: Path
    want_sources: tuple[str, ...]        # subset of {"saved_albums", "playlists"}
    playlist_exclude: str                # regex on playlist name; "" = none

    # --- slskd -------------------------------------------------------------
    slskd_url: str
    slskd_api_key: str
    search_timeout: int                  # seconds to wait for a search to complete
    max_grabs_per_pass: int              # avalanche guard
    min_candidate_ratio: float           # dir must have >= expected*this audio files
    max_candidate_ratio: float           # ... and <= expected*this (discography guard)
    prefer_lossless: bool
    min_bitrate: int                     # kbps floor for lossy candidates; 0 = off

    # --- want lifecycle ----------------------------------------------------
    owned_coverage: float                # beets items / spotify tracks >= this = owned
    max_attempts: int                    # real grabs before exhausted
    search_miss_cap: int                 # fruitless searches before exhausted
    peer_ban_strikes: int                # auto-ban a peer after N all-failed grabs
    drop_window_hours: int               # release-day aggressive-hunt window
    backoff_seconds: tuple[int, ...]     # delay before attempt 2, 3, ... (last repeats)
    grab_stale_seconds: int              # grabbed but still not owned after this -> retry

    # --- Prowlarr fallback -------------------------------------------------
    prowlarr_url: str
    prowlarr_api_key: str
    prowlarr_fallback: bool              # UI toggle; needs the key to do anything
    prowlarr_after_misses: int           # consecutive slskd misses before asking

    # --- playlist mirror ---------------------------------------------------
    sync_playlists: bool
    playlist_match_cap: int              # max Subsonic lookups per pass
    playlist_prefix: str                 # prepended to mirrored playlist names
    navidrome_url: str
    navidrome_user: str
    navidrome_pass: str

    # --- notifications -----------------------------------------------------
    webhook_url: str
    notify_min_interval: int

    # --- followed artists ---------------------------------------------------
    artist_check_hours: int              # per-artist new-release check cadence

    # --- web UI ------------------------------------------------------------
    ui_port: int                         # 0 disables the UI entirely
    ui_token: str                        # "" = LAN-trusted (stack default)

    # --- plumbing ----------------------------------------------------------
    apply: bool
    interval: int                        # scheduler cadence (seconds)
    beets_db: Path
    navidrome_db: Path                   # play counts for play-weighted backlog (ro)
    audiomuse_url: str                   # sonic-analysis engine ("" = radio off)
    audiomuse_token: str
    quarantine_dir: Path                 # beets quarantine (ro)
    state_dir: Path
    state_db: Path
    log_dir: Path
    log_keep_days: int
    pass_deadline: int                   # wall-clock budget for one pass

    # --- beets console -----------------------------------------------------
    docker_sock: str                     # Docker API unix socket (or a socket proxy's)
    beets_container: str                 # container name for exec
    beets_exec_user: str                 # user for docker exec ("" = default)
    beets_automation_dir: Path           # ro mount of beets automation dir
    music_root: Path                     # ro mount of the music library

    # --- Layer 0/1 additions (defaulted for SimpleNamespace/ctor compat) ---
    # These defaults are the single source: from_env() reads them back as its
    # fallbacks, so HuntarrConfig(...) and an empty environment agree on every
    # field but quarantine_enabled, which from_env() probes (/quarantine mounted?).
    spotify_proxy: str = ""
    storage_fstype: str | None = None
    mountinfo: str = storage.MOUNTINFO   # mount table storage health reads; constructor only
    trusted_proxies: tuple[IpNetwork, ...] = _DEFAULT_TRUSTED_PROXIES
    # Host allowlist as netaddr.split_host (host, port) pairs, port "" = any; () = any host
    allowed_hosts: tuple[tuple[str, str], ...] = ()
    session_lifetime: int = _DEFAULT_SESSION_LIFETIME_DAYS * 86_400  # absolute, seconds
    app_name: str = "Huntarr"
    user_agent_contact: str = ""
    miss_retry_seconds: int = 259_200
    dl_max_bundle_bytes: int = 30 * (1 << 30)
    dl_keep_bytes: int = 60 * (1 << 30)
    dl_ttl_seconds: int = 24 * 3600
    dl_max_files: int = 20_000
    quarantine_enabled: bool = True      # False: none configured and /quarantine not mounted
    beets_music_root: str = ""           # beets' path for music_root; "" = the same path
    beets_quarantine_root: str = ""      # beets' path for quarantine_dir; "" = the same path
    beets_python: str = "python3"
    beets_cli: tuple[str, ...] = ("beet",)
    beets_automation_container_dir: str = "/config/automation"
    huntarr_container: str = "huntarr"
    slskd_container: str = "slskd"
    navidrome_container: str = "navidrome"
    prowlarr_container: str = "prowlarr"
    services: tuple[str, ...] = ()
    schedule_file: Path | None = None
    ytmusic_fallback: bool = False
    ytmusic_after_misses: int = 6
    ytmusic_max_per_pass: int = 2
    ytmusic_drop_dir: Path | None = None
    ytmusic_proxy: str = ""
    ytmusic_sleep_seconds: float = 2.0

    # Knobs the web UI may override live via /state/settings.json; the bounds also
    # bound the matching env var in from_env().
    UI_TUNABLE: ClassVar[dict[str, tuple[int, int] | None]] = {
        "interval": (300, 86_400),
        "max_grabs_per_pass": (1, 50),
        "min_bitrate": (0, 1500),
        "max_attempts": (1, 10),
        "search_miss_cap": (1, 100),
        "prowlarr_after_misses": (1, 20),
        "ytmusic_after_misses": (1, 20),
        "ytmusic_max_per_pass": (1, 10),
        "prefer_lossless": None,          # bool
        "prowlarr_fallback": None,        # bool
        "ytmusic_fallback": None,         # bool
    }

    parse_tunable = staticmethod(parse_tunable)

    @classmethod
    def from_env(cls) -> "HuntarrConfig":
        global _CONFIG_CACHE
        state_dir = Path(_env_str("HUNTARR_STATE_DIR", "/state"))
        settings_path = state_dir / "settings.json"
        apply_path = state_dir / "apply_override"
        app_path = state_dir / "spotify_app.json"

        env_sig = tuple(
            sorted(
                (k, v)
                for k, v in os.environ.items()
                if k == "DOCKER_SOCK" or k.startswith(_ENV_PREFIXES)
            )
        )
        quarantine = _env_quarantine()
        db_sig = (
            (state_dir / "huntarr.db").exists(),
            (state_dir / "hunter.db").exists(),
        )
        cache_key = (
            env_sig,
            quarantine,
            db_sig,
            _stat_sig(settings_path),
            _stat_sig(apply_path),
            _stat_sig(app_path),
        )
        with _CACHE_LOCK:
            if _CONFIG_CACHE is not None and _CONFIG_CACHE[0] == cache_key:
                return _CONFIG_CACHE[1]

        cfg = cls._build_from_env(state_dir, settings_path, quarantine)
        with _CACHE_LOCK:
            _CONFIG_CACHE = (cache_key, cfg)
        return cfg

    @classmethod
    def _build_from_env(
        cls,
        state_dir: Path,
        settings_path: Path,
        quarantine: tuple[Path, bool],
    ) -> "HuntarrConfig":
        ov = _read_json_dict(settings_path)

        def ovi(key: str, default: int) -> int:
            if key not in ov:
                return default
            try:
                val = parse_tunable(key, ov[key])
            except ValueError:
                return default
            return val if isinstance(val, int) and not isinstance(val, bool) else default

        def ovb(key: str, default: bool) -> bool:
            if key not in ov:
                return default
            try:
                val = parse_tunable(key, ov[key])
            except ValueError:
                return default
            return val if isinstance(val, bool) else default

        def tunable_int(key: str, env_name: str, default: int) -> int:
            lo, hi = cls.UI_TUNABLE[key]
            return ovi(key, _env_int(env_name, default, lo, hi))

        # Pair-consistent Spotify app credentials: the pair saved from the UI
        # (spotify_app.json) wins, else the env pair; never mixed across the
        # two sources.
        ui_id, ui_secret = _read_spotify_app(state_dir)
        env_id, env_secret = _env_spotify_app()
        if ui_id and env_id:
            log.info(
                "Spotify app credentials: using the pair saved in the UI (%s), "
                "not SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET",
                state_dir / "spotify_app.json",
            )
        sp_id, sp_secret = (ui_id, ui_secret) if ui_id else (env_id, env_secret)

        raw_sources = [
            s.strip()
            for s in _env_str("HUNTARR_WANT_SOURCES", "saved_albums,playlists").split(",")
            if s.strip()
        ]
        unknown_sources = [s for s in raw_sources if s not in _VALID_WANT_SOURCES]
        if unknown_sources:
            log.warning(
                "Unknown HUNTARR_WANT_SOURCES entries ignored: %s",
                ", ".join(unknown_sources),
            )
        sources = tuple(s for s in raw_sources if s in _VALID_WANT_SOURCES)

        # Empty or unset HUNTARR_STORAGE_FSTYPE disables fstype checking.
        storage_fstype = _env_str("HUNTARR_STORAGE_FSTYPE", "") or None

        music_root = Path(_env_str("HUNTARR_MUSIC_ROOT", "/music"))
        quarantine_dir, quarantine_enabled = quarantine

        raw_cli = _env_str("BEETS_CLI", "")
        beets_cli = cls.beets_cli
        if raw_cli:
            try:
                beets_cli = tuple(shlex.split(raw_cli)) or cls.beets_cli
            except ValueError as exc:
                _rejected("BEETS_CLI", raw_cli, str(exc), cls.beets_cli)
        raw_sched = _env_str("HUNTARR_SCHEDULE_FILE", "")
        schedule_file = Path(raw_sched) if raw_sched else None

        dl_max_bundle_default = int(
            _env_float("HUNTARR_DL_MAX_GB", cls.dl_max_bundle_bytes / (1 << 30), 0.1, 500.0)
            * (1 << 30)
        )
        dl_max_bundle_bytes = _env_int(
            "HUNTARR_DL_MAX_BUNDLE_BYTES",
            dl_max_bundle_default,
            1,
            500 * (1 << 30),
        )
        dl_keep_default = int(
            _env_float("HUNTARR_DL_KEEP_GB", cls.dl_keep_bytes / (1 << 30), 0.1, 2000.0)
            * (1 << 30)
        )
        dl_keep_bytes = _env_int(
            "HUNTARR_DL_KEEP_BYTES",
            dl_keep_default,
            1,
            2000 * (1 << 30),
        )
        dl_ttl_default = int(
            _env_float("HUNTARR_DL_TTL_HOURS", cls.dl_ttl_seconds / 3600, 0.1, 720.0) * 3600
        )
        dl_ttl_seconds = _env_int(
            "HUNTARR_DL_TTL_SECONDS",
            dl_ttl_default,
            60,
            720 * 3600,
        )

        return cls(
            spotify_client_id=sp_id,
            spotify_client_secret=sp_secret,
            spotify_creds_saved=bool(ui_id),
            token_file=state_dir / "spotify_token.json",
            want_sources=sources,
            playlist_exclude=_env_str("HUNTARR_PLAYLIST_EXCLUDE", ""),
            slskd_url=_env_str("SLSKD_URL", "http://slskd:5030").rstrip("/"),
            slskd_api_key=_env_str("SLSKD_API_KEY", ""),
            search_timeout=_env_int("HUNTARR_SEARCH_TIMEOUT", 45, 10, 300),
            max_grabs_per_pass=tunable_int("max_grabs_per_pass", "HUNTARR_MAX_GRABS_PER_PASS", 4),
            min_candidate_ratio=_env_float("HUNTARR_MIN_CANDIDATE_RATIO", 0.8, 0.1, 1.0),
            max_candidate_ratio=_env_float("HUNTARR_MAX_CANDIDATE_RATIO", 2.5, 1.0, 10.0),
            prefer_lossless=ovb(
                "prefer_lossless",
                _env_bool("HUNTARR_PREFER_LOSSLESS", True),
            ),
            min_bitrate=tunable_int("min_bitrate", "HUNTARR_MIN_BITRATE", 192),
            owned_coverage=_env_float("HUNTARR_OWNED_COVERAGE", 0.8, 0.1, 1.0),
            max_attempts=tunable_int("max_attempts", "HUNTARR_MAX_ATTEMPTS", 3),
            search_miss_cap=tunable_int("search_miss_cap", "HUNTARR_SEARCH_MISS_CAP", 8),
            peer_ban_strikes=_env_int("HUNTARR_PEER_BAN_STRIKES", 3, 1, 20),
            drop_window_hours=_env_int("HUNTARR_DROP_WINDOW_HOURS", 48, 0, 336),
            backoff_seconds=_env_int_tuple(
                "HUNTARR_BACKOFF_SECONDS",
                _DEFAULT_BACKOFF,
                minimum=0,
                maximum=30 * 86_400,
            ),
            grab_stale_seconds=_env_int(
                "HUNTARR_GRAB_STALE_SECONDS", 172_800, 3600, 2_592_000
            ),
            sync_playlists=_env_bool("HUNTARR_SYNC_PLAYLISTS", True),
            playlist_match_cap=_env_int("HUNTARR_PLAYLIST_MATCH_CAP", 400, 10, 5000),
            playlist_prefix=_env_str("HUNTARR_PLAYLIST_PREFIX", ""),
            navidrome_url=_env_str("NAVIDROME_URL", "http://navidrome:4533").rstrip("/"),
            navidrome_user=_env_str("NAVIDROME_USER", ""),
            navidrome_pass=_env_str("NAVIDROME_PASS", ""),
            webhook_url=_env_str("NOTIFY_WEBHOOK_URL", ""),
            notify_min_interval=_env_int("NOTIFY_MIN_INTERVAL", 1800, 0, 86_400),
            artist_check_hours=_env_int("HUNTARR_ARTIST_CHECK_HOURS", 24, 1, 720),
            ui_port=_env_int("HUNTARR_UI_PORT", 8080, 0, 65535),
            ui_token=_env_str("HUNTARR_UI_TOKEN", ""),
            apply=_resolve_apply(state_dir),
            interval=tunable_int("interval", "HUNTARR_INTERVAL", 1800),
            beets_db=Path(_env_str("HUNTARR_BEETS_DB", "/beets/musiclibrary.db")),
            navidrome_db=Path(_env_str("HUNTARR_NAVIDROME_DB", "/navidrome/navidrome.db")),
            audiomuse_url=_env_str("AUDIOMUSE_URL", "http://audiomuse:8000").rstrip("/"),
            audiomuse_token=_env_str("AUDIOMUSE_API_TOKEN", ""),
            prowlarr_url=_env_str("PROWLARR_URL", "http://prowlarr:9696").rstrip("/"),
            prowlarr_api_key=_env_str("PROWLARR_API_KEY", ""),
            prowlarr_fallback=ovb(
                "prowlarr_fallback",
                _env_bool("HUNTARR_PROWLARR_FALLBACK", True),
            ),
            prowlarr_after_misses=tunable_int(
                "prowlarr_after_misses", "HUNTARR_PROWLARR_AFTER_MISSES", 2
            ),
            quarantine_dir=quarantine_dir,
            state_dir=state_dir,
            state_db=(
                state_dir / "huntarr.db"
                if (state_dir / "huntarr.db").exists() or not (state_dir / "hunter.db").exists()
                else state_dir / "hunter.db"
            ),
            log_dir=state_dir / "logs",
            log_keep_days=_env_int("HUNTARR_LOG_KEEP_DAYS", 30, 1, 365),
            pass_deadline=_env_int("HUNTARR_PASS_DEADLINE", 1200, 60, 7200),
            docker_sock=_env_str("DOCKER_SOCK", "/var/run/docker.sock"),
            beets_container=_env_str("BEETS_CONTAINER", "beets"),
            beets_exec_user=_env_str("BEETS_EXEC_USER", ""),
            beets_automation_dir=Path(
                _env_str("HUNTARR_BEETS_AUTOMATION", "/beets-automation")
            ),
            music_root=music_root,
            spotify_proxy=_env_str("SPOTIFY_PROXY", cls.spotify_proxy),
            storage_fstype=storage_fstype,
            trusted_proxies=(
                _parse_networks(
                    "HUNTARR_TRUSTED_PROXIES", _env_csv("HUNTARR_TRUSTED_PROXIES", ())
                )
                or _DEFAULT_TRUSTED_PROXIES
            ),
            allowed_hosts=_parse_allowed_hosts(
                "HUNTARR_ALLOWED_HOSTS", _env_csv("HUNTARR_ALLOWED_HOSTS", ())
            ),
            session_lifetime=86_400 * _env_int(
                "HUNTARR_SESSION_LIFETIME_DAYS", _DEFAULT_SESSION_LIFETIME_DAYS, 1, 365
            ),
            app_name=_env_str("HUNTARR_APP_NAME", cls.app_name),
            user_agent_contact=_env_str("HUNTARR_USER_AGENT_CONTACT", cls.user_agent_contact),
            miss_retry_seconds=_env_int(
                "HUNTARR_MISS_RETRY_SECONDS", cls.miss_retry_seconds, 60, 30 * 86_400
            ),
            dl_max_bundle_bytes=dl_max_bundle_bytes,
            dl_keep_bytes=dl_keep_bytes,
            dl_ttl_seconds=dl_ttl_seconds,
            dl_max_files=_env_int("HUNTARR_DL_MAX_FILES", cls.dl_max_files, 100, 200_000),
            quarantine_enabled=quarantine_enabled,
            beets_music_root=_env_str("HUNTARR_BEETS_MUSIC_ROOT", cls.beets_music_root),
            beets_quarantine_root=_env_str(
                "HUNTARR_BEETS_QUARANTINE_ROOT", cls.beets_quarantine_root
            ),
            beets_python=_env_str("BEETS_PYTHON", cls.beets_python),
            beets_cli=beets_cli,
            beets_automation_container_dir=(
                _env_str(
                    "HUNTARR_BEETS_AUTOMATION_CONTAINER_DIR", cls.beets_automation_container_dir
                ).rstrip("/")
                or cls.beets_automation_container_dir
            ),
            huntarr_container=_env_str("HUNTARR_CONTAINER", cls.huntarr_container),
            slskd_container=_env_str("SLSKD_CONTAINER", cls.slskd_container),
            navidrome_container=_env_str("NAVIDROME_CONTAINER", cls.navidrome_container),
            prowlarr_container=_env_str("PROWLARR_CONTAINER", cls.prowlarr_container),
            services=_env_csv("HUNTARR_SERVICES", cls.services),
            schedule_file=schedule_file,
            ytmusic_fallback=ovb(
                "ytmusic_fallback",
                _env_bool("HUNTARR_YTMUSIC_FALLBACK", cls.ytmusic_fallback),
            ),
            ytmusic_after_misses=tunable_int(
                "ytmusic_after_misses", "HUNTARR_YTMUSIC_AFTER_MISSES", cls.ytmusic_after_misses
            ),
            ytmusic_max_per_pass=tunable_int(
                "ytmusic_max_per_pass", "HUNTARR_YTMUSIC_MAX_PER_PASS", cls.ytmusic_max_per_pass
            ),
            ytmusic_drop_dir=(
                Path(_env_str("HUNTARR_YTMUSIC_DROP_DIR", ""))
                if _env_str("HUNTARR_YTMUSIC_DROP_DIR", "")
                else None
            ),
            ytmusic_proxy=_env_str("HUNTARR_YTMUSIC_PROXY", cls.ytmusic_proxy),
            ytmusic_sleep_seconds=_env_float(
                "HUNTARR_YTMUSIC_SLEEP_SECONDS", cls.ytmusic_sleep_seconds, 0.0, 30.0
            ),
        )

    @property
    def effective_beets_music_root(self) -> str:
        """Where the beets container sees ``music_root`` (beets' library paths start here)."""
        return _beets_side(self.beets_music_root, self.music_root)

    @property
    def effective_beets_quarantine_root(self) -> str:
        """Where the beets container sees ``quarantine_dir``."""
        return _beets_side(self.beets_quarantine_root, self.quarantine_dir)

    @property
    def ytmusic_cookies_file(self) -> Path:
        return self.state_dir / "yt_cookies.txt"

    @property
    def beets_console_available(self) -> bool:
        return os.path.exists(self.docker_sock)

    @property
    def spotify_configured(self) -> bool:
        """True when Spotify sync can run: an sp_dc browser cookie is stored.
        Classic OAuth tokens cannot query the web-player GraphQL that sync
        uses; they only reach the Web API (see ``spotify_api_ready``)."""
        return bool(_read_json_dict(self.token_file).get("sp_dc"))

    @property
    def spotify_api_ready(self) -> bool:
        """True when the Spotify Web API (link lookups) can be called: an
        sp_dc cookie, or the app creds plus an OAuth refresh token issued to
        that app."""
        state = _read_json_dict(self.token_file)
        if state.get("sp_dc"):
            return True
        return bool(
            state.get("refresh_token")
            and self.spotify_client_id
            and self.spotify_client_secret
            and _grant_owner(state, self.spotify_client_id) == self.spotify_client_id
        )

    @property
    def spotify_readiness(self) -> dict[str, bool]:
        """The two Spotify readiness flags as every API response reports
        them: ``sync_ready`` (``spotify_configured``) and ``api_ready``
        (``spotify_api_ready``)."""
        return {"sync_ready": self.spotify_configured, "api_ready": self.spotify_api_ready}

    @property
    def slskd_configured(self) -> bool:
        return bool(self.slskd_url and self.slskd_api_key)

    @property
    def prowlarr_configured(self) -> bool:
        return bool(self.prowlarr_url and self.prowlarr_api_key)

    @property
    def ytmusic_configured(self) -> bool:
        return self.ytmusic_drop_dir is not None and self.ytmusic_drop_dir.is_dir()


def _beets_side(beets_root: str, huntarr_side: Path) -> str:
    return (beets_root.strip() or str(huntarr_side)).rstrip("/") or "/"


__all__ = [
    "FALSE_WORDS",
    "HuntarrConfig",
    "TRUE_WORDS",
    "beets_automation_dir_str",
    "beets_exec_user_str",
    "beets_job_script",
    "beets_python_bin",
    "clear_config_cache",
    "delete_spotify_app",
    "delete_spotify_token",
    "parse_tunable",
    "refreshing_spotify_grant",
    "save_apply_override",
    "save_spotify_app",
    "save_spotify_grant",
    "save_spotify_token",
    "save_tunables",
]
