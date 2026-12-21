"""Music Scout settings — env-driven, one dataclass, no surprises.

Container filesystem contract (see docker-compose.yml):
    /state   music-scout's own volume — wants DB, spotify token, heartbeat, logs
    /beets   the beets config dir, for musiclibrary.db. Mounted rw ONLY
             because SQLite WAL readers need the -shm sidecar file; every
             connection Music Scout opens is `mode=ro`. Music Scout never writes here.

The one knob that matters operationally: MUSIC_SCOUT_APPLY — 0 (default) is
shadow mode: full Spotify sync + beets diff + real slskd searches, but
nothing is enqueued and no playlist is written. Set 1 in .env to go live.

Env vars are read through ``envparse``. The files the web UI writes and this
module reads back are written by ``ui_settings`` (tunables, apply mode) and
``spotify_creds`` (Spotify app pair and tokens).
"""
from __future__ import annotations

import ipaddress
import logging
import math
import os
import shlex
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

from music_scout.core import domain, envparse, readiness, storage
from music_scout.core.netaddr import IpNetwork, split_host

log = logging.getLogger("music_scout.config")

# The files in the state dir the web UI writes and from_env() reads back.
SETTINGS_FILE = "settings.json"       # UI_TUNABLE overrides
APPLY_OVERRIDE_FILE = "apply_override"
SPOTIFY_APP_FILE = "spotify_app.json"  # the Spotify app pair saved in the UI

_VALID_WANT_SOURCES = frozenset({"saved_albums", "playlists"})
_ENV_PREFIXES = (
    "MUSIC_SCOUT_",
    "SLSKD_",
    "NAVIDROME_",
    "PROWLARR_",
    "SPOTIFY_",
    "AUDIOMUSE_",
    "NOTIFY_",
    "BEETS_",
    "DOCKER_SOCK",
)
# Loopback only: a LAN reverse proxy must be listed in MUSIC_SCOUT_TRUSTED_PROXIES,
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
_CONVENTIONAL_QUARANTINE = Path("/quarantine")

_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: tuple[tuple[Any, ...], MusicScoutConfig] | None = None


def _env_quarantine() -> tuple[Path, bool]:
    """(quarantine_dir, enabled). An explicit MUSIC_SCOUT_QUARANTINE_DIR is always enabled;
    unset or empty falls back to the conventional mount, enabled only when it exists."""
    raw = envparse.env_str("MUSIC_SCOUT_QUARANTINE_DIR", "")
    if raw:
        return Path(raw), True
    return _CONVENTIONAL_QUARANTINE, _CONVENTIONAL_QUARANTINE.exists()


def _resolve_apply(state_dir: Path) -> bool:
    """Live-togglable apply mode: /state/apply_override beats MUSIC_SCOUT_APPLY."""
    override = state_dir / APPLY_OVERRIDE_FILE
    try:
        if override.exists():
            return override.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        pass
    return envparse.env_bool("MUSIC_SCOUT_APPLY", False)


def read_spotify_app(state_dir: Path) -> tuple[str, str]:
    app = domain.read_json_dict(state_dir / SPOTIFY_APP_FILE)
    cid = app.get("client_id")
    sec = app.get("client_secret")
    if isinstance(cid, str) and isinstance(sec, str):
        cid_s, sec_s = cid.strip(), sec.strip()
        if cid_s and sec_s:
            return cid_s, sec_s
    return "", ""


def env_spotify_app() -> tuple[str, str]:
    """The SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET pair, or ("", "") unless
    both are set."""
    env_id = envparse.env_str("SPOTIFY_CLIENT_ID", "")
    env_secret = envparse.env_str("SPOTIFY_CLIENT_SECRET", "")
    if env_id and env_secret:
        return env_id, env_secret
    if env_id or env_secret:
        log.warning("Ignoring incomplete SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET env pair")
    return "", ""


def grant_owner(token: dict[str, Any], active_client_id: str) -> str:
    """The client id of the app the stored OAuth refresh token was issued to.
    A token that records none (stored before Music Scout recorded it) counts as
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
    if key not in MusicScoutConfig.UI_TUNABLE:
        raise ValueError(f"unknown tunable: {key}")
    spec = MusicScoutConfig.UI_TUNABLE[key]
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


def beets_job_script(cfg: MusicScoutConfig, name: str) -> str:
    """Path of the automation job script *name* as the beets container sees it."""
    return f"{cfg.beets_automation_container_dir}/jobs/{name.lstrip('/')}"


@dataclass(frozen=True)
class SpotifyConfig:
    client_id: str
    client_secret: str
    creds_saved: bool
    token_file: Path
    want_sources: tuple[str, ...]
    playlist_exclude: str
    proxy: str


@dataclass(frozen=True)
class SlskdConfig:
    url: str
    api_key: str
    search_timeout: int
    max_grabs_per_pass: int
    min_candidate_ratio: float
    max_candidate_ratio: float
    prefer_lossless: bool
    min_bitrate: int


@dataclass(frozen=True)
class ProwlarrConfig:
    url: str
    api_key: str
    fallback: bool
    after_misses: int


@dataclass(frozen=True)
class MirrorConfig:
    sync_playlists: bool
    playlist_match_cap: int
    playlist_prefix: str
    navidrome_url: str
    navidrome_user: str
    navidrome_pass: str
    navidrome_db: Path
    audiomuse_url: str
    audiomuse_token: str


@dataclass(frozen=True)
class BeetsConfig:
    db: Path
    quarantine_dir: Path
    quarantine_enabled: bool
    docker_sock: str
    container: str
    exec_user: str
    automation_dir: Path
    music_root: Path
    beets_music_root: str
    beets_quarantine_root: str
    python: str
    cli: tuple[str, ...]
    automation_container_dir: str


@dataclass(frozen=True)
class WebConfig:
    ui_port: int
    ui_token: str
    trusted_proxies: tuple[IpNetwork, ...]
    allowed_hosts: tuple[tuple[str, str], ...]
    session_lifetime: int
    app_name: str
    user_agent_contact: str


@dataclass(frozen=True)
class DownloadsConfig:
    max_bundle_bytes: int
    keep_bytes: int
    ttl_seconds: int
    max_files: int


@dataclass(frozen=True)
class YTMusicConfig:
    fallback: bool
    after_misses: int
    max_per_pass: int
    drop_dir: Path | None
    proxy: str
    sleep_seconds: float


@dataclass(frozen=True)
class RuntimeConfig:
    apply: bool
    interval: int
    state_dir: Path
    state_db: Path
    log_dir: Path
    log_keep_days: int
    pass_deadline: int
    storage_fstype: str | None
    mountinfo: str
    webhook_url: str
    notify_min_interval: int
    artist_check_hours: int
    owned_coverage: float
    max_attempts: int
    search_miss_cap: int
    peer_ban_strikes: int
    drop_window_hours: int
    backoff_seconds: tuple[int, ...]
    grab_stale_seconds: int
    miss_retry_seconds: int
    music_scout_container: str
    slskd_container: str
    navidrome_container: str
    prowlarr_container: str
    services: tuple[str, ...]
    schedule_file: Path | None
    library_backend: str


def _make_tunable_readers(ov: dict[str, Any]):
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
        bounds = MusicScoutConfig.UI_TUNABLE[key]
        if bounds is None:
            raise TypeError(f"{key} is a boolean tunable")
        lo, hi = bounds
        return ovi(key, envparse.env_int(env_name, default, lo, hi))

    return ovb, tunable_int


def _load_spotify_creds(state_dir: Path) -> tuple[str, str, bool]:
    ui_id, ui_secret = read_spotify_app(state_dir)
    env_id, env_secret = env_spotify_app()
    if ui_id and env_id:
        log.info(
            "Spotify app credentials: using the pair saved in the UI (%s), "
            "not SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET",
            state_dir / SPOTIFY_APP_FILE,
        )
    sp_id, sp_secret = (ui_id, ui_secret) if ui_id else (env_id, env_secret)
    return sp_id, sp_secret, bool(ui_id)


def _load_want_sources() -> tuple[str, ...]:
    raw_sources = [
        s.strip()
        for s in envparse.env_str("MUSIC_SCOUT_WANT_SOURCES", "saved_albums,playlists").split(",")
        if s.strip()
    ]
    unknown_sources = [s for s in raw_sources if s not in _VALID_WANT_SOURCES]
    if unknown_sources:
        log.warning(
            "Unknown MUSIC_SCOUT_WANT_SOURCES entries ignored: %s",
            ", ".join(unknown_sources),
        )
    return tuple(s for s in raw_sources if s in _VALID_WANT_SOURCES)


def _load_beets_cli(default_cli: tuple[str, ...]) -> tuple[str, ...]:
    raw_cli = envparse.env_str("BEETS_CLI", "")
    if not raw_cli:
        return default_cli
    try:
        return tuple(shlex.split(raw_cli)) or default_cli
    except ValueError as exc:
        envparse.warn_rejected("BEETS_CLI", raw_cli, str(exc), default_cli)
        return default_cli


def _load_download_limits(
    default_bundle: int,
    default_keep: int,
    default_ttl: int,
) -> tuple[int, int, int]:
    dl_max_bundle_default = int(
        envparse.env_float("MUSIC_SCOUT_DL_MAX_GB", default_bundle / (1 << 30), 0.1, 500.0)
        * (1 << 30)
    )
    dl_max_bundle_bytes = envparse.env_int(
        "MUSIC_SCOUT_DL_MAX_BUNDLE_BYTES", dl_max_bundle_default, 1, 500 * (1 << 30)
    )
    dl_keep_default = int(
        envparse.env_float("MUSIC_SCOUT_DL_KEEP_GB", default_keep / (1 << 30), 0.1, 2000.0)
        * (1 << 30)
    )
    dl_keep_bytes = envparse.env_int(
        "MUSIC_SCOUT_DL_KEEP_BYTES", dl_keep_default, 1, 2000 * (1 << 30)
    )
    dl_ttl_default = int(
        envparse.env_float("MUSIC_SCOUT_DL_TTL_HOURS", default_ttl / 3600, 0.1, 720.0) * 3600
    )
    dl_ttl_seconds = envparse.env_int(
        "MUSIC_SCOUT_DL_TTL_SECONDS", dl_ttl_default, 60, 720 * 3600
    )
    return dl_max_bundle_bytes, dl_keep_bytes, dl_ttl_seconds


@dataclass(frozen=True)
class MusicScoutConfig:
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
    # fallbacks, so MusicScoutConfig(...) and an empty environment agree on every
    # field but quarantine_enabled, which from_env() probes (/quarantine mounted?).
    spotify_proxy: str = ""
    storage_fstype: str | None = None
    mountinfo: str = storage.MOUNTINFO   # mount table storage health reads; constructor only
    trusted_proxies: tuple[IpNetwork, ...] = _DEFAULT_TRUSTED_PROXIES
    # Host allowlist as netaddr.split_host (host, port) pairs, port "" = any; () = any host
    allowed_hosts: tuple[tuple[str, str], ...] = ()
    session_lifetime: int = _DEFAULT_SESSION_LIFETIME_DAYS * 86_400  # absolute, seconds
    app_name: str = "MusicScout"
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
    music_scout_container: str = "music-scout"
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
    library_backend: str = "beets"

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
    def from_env(cls) -> MusicScoutConfig:
        global _CONFIG_CACHE
        state_dir = Path(envparse.env_str("MUSIC_SCOUT_STATE_DIR", "/state"))
        settings_path = state_dir / SETTINGS_FILE
        apply_path = state_dir / APPLY_OVERRIDE_FILE
        app_path = state_dir / SPOTIFY_APP_FILE

        env_sig = tuple(
            sorted(
                (k, v)
                for k, v in os.environ.items()
                if k == "DOCKER_SOCK" or k.startswith(_ENV_PREFIXES)
            )
        )
        quarantine = _env_quarantine()
        cache_key = (
            env_sig,
            quarantine,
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
    ) -> MusicScoutConfig:
        ov = domain.read_json_dict(settings_path)
        ovb, tunable_int = _make_tunable_readers(ov)
        sp_id, sp_secret, sp_saved = _load_spotify_creds(state_dir)
        sources = _load_want_sources()
        storage_fstype = envparse.env_str("MUSIC_SCOUT_STORAGE_FSTYPE", "") or None
        music_root = Path(envparse.env_str("MUSIC_SCOUT_MUSIC_ROOT", "/music"))
        quarantine_dir, quarantine_enabled = quarantine
        beets_cli = _load_beets_cli(cls.beets_cli)
        raw_sched = envparse.env_str("MUSIC_SCOUT_SCHEDULE_FILE", "")
        schedule_file = Path(raw_sched) if raw_sched else None
        dl_max_bundle_bytes, dl_keep_bytes, dl_ttl_seconds = _load_download_limits(
            cls.dl_max_bundle_bytes, cls.dl_keep_bytes, cls.dl_ttl_seconds
        )
        raw_yt_drop = envparse.env_str("MUSIC_SCOUT_YTMUSIC_DROP_DIR", "")

        return cls(
            spotify_client_id=sp_id,
            spotify_client_secret=sp_secret,
            spotify_creds_saved=sp_saved,
            token_file=state_dir / "spotify_token.json",
            want_sources=sources,
            playlist_exclude=envparse.env_str("MUSIC_SCOUT_PLAYLIST_EXCLUDE", ""),
            slskd_url=envparse.env_str("SLSKD_URL", "http://slskd:5030").rstrip("/"),
            slskd_api_key=envparse.env_str("SLSKD_API_KEY", ""),
            search_timeout=envparse.env_int("MUSIC_SCOUT_SEARCH_TIMEOUT", 45, 10, 300),
            max_grabs_per_pass=tunable_int("max_grabs_per_pass", "MUSIC_SCOUT_MAX_GRABS_PER_PASS", 4),
            min_candidate_ratio=envparse.env_float("MUSIC_SCOUT_MIN_CANDIDATE_RATIO", 0.8, 0.1, 1.0),
            max_candidate_ratio=envparse.env_float("MUSIC_SCOUT_MAX_CANDIDATE_RATIO", 2.5, 1.0, 10.0),
            prefer_lossless=ovb(
                "prefer_lossless",
                envparse.env_bool("MUSIC_SCOUT_PREFER_LOSSLESS", True),
            ),
            min_bitrate=tunable_int("min_bitrate", "MUSIC_SCOUT_MIN_BITRATE", 192),
            owned_coverage=envparse.env_float("MUSIC_SCOUT_OWNED_COVERAGE", 0.8, 0.1, 1.0),
            max_attempts=tunable_int("max_attempts", "MUSIC_SCOUT_MAX_ATTEMPTS", 3),
            search_miss_cap=tunable_int("search_miss_cap", "MUSIC_SCOUT_SEARCH_MISS_CAP", 8),
            peer_ban_strikes=envparse.env_int("MUSIC_SCOUT_PEER_BAN_STRIKES", 3, 1, 20),
            drop_window_hours=envparse.env_int("MUSIC_SCOUT_DROP_WINDOW_HOURS", 48, 0, 336),
            backoff_seconds=envparse.env_int_tuple(
                "MUSIC_SCOUT_BACKOFF_SECONDS",
                _DEFAULT_BACKOFF,
                minimum=0,
                maximum=30 * 86_400,
            ),
            grab_stale_seconds=envparse.env_int(
                "MUSIC_SCOUT_GRAB_STALE_SECONDS", 172_800, 3600, 2_592_000
            ),
            sync_playlists=envparse.env_bool("MUSIC_SCOUT_SYNC_PLAYLISTS", True),
            playlist_match_cap=envparse.env_int("MUSIC_SCOUT_PLAYLIST_MATCH_CAP", 1200, 10, 5000),
            playlist_prefix=envparse.env_str("MUSIC_SCOUT_PLAYLIST_PREFIX", ""),
            navidrome_url=envparse.env_str("NAVIDROME_URL", "http://navidrome:4533").rstrip("/"),
            navidrome_user=envparse.env_str("NAVIDROME_USER", ""),
            navidrome_pass=envparse.env_str("NAVIDROME_PASS", ""),
            webhook_url=envparse.env_str("NOTIFY_WEBHOOK_URL", ""),
            notify_min_interval=envparse.env_int("NOTIFY_MIN_INTERVAL", 1800, 0, 86_400),
            artist_check_hours=envparse.env_int("MUSIC_SCOUT_ARTIST_CHECK_HOURS", 24, 1, 720),
            ui_port=envparse.env_int("MUSIC_SCOUT_UI_PORT", 8080, 0, 65535),
            ui_token=envparse.env_str("MUSIC_SCOUT_UI_TOKEN", ""),
            apply=_resolve_apply(state_dir),
            interval=tunable_int("interval", "MUSIC_SCOUT_INTERVAL", 1800),
            beets_db=Path(envparse.env_str("MUSIC_SCOUT_BEETS_DB", "/beets/musiclibrary.db")),
            navidrome_db=Path(envparse.env_str("MUSIC_SCOUT_NAVIDROME_DB", "/navidrome/navidrome.db")),
            audiomuse_url=envparse.env_str("AUDIOMUSE_URL", "http://audiomuse:8000").rstrip("/"),
            audiomuse_token=envparse.env_str("AUDIOMUSE_API_TOKEN", ""),
            prowlarr_url=envparse.env_str("PROWLARR_URL", "http://prowlarr:9696").rstrip("/"),
            prowlarr_api_key=envparse.env_str("PROWLARR_API_KEY", ""),
            prowlarr_fallback=ovb(
                "prowlarr_fallback",
                envparse.env_bool("MUSIC_SCOUT_PROWLARR_FALLBACK", True),
            ),
            prowlarr_after_misses=tunable_int(
                "prowlarr_after_misses", "MUSIC_SCOUT_PROWLARR_AFTER_MISSES", 2
            ),
            quarantine_dir=quarantine_dir,
            state_dir=state_dir,
            state_db=state_dir / "music_scout.db",
            log_dir=state_dir / "logs",
            log_keep_days=envparse.env_int("MUSIC_SCOUT_LOG_KEEP_DAYS", 30, 1, 365),
            pass_deadline=envparse.env_int("MUSIC_SCOUT_PASS_DEADLINE", 1200, 60, 7200),
            docker_sock=envparse.env_str("DOCKER_SOCK", "/var/run/docker.sock"),
            beets_container=envparse.env_str("BEETS_CONTAINER", "beets"),
            beets_exec_user=envparse.env_str("BEETS_EXEC_USER", ""),
            beets_automation_dir=Path(
                envparse.env_str("MUSIC_SCOUT_BEETS_AUTOMATION", "/beets-automation")
            ),
            music_root=music_root,
            spotify_proxy=envparse.env_str("SPOTIFY_PROXY", cls.spotify_proxy),
            storage_fstype=storage_fstype,
            trusted_proxies=(
                _parse_networks(
                    "MUSIC_SCOUT_TRUSTED_PROXIES", envparse.env_csv("MUSIC_SCOUT_TRUSTED_PROXIES", ())
                )
                or _DEFAULT_TRUSTED_PROXIES
            ),
            allowed_hosts=_parse_allowed_hosts(
                "MUSIC_SCOUT_ALLOWED_HOSTS", envparse.env_csv("MUSIC_SCOUT_ALLOWED_HOSTS", ())
            ),
            session_lifetime=86_400 * envparse.env_int(
                "MUSIC_SCOUT_SESSION_LIFETIME_DAYS", _DEFAULT_SESSION_LIFETIME_DAYS, 1, 365
            ),
            app_name=envparse.env_str("MUSIC_SCOUT_APP_NAME", cls.app_name),
            user_agent_contact=envparse.env_str("MUSIC_SCOUT_USER_AGENT_CONTACT", cls.user_agent_contact),
            miss_retry_seconds=envparse.env_int(
                "MUSIC_SCOUT_MISS_RETRY_SECONDS", cls.miss_retry_seconds, 60, 30 * 86_400
            ),
            dl_max_bundle_bytes=dl_max_bundle_bytes,
            dl_keep_bytes=dl_keep_bytes,
            dl_ttl_seconds=dl_ttl_seconds,
            dl_max_files=envparse.env_int("MUSIC_SCOUT_DL_MAX_FILES", cls.dl_max_files, 100, 200_000),
            quarantine_enabled=quarantine_enabled,
            beets_music_root=envparse.env_str("MUSIC_SCOUT_BEETS_MUSIC_ROOT", cls.beets_music_root),
            beets_quarantine_root=envparse.env_str(
                "MUSIC_SCOUT_BEETS_QUARANTINE_ROOT", cls.beets_quarantine_root
            ),
            beets_python=envparse.env_str("BEETS_PYTHON", cls.beets_python),
            beets_cli=beets_cli,
            beets_automation_container_dir=(
                envparse.env_str(
                    "MUSIC_SCOUT_BEETS_AUTOMATION_CONTAINER_DIR", cls.beets_automation_container_dir
                ).rstrip("/")
                or cls.beets_automation_container_dir
            ),
            music_scout_container=envparse.env_str("MUSIC_SCOUT_CONTAINER", cls.music_scout_container),
            slskd_container=envparse.env_str("SLSKD_CONTAINER", cls.slskd_container),
            navidrome_container=envparse.env_str("NAVIDROME_CONTAINER", cls.navidrome_container),
            prowlarr_container=envparse.env_str("PROWLARR_CONTAINER", cls.prowlarr_container),
            services=envparse.env_csv("MUSIC_SCOUT_SERVICES", cls.services),
            schedule_file=schedule_file,
            ytmusic_fallback=ovb(
                "ytmusic_fallback",
                envparse.env_bool("MUSIC_SCOUT_YTMUSIC_FALLBACK", cls.ytmusic_fallback),
            ),
            ytmusic_after_misses=tunable_int(
                "ytmusic_after_misses", "MUSIC_SCOUT_YTMUSIC_AFTER_MISSES", cls.ytmusic_after_misses
            ),
            ytmusic_max_per_pass=tunable_int(
                "ytmusic_max_per_pass", "MUSIC_SCOUT_YTMUSIC_MAX_PER_PASS", cls.ytmusic_max_per_pass
            ),
            ytmusic_drop_dir=Path(raw_yt_drop) if raw_yt_drop else None,
            ytmusic_proxy=envparse.env_str("MUSIC_SCOUT_YTMUSIC_PROXY", cls.ytmusic_proxy),
            ytmusic_sleep_seconds=envparse.env_float(
                "MUSIC_SCOUT_YTMUSIC_SLEEP_SECONDS", cls.ytmusic_sleep_seconds, 0.0, 30.0
            ),
            library_backend=(
                envparse.env_str("MUSIC_SCOUT_LIBRARY_BACKEND", cls.library_backend).strip().lower()
                or cls.library_backend
            ),
        )

    @property
    def spotify(self) -> SpotifyConfig:
        return SpotifyConfig(
            client_id=self.spotify_client_id,
            client_secret=self.spotify_client_secret,
            creds_saved=self.spotify_creds_saved,
            token_file=self.token_file,
            want_sources=self.want_sources,
            playlist_exclude=self.playlist_exclude,
            proxy=self.spotify_proxy,
        )

    @property
    def slskd(self) -> SlskdConfig:
        return SlskdConfig(
            url=self.slskd_url,
            api_key=self.slskd_api_key,
            search_timeout=self.search_timeout,
            max_grabs_per_pass=self.max_grabs_per_pass,
            min_candidate_ratio=self.min_candidate_ratio,
            max_candidate_ratio=self.max_candidate_ratio,
            prefer_lossless=self.prefer_lossless,
            min_bitrate=self.min_bitrate,
        )

    @property
    def prowlarr(self) -> ProwlarrConfig:
        return ProwlarrConfig(
            url=self.prowlarr_url,
            api_key=self.prowlarr_api_key,
            fallback=self.prowlarr_fallback,
            after_misses=self.prowlarr_after_misses,
        )

    @property
    def mirror(self) -> MirrorConfig:
        return MirrorConfig(
            sync_playlists=self.sync_playlists,
            playlist_match_cap=self.playlist_match_cap,
            playlist_prefix=self.playlist_prefix,
            navidrome_url=self.navidrome_url,
            navidrome_user=self.navidrome_user,
            navidrome_pass=self.navidrome_pass,
            navidrome_db=self.navidrome_db,
            audiomuse_url=self.audiomuse_url,
            audiomuse_token=self.audiomuse_token,
        )

    @property
    def beets(self) -> BeetsConfig:
        return BeetsConfig(
            db=self.beets_db,
            quarantine_dir=self.quarantine_dir,
            quarantine_enabled=self.quarantine_enabled,
            docker_sock=self.docker_sock,
            container=self.beets_container,
            exec_user=self.beets_exec_user,
            automation_dir=self.beets_automation_dir,
            music_root=self.music_root,
            beets_music_root=self.beets_music_root,
            beets_quarantine_root=self.beets_quarantine_root,
            python=self.beets_python,
            cli=self.beets_cli,
            automation_container_dir=self.beets_automation_container_dir,
        )

    @property
    def web(self) -> WebConfig:
        return WebConfig(
            ui_port=self.ui_port,
            ui_token=self.ui_token,
            trusted_proxies=self.trusted_proxies,
            allowed_hosts=self.allowed_hosts,
            session_lifetime=self.session_lifetime,
            app_name=self.app_name,
            user_agent_contact=self.user_agent_contact,
        )

    @property
    def downloads(self) -> DownloadsConfig:
        return DownloadsConfig(
            max_bundle_bytes=self.dl_max_bundle_bytes,
            keep_bytes=self.dl_keep_bytes,
            ttl_seconds=self.dl_ttl_seconds,
            max_files=self.dl_max_files,
        )

    @property
    def ytmusic(self) -> YTMusicConfig:
        return YTMusicConfig(
            fallback=self.ytmusic_fallback,
            after_misses=self.ytmusic_after_misses,
            max_per_pass=self.ytmusic_max_per_pass,
            drop_dir=self.ytmusic_drop_dir,
            proxy=self.ytmusic_proxy,
            sleep_seconds=self.ytmusic_sleep_seconds,
        )

    @property
    def runtime(self) -> RuntimeConfig:
        return RuntimeConfig(
            apply=self.apply,
            interval=self.interval,
            state_dir=self.state_dir,
            state_db=self.state_db,
            log_dir=self.log_dir,
            log_keep_days=self.log_keep_days,
            pass_deadline=self.pass_deadline,
            storage_fstype=self.storage_fstype,
            mountinfo=self.mountinfo,
            webhook_url=self.webhook_url,
            notify_min_interval=self.notify_min_interval,
            artist_check_hours=self.artist_check_hours,
            owned_coverage=self.owned_coverage,
            max_attempts=self.max_attempts,
            search_miss_cap=self.search_miss_cap,
            peer_ban_strikes=self.peer_ban_strikes,
            drop_window_hours=self.drop_window_hours,
            backoff_seconds=self.backoff_seconds,
            grab_stale_seconds=self.grab_stale_seconds,
            miss_retry_seconds=self.miss_retry_seconds,
            music_scout_container=self.music_scout_container,
            slskd_container=self.slskd_container,
            navidrome_container=self.navidrome_container,
            prowlarr_container=self.prowlarr_container,
            services=self.services,
            schedule_file=self.schedule_file,
            library_backend=self.library_backend,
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
        return readiness.beets_console_available(self)

    @property
    def spotify_configured(self) -> bool:
        """True when Spotify sync can run: an sp_dc browser cookie is stored."""
        return readiness.spotify_configured(self)

    @property
    def spotify_api_ready(self) -> bool:
        """True when the Spotify Web API (link lookups) can be called."""
        return readiness.spotify_api_ready(self)

    @property
    def spotify_readiness(self) -> dict[str, bool]:
        """The two Spotify readiness flags (``sync_ready``, ``api_ready``)."""
        return readiness.spotify_readiness(self)

    @property
    def slskd_configured(self) -> bool:
        return bool(self.slskd_url and self.slskd_api_key)

    @property
    def prowlarr_configured(self) -> bool:
        return bool(self.prowlarr_url and self.prowlarr_api_key)

    @property
    def ytmusic_configured(self) -> bool:
        return readiness.ytmusic_configured(self)


def _beets_side(beets_root: str, music_scout_side: Path) -> str:
    return (beets_root.strip() or str(music_scout_side)).rstrip("/") or "/"


__all__ = [
    "APPLY_OVERRIDE_FILE",
    "SETTINGS_FILE",
    "SPOTIFY_APP_FILE",
    "BeetsConfig",
    "DownloadsConfig",
    "MirrorConfig",
    "MusicScoutConfig",
    "ProwlarrConfig",
    "RuntimeConfig",
    "SlskdConfig",
    "SpotifyConfig",
    "WebConfig",
    "YTMusicConfig",
    "beets_job_script",
    "clear_config_cache",
    "env_spotify_app",
    "grant_owner",
    "parse_tunable",
    "read_spotify_app",
]
