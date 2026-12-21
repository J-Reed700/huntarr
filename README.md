# Music Scout

Music Scout is a lightweight, self-hosted music acquisition orchestrator and library console. It connects your MusicBrainz requests, Spotify library, Soulseek (`slskd`), Prowlarr, beets library, and Navidrome playlists into a single container with a minimal dependency footprint (`python:3.12-alpine` + `requests`).

```
                    ┌────────────────────── music-scout container ───────────────────────┐
                    │                                                                   │
 Spotify API ──────▶│  SYNC        Saved albums + playlists ──▶ wants DB (/state)       │
                    │   │                                                               │
 beets DB ─────────▶│  RECONCILE   Wants ⇄ beets DB (read-only owned oracle)            │
 (mode=ro)          │   │          Owned = normalized artist/album + coverage threshold │
                    │   │                                                               │
 slskd / Prowlarr ◀▶│  HUNT        Tiered search ──▶ rank (lossless → fit → slot)       │
                    │   │          ──▶ enqueue best candidate (shadow or live mode)     │
                    │   │                                                               │
 Navidrome API ◀───│  MIRROR      Cached Spotify playlists ──▶ Navidrome (Subsonic)    │
                    └───────────────────────────────────────────────────────────────────┘
```

Music Scout mounts your library read-only and never deletes or modifies media files itself. It enqueues downloads, syncs playlists and (with the optional YouTube Music fallback) writes new albums into a drop folder for your importer; optional library mutations (tagging, journaled removal to quarantine, undo) execute inside your beets container through allowlisted, dry-run-first jobs.

---

## Requirements & How Music Scout Fits Your Stack

- **Required:**
  - **[beets](https://beets.io/)** (`musiclibrary.db` mounted into Music Scout, opened strictly `mode=ro`) — Music Scout uses beets as its single source of truth for what you already own, browsing the library, gap-fill/lossless-upgrade seeding, and retiring wants once downloads land.
  - **Your own beets import workflow** (e.g., `beet import`, a cron job, or a folder watcher) — Music Scout enqueues downloads into `slskd` / Prowlarr; once your importer adds those files to `musiclibrary.db`, Music Scout's next reconcile pass marks the wants done.
  - **[slskd](https://github.com/slskd/slskd)** (and/or **Prowlarr**) — for searching and downloading albums.
- **Optional (disabled automatically when unconfigured/unmounted):**
  - **Spotify** (browser `sp_dc` cookie or developer OAuth app) for syncing playlists, saved albums, liked songs, and followed artists.
  - **Navidrome** (Subsonic API + optional read-only `navidrome.db`) for playlist mirroring and play-weighted backlog sorting.
  - **Prowlarr**, **YouTube Music (yt-dlp + YouTube Premium 256k AAC)**, **AudioMuse**, **ntfy/Gotify/Discord webhooks**.
  - **Docker socket** (`/var/run/docker.sock`, ideally through a socket proxy; see [Docker Socket](#docker-socket)) to enable the live `beet` console, container status checks, and journaled undoable removals inside any stock beets container (Music Scout bundles its own portable removal/undo helper and native `/state/artist_blocklist.txt` — no external helper scripts required; if you mount custom maintenance scripts at `MUSIC_SCOUT_BEETS_AUTOMATION`, they appear automatically in **Beets → Scripts**).

---

## Quick Start

1. **Download the compose and environment templates:**
   ```sh
   curl -fsSLO https://raw.githubusercontent.com/J-Reed700/music-scout/main/docker-compose.example.yml
   curl -fsSLO https://raw.githubusercontent.com/J-Reed700/music-scout/main/.env.example
   mv docker-compose.example.yml docker-compose.yml
   mv .env.example .env
   ```

2. **Edit `.env` and `docker-compose.yml`:**
   - Mount your persistent state directory to `/state`, your music library (read-only) to `/music`, and your beets config directory (`musiclibrary.db`) to `/beets`.
   - Set `PUID`/`PGID` to the host user that should own `/state` (default `1000:1000`; see [Container User](#container-user-puidpgid)).
   - Set `SLSKD_URL` and `SLSKD_API_KEY` (and optionally `NAVIDROME_*`, `PROWLARR_*`, `SPOTIFY_*`, `NOTIFY_WEBHOOK_URL`).
   - Keep `MUSIC_SCOUT_APPLY=0` initially to run in **Shadow Mode** (syncs, reconciles, and searches without enqueueing downloads or writing playlists).

3. **Start Music Scout (pulls multi-arch `ghcr.io/j-reed700/music-scout:latest`):**
   ```sh
   docker compose up -d
   ```

4. **Open the Web UI** at `http://<host>:8080`.
   - On first visit, Music Scout starts in **setup mode** and prompts you to create the initial `admin` account. The form asks for a one-time **setup token**: it is printed in the container log at startup (`docker logs music-scout`) and stored in `<state>/setup-token` (mode `0600`), and is deleted once the admin exists.
   - Connect Spotify from **Settings → Spotify** (either via `sp_dc` browser cookie or OAuth developer app) if you want playlist/album sync.
   - Flip the **SHADOW ⇄ LIVE** switch in the top bar (or set `MUSIC_SCOUT_APPLY=1` in `.env`) when you are ready to enqueue real downloads.

---

## Upgrading: Want Sources

This release replaces each want's single `source` label with links to every source that wants the album: playlists by Spotify id, followed artists by MBID, the gap-fill/upgrade programs, requests. The first start converts the state DB, one way:

- **Backup first.** Before changing anything, Music Scout copies the state DB to `music_scout.db.pre-want-sources` beside it. An existing file of that name is never overwritten.
- **SQLite ≥ 3.35.** The conversion drops a column. The Docker image ships a new enough SQLite; on an older platform Music Scout refuses to start with `music-scout's schema upgrade needs SQLite ≥ 3.35 (found X); use the Docker image or a newer platform` and leaves the DB as it was.
- **Rolling back.** Stop Music Scout, delete `music_scout.db-wal` and `music_scout.db-shm`, and move `music_scout.db.pre-want-sources` over `music_scout.db`. Changes made since the upgrade are lost.
- **What carries over.** A program whose last Pause, Resume or Clear in the old release was a Pause stays paused (read from its event log); one last cleared is not paused, and its cleared wants stay skipped. Wants the old release parked because their playlist's hunt was off, or their program paused, return as `wanted` but idle, and are hunted again when that source is turned back on (or at once, if another hunted playlist holds the album). The old release recorded nothing to tell a playlist's cleared wants from its parked ones, so those return the same way. A `wanted` want the old release hunted that no source would hunt now keeps hunting as the user's own (`manual`) where the user asked for it: a pick from a playlist whose hunt is off or that was forgotten, or a want of a paused program that was requested from the library or retried. Other wants of a paused program wait for resume; releases of artists no longer followed stop. Explicit drops, blocklist skips and removal-job parks stay as they were. An album asked for by name is keyed by its full title, edition included, so an edition and its plain album are two wants.

### How sources decide what is hunted
- A want is hunted while it is `wanted` and one of its sources is active: a playlist with hunt on, a followed artist, an unpaused program, or a source without a switch (request, manual, saved albums).
- Turning a source off (hunt off, forgetting a playlist, unfollowing an artist, pausing a program) changes no want's status: its wants stay `wanted`, idle, until it or another source wants them again. `skipped` means an explicit drop, a Clear, a blocklist hit or a removal job.
- **Retry** on an idle want makes it the user's own (a `manual` source), so it is hunted. So does a grab you start of a dropped, exhausted or finished want, once it is sent: the want is hunted afresh if the grab fails. A grab slskd refuses leaves the want as it was. Completing or upgrading one album from the library is a `request` as well as the program's: hunted while the program is paused, kept when it is cleared.
- **Clear** (a program's Clear, or `/api/drop_source` with `kind:name` or a bare kind for all sources of that kind) unlinks that source from every want, then skips the open wants no other source wants, noted `cleared: <source>`. Clearing a program also lifts its pause.
- A grab is claimed before it is sent, by the hunter only while a source still wants the album; a failed send hands the claim back. A claim whose process died before sending is released by reconcile once it is older than 2 × (`MUSIC_SCOUT_PASS_DEADLINE` + 900 s), if nothing was recorded for it and slskd shows no transfer. No grab goes stale before that bound either, whatever `MUSIC_SCOUT_GRAB_STALE_SECONDS` says; a stale claim with nothing recorded is released the same way, its peer uncharged, when slskd shows no transfer for it or cannot be asked (then a cancel of any transfer it left is tried; it fails while slskd is unreachable). A claim whose transfer slskd shows was sent fails like any grab, fast or at stale. One that fails fast before its grab is recorded waits for the record, or, if its process died, for that same bound, when the grab is counted if slskd still lists the failed transfer then: an attempt spent, its peer charged, and its folder not sent again. One whose failed transfer slskd cleared before the bound is released as unsent.

### API changes
- `/api/wants` and `/api/want` rows add `active` (bool): whether a source that is not paused or cleared still wants the album (a playlist with its hunt off counts as paused). A `wanted` want is hunted only while it is active. `source` stays the label of the want's first source.
- `/api/wants` and `/api/want` rows add `lossless_only` (bool): only a lossless copy satisfies the want. It is the rule the hunter, Prowlarr, YouTube Music and the manual grab apply: true for an upgrade want, cleared and retried or not. For such a want `/api/candidates` lists only lossless folders, and `/api/grab` answers 400 `a lossless upgrade takes only a lossless copy` to a folder with no audio file or with an audio file whose extension is not a lossless one. The check is by file extension, so ALAC in `.m4a` is not recognised as lossless.
- `/api/status` adds `open_statuses` (`["wanted", "grabbed", "exhausted"]`): what counts as open in the queue, the Spotify views and `music-scout status`.
- `/api/automation` adds `programs.gapfill_paused` and `programs.upgrade_paused` (bool). Program and `sources` counts count each want once per source kind.
- `/api/automation/program`: `pause` returns `paused` (wants that stopped hunting) and `resume` returns `resumed` (wants that started again).
- `/api/drop` returns in `dropped` the wants actually dropped (open ones), not the number of ids sent.
- `/api/grab` answers 409 `already grabbed from <peer> — Retry to release it first` for a want already grabbed, and 409 `want changed meanwhile — reload and try again` if it changed during the request; `/api/slskd_download` answers the same for a folder whose want is already grabbed.
- `/api/playlist_toggle` with hunt on returns `moved` (wants already linked to the playlist that it queues again; with hunt off, the ones it idles) and `added` (albums its sync then queues: new wants, or existing ones newly linked to it). `/api/spotify/playlist_forget`'s `parked` counts the wants that stopped hunting.
- `/api/spotify/request` with `source: "playlist:<name>"` records the albums as a request (`request:<name>`); the playlist itself wants only what its sync links.

---

## Architecture Overview

Music Scout is organized into strict, acyclic layers under `music_scout/` (the authoritative map is `LAYER_MAP` in `music_scout/__init__.py`, enforced by `tests/test_architecture.py`):

1. **Layer 0 — Domain & Settings (`core/`, `core/domain.py`, `core/ports.py`, `core/config.py`, `core/envparse.py`, `core/ui_settings.py`, `core/spotify_creds.py`, `core/storage.py`, `core/lock.py`, `core/matching.py`, `core/proc_identity.py`, `core/pass_trigger.py`, `core/netaddr.py`, `core/refusal.py`, `core/pass_budget.py`, `core/readiness.py`):**
   Pure normalization and path-confinement helpers, interfaces, env/override configuration (`MusicScoutConfig`) with its bounded env readers, the writers of the settings the web UI edits and of the Spotify app pair and token files, client-address and host-name normalization, mount and filesystem health probes, `flock` concurrency locks, the one artist-matching rule every acquisition source (slskd, Prowlarr, YouTube Music) applies to candidates, process identity (boot id + start time) so a recycled PID is never mistaken for a live job, and the coalesced, durable "run a pass now" request marker the scheduler consumes.
2. **Layer 1 — Infrastructure (`infra/`, `infra/db.py`, `infra/http_client.py`, `infra/dockerctl.py`, `infra/notify.py`, `infra/proc_registry.py`, `infra/ttl_cache.py`, `infra/throttle.py`, `infra/passwords.py`):**
   SQLite schema/WAL helpers, bounded-timeout HTTP sessions, Docker socket client, rate-limited webhook alerts, child-process registry, TTL caches, the sign-in failure throttle, and password hashing and checks.
3. **Layer 2 — Data & Auth (`data/`, `data/repos/`, `data/state.py`, `data/auth.py`, `data/audit.py`, `data/blocklist.py`, `data/blocklist_admin.py`, `data/library/`, `data/library/backends/`, `data/library/library.py`, `data/library/catalogue.py`, `data/library/libquery/`, `data/removal/`):**
   `music_scout.db` wants/peers/artists/events/Spotify-cache repositories and store, scrypt password hashing + cookie/token RBAC, the audit log, pluggable `LibraryBackend` registry (`data/library/backends/`) with built-in `BeetsLibraryBackend` and read-only `NavidromeLibraryBackend` (`mode=ro`), backend-agnostic owned-oracle and catalog query facades (`data/library/library.py`, `data/library/libquery/facade.py`), faceted album/artist/track filtering, duplicate detection, the artist blocklist, and the standalone removal helper (`data/removal/library_remove.py`) that resolves, journals and undoes library removals inside the beets container.
4. **Layer 3 — External Clients (`clients/`, `clients/slskd_client.py`, `clients/prowlarr.py`, `clients/spotify.py`, `clients/spgql.py`, `clients/subsonic.py`, `clients/mb.py`, `clients/listenbrainz.py`, `clients/ytmusic/`):**
   Integrations for Soulseek (`slskd`), Prowlarr fallback search, YouTube Music Tier-3 official album/single fallback (with optional YouTube Premium cookie sign-in for 256 kbps AAC format `141`), Spotify (OAuth Web API + cookie GraphQL), Subsonic/Navidrome, MusicBrainz metadata/cover art, and ListenBrainz popularity data.
5. **Layer 4 — Operations & Pipelines (`services/`, `services/spsync.py`, `services/playlist_sync.py`, `services/seeding.py`, `services/reconcile.py`, `services/hunting.py`, `services/pipeline.py`, `services/downloads.py`, `services/recovery.py`, `services/count_backfill.py`, `services/runtime.py`, `services/album_requests.py`, `services/link_resolver.py`, `services/spotify_views.py`, `services/cover_art.py`, `services/system_status.py`, `services/spotify_service.py`, `services/artist_service.py`, `services/discover_service.py`, `services/backup_service.py`, `services/ytmusic_service.py`, `services/jobs/`, `services/beets/`):**
   Resumable Spotify sync and playlist mirroring, want seeding, the reconcile and hunt stages of the orchestration pass (`sync` → `reconcile` → `hunt` → `mirror`), allowlisted `beet` command builder with blast-radius previews, beets watcher/quarantine/script runners, background job tracker with its one registry of at-least-once job finalizers, journaled undoable library removals, streaming ZIP bundle builder, quarantine recovery, and the bounded MusicBrainz track-count backfill.
6. **Layer 5 — Entrypoints (`__main__.py`, `cli.py`, `scheduler.py`, `web/`):**
   Supervisor PID 1 (`scheduler.py`) spawning bounded `music-scout pass` subprocesses, the `music-scout` operator CLI, and the threaded stdlib HTTP server (`context.py`, `router.py`, `cookies.py`, `common.py`, `server.py`, `framing.py`, `admission.py`, `identity.py`, `routes/`) + zero-build ES-module SPA (`music_scout/web/static/`).

### Key Design Guarantees
- **beets DB is the single owned-oracle:** Opened strictly read-only (`mode=ro`) to avoid dual-truth re-grab loops.
- **Shadow mode by default (`MUSIC_SCOUT_APPLY=0`):** Toggleable live from the Web UI via `/state/apply_override` without restarting the container.
- **Bounded HTTP timeouts:** External client requests enforce explicit timeouts and retry/circuit-breaker guards.
- **Journaled, undoable library removals:** Removing artists/albums/tracks from the Web UI moves files to quarantine with a JSON manifest so removals can be undone from **Library → Removed**. Removal and undo are serialized with every library job Music Scout starts; a maintenance script scheduled outside Music Scout is not, so although each track stays fail-safe, run such a script from **Beets → Scripts** or outside removal windows. On mergerfs, a move between branches is a copy: where `link-exdev` or `rename-exdev` is set to answer with a symlink (`abs-symlink` or `rel-symlink`), Music Scout takes no such symlink for the file and copies it instead, so quarantine, and the library after an undo, hold the files themselves.

---

## Environment Variables

See [`.env.example`](.env.example) for the complete annotated list, including the accepted range of every numeric setting. A value that does not parse or is out of range is ignored with a warning in the log, and the default is used.

On/off settings accept `1`, `true`, `yes`, `on`, `y`, `enable` or `enabled` for on and `0`, `false`, `no`, `off`, `n`, `disable` or `disabled` for off, in any case. **Upgrade note:** older releases treated every other word as off; now any other word keeps the setting's default and logs a warning, so check the log after upgrading if you used a spelling not listed here.

Key variables include:

### Core & Storage
| Variable | Default | Description |
|---|---|---|
| `PUID` / `PGID` | `1000` / `1000` | Numeric user/group Music Scout runs as inside the container; `/state` is handed to them at start (`PUID=0` keeps root: right under rootless Docker, discouraged otherwise) |
| `MUSIC_SCOUT_APPLY` | `0` | `0` = shadow mode, `1` = live mode (overridden by UI toggle `/state/apply_override`) |
| `MUSIC_SCOUT_INTERVAL` | `1800` | Seconds between scheduled passes (`300`–`86400`) |
| `MUSIC_SCOUT_PASS_DEADLINE` | `1200` | Wall-clock timeout in seconds for a single pass (`60`–`7200`) |
| `MUSIC_SCOUT_STATE_DIR` | `/state` | Persistent directory for `music_scout.db`, logs, art cache, tokens, and backups |
| `MUSIC_SCOUT_MUSIC_ROOT` | `/music` | Music library root mounted inside Music Scout (read-only) |
| `MUSIC_SCOUT_LIBRARY_BACKEND` | `beets` | Pluggable library data backend (built-in: `beets`, `navidrome`) |
| `MUSIC_SCOUT_BEETS_DB` | `/beets/musiclibrary.db` | Path to beets SQLite database (opened `mode=ro`) |
| `MUSIC_SCOUT_NAVIDROME_DB` | `/navidrome/navidrome.db` | Optional Navidrome SQLite DB (read-only) for play-weighted backlog sorting |
| `MUSIC_SCOUT_QUARANTINE_DIR` | `/quarantine` | Quarantine root; unset or empty uses `/quarantine` if that mount exists and otherwise disables quarantine features |
| `MUSIC_SCOUT_STORAGE_FSTYPE` | *(empty)* | Optional required filesystem type (e.g. `fuse.mergerfs`). Leave empty for standard filesystems (`ext4`, `xfs`, `zfs`, `btrfs`, `apfs`, etc.) |
| `MUSIC_SCOUT_APP_NAME` | `MusicScout` | Application prefix used in outbound HTTP `User-Agent` headers |
| `MUSIC_SCOUT_USER_AGENT_CONTACT` | *(empty)* | Optional contact email or URL appended to MusicBrainz/CoverArtArchive `User-Agent` |

### Integrations & Hunting
| Variable | Default | Description |
|---|---|---|
| `SLSKD_URL` / `SLSKD_API_KEY` | `http://slskd:5030` / *(empty)* | `slskd` REST endpoint and API key |
| `NAVIDROME_URL` / `NAVIDROME_USER` / `NAVIDROME_PASS` | `http://navidrome:4533` / *(empty)* | Navidrome server and credentials for Subsonic playlist mirroring |
| `PROWLARR_URL` / `PROWLARR_API_KEY` | `http://prowlarr:9696` / *(empty)* | Optional Prowlarr fallback after `MUSIC_SCOUT_PROWLARR_AFTER_MISSES` Soulseek misses |
| `AUDIOMUSE_URL` / `AUDIOMUSE_API_TOKEN` | `http://audiomuse:8000` / *(empty)* | Optional AudioMuse endpoint for sonic radio playlists |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | *(empty)* | Optional Spotify developer app credentials. A pair saved in the Web UI (`/state/spotify_app.json`) takes precedence over this pair; the two are never mixed |
| `SPOTIFY_PROXY` | *(empty)* | Optional HTTP/SOCKS proxy URL for outbound Spotify requests |
| `NOTIFY_WEBHOOK_URL` | *(empty)* | Optional webhook URL (ntfy-compatible) for grab/exhaustion/health alerts |
| `MUSIC_SCOUT_WANT_SOURCES` | `saved_albums,playlists` | Comma-separated Spotify auto-want sources (`saved_albums`, `playlists`) |
| `MUSIC_SCOUT_OWNED_COVERAGE` | `0.8` | Minimum track coverage ratio (`0.1`–`1.0`) to treat an album as owned |
| `MUSIC_SCOUT_PREFER_LOSSLESS` | `1` | Prefer lossless candidates over lossy |
| `MUSIC_SCOUT_MIN_BITRATE` | `192` | Minimum kbps for lossy candidates (`0`–`1500`; `0` disables) |

> **Upgrade note (Spotify app credentials):** the pair saved in the Web UI now beats `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`; earlier versions let the env pair win. If you once saved a pair in the UI and later moved to the env pair, the stale saved pair is now used. The log says which pair is in use when both exist; clear the saved pair with `POST /api/spotify/creds/clear` (or delete `/state/spotify_app.json`) to hand back to the env pair. Either way, the Spotify link you made with the env app keeps working; there is no need to link again.

### Web UI, Reverse Proxy & Beets Console
| Variable | Default | Description |
|---|---|---|
| `MUSIC_SCOUT_UI_PORT` | `8080` | Web UI listen port (`0` disables the HTTP server) |
| `MUSIC_SCOUT_UI_TOKEN` | *(empty)* | Optional static admin API token (`X-Music-Scout-Token` header) for scripts/automation; use at least 32 random characters (`openssl rand -hex 32`); a shorter token is warned about at startup, and wrong guesses at it from all clients count toward one lockout that also refuses the right token |
| `MUSIC_SCOUT_TRUSTED_PROXIES` | `127.0.0.1/32,::1/128` | Trusted reverse-proxy CIDRs for `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host` (loopback only; add your proxy's address or subnet, never a whole LAN: startup warns about networks that broad) |
| `MUSIC_SCOUT_ALLOWED_HOSTS` | *(empty)* | Comma-separated `host[:port]` names the UI answers to (an entry without a port allows any port; a URL such as `https://nas.example.com` counts as its host and port, and an entry that is neither is logged at startup and matches nothing). The `Host` header and, from a trusted proxy, every `X-Forwarded-Host` value must each match, so also list the `Host` your proxy sends upstream (or have it pass the public one); anything else gets `400`. Empty allows any host |
| `MUSIC_SCOUT_SESSION_LIFETIME_DAYS` | `30` | Absolute sign-in session lifetime in days (`1`–`365`); activity never extends a session past it |
| `DOCKER_SOCK` | `/var/run/docker.sock` | Unix socket of the Docker API (or of a socket proxy) for container health checks and the Beets console; see [Docker Socket](#docker-socket) |
| `MUSIC_SCOUT_SERVICES` | *(empty)* | Comma-separated container names to monitor on Dashboard/Settings; empty auto-discovers core containers (`music-scout`, `beets`, `slskd`, `navidrome`, `prowlarr`) |
| `BEETS_CONTAINER` | `beets` | Target beets container name for `docker exec` |
| `BEETS_EXEC_USER` | *(empty)* | User for `docker exec` inside the beets container (empty uses the container's default user) |
| `BEETS_PYTHON` | `python3` | Python interpreter inside the beets container |
| `BEETS_CLI` | `beet` | `beet` command inside the beets container (supports space-separated args) |
| `MUSIC_SCOUT_BEETS_MUSIC_ROOT` | `MUSIC_SCOUT_MUSIC_ROOT` | Music root path inside the beets container; leave unset unless beets mounts the library at a different path |
| `MUSIC_SCOUT_BEETS_QUARANTINE_ROOT` | `MUSIC_SCOUT_QUARANTINE_DIR` | Quarantine root path inside the beets container; leave unset unless it differs |
| `MUSIC_SCOUT_BEETS_AUTOMATION` | `/beets-automation` | Optional automation scripts & blocklist mount inside Music Scout |
| `MUSIC_SCOUT_BEETS_AUTOMATION_CONTAINER_DIR` | `/config/automation` | Matching automation directory path inside the beets container |
| `MUSIC_SCOUT_SCHEDULE_FILE` | *(empty)* | Optional JSON file of scheduled jobs (`[{"time": "...", "job": "...", "what": "..."}]`); defaults to `<MUSIC_SCOUT_BEETS_AUTOMATION>/schedule.json` |

The bundled removal/undo helper runs inside the beets container and finds the library through beets' own config, then `BEETS_DB` in the **beets** container's environment, then `/config/musiclibrary.db`.

---

## Container User (PUID/PGID)

The image starts as root only long enough to:

1. give its `music-scout` account the numeric `PUID`/`PGID` (default `1000:1000`),
2. hand files under the state directory (and the account's home) that it does not already own to that user. No symlinks are followed, and the walk enters neither another filesystem (`find -xdev`) nor any bind mount or volume mounted inside the state directory (read from `/proc/self/mountinfo`, since those often share the host's filesystem). The music library is never chowned. **Volumes nested inside `/state` are not chowned:** the start log names each one, so chown it on the host if Music Scout must write there,
3. add the account to the group that owns the Docker socket, if one is mounted, and to every group the container was given with compose `group_add` (Docker gives those to root, and `su-exec` would otherwise drop them). Root's own groups from the image (0, 1, 2, 3, 4, 6, 10, 11, 20, 26 and 27 on Alpine) are not passed on. A `group_add` gid among them still is, because Docker then lists it once more; a container runtime that de-duplicates that list hides the repeat, and the gid is dropped (start the container with compose `user:` there instead). It is dropped too when `user:` keeps root but names a group (`user: "0:G"`), as Docker then gives root none of its image groups: of G and the `group_add` gids, those among root's image groups are dropped and the rest passed on. `group_add: ["0"]` makes Music Scout a member of group root and logs a warning,

and then runs Music Scout as that user (`su-exec`), so the scheduler remains PID 1. `docker exec music-scout music-scout <command>` and the healthcheck drop to the same user. Root-owned `/state` data left by older images is handed over on the first start.

- Set `PUID`/`PGID` to the host user that should own `./state`. That user also needs read access to the music library and the Navidrome database, and write access to the YouTube Music drop folder if you use one.
- The directory holding the beets database (`/beets` in the example compose file) must be **writable** by `PUID`:`PGID`. Music Scout opens the database read-only and never writes it, but SQLite creates the `-shm`/`-wal` files next to it even for readers. The simplest setup uses the same `PUID`/`PGID` as your beets container. The entrypoint logs a warning at start when the directory is not writable.
- `PUID=0` keeps everything running as root and logs a warning at start. Under rootful Docker that is host root, so it is discouraged. Under **rootless Docker, set `PUID=0`**: container root is your unprivileged host user there, and any other `PUID` makes `./state` owned by a sub-uid on the host. `PGID=0` is allowed but also logs a warning. Ids must be plain decimal numbers (`1000`, not `01000`).
- Starting the container as a non-root user (compose `user:`) skips this setup; you then manage `./state` ownership and the socket group (`group_add`) yourself. Use this for a read-only root filesystem (compose `read_only: true`): the setup above edits `/etc/passwd` and `/etc/group`, so a group it cannot join is only logged, and a `PUID`/`PGID` other than `1000` stops the container.
- Always use the `music-scout` command for `docker exec` (`docker exec music-scout music-scout <command>`). `docker exec music-scout python3 -m music_scout.cli <command>` bypasses that wrapper, runs as root and can leave root-owned files in `./state` that Music Scout then cannot write.

**Upgrading from images that ran as root.** Only `/state` is handed over automatically. Other writable mounts keep whatever root created in them:

- `/beets`: root-owned `musiclibrary.db-shm`/`-wal` files left by an older Music Scout can make the new user's reads fail. Make the directory and those files writable by `PUID`:`PGID` (or delete the two files while beets and Music Scout are stopped; SQLite recreates them).
- The YouTube Music drop folder: albums written there by older images, and any leftover `.music_scout_yt_*` staging folders, stay root-owned. `chown -R PUID:PGID` them on the host, or let your importer move them away.

---

## Docker Socket

The socket is optional. It enables container status checks, the live `beet` console, scripts and journaled removals inside your beets container.

**Access to the Docker API is root-equivalent on the host.** A client that can reach it can start a privileged container that mounts the host filesystem. Mounting the socket `:ro` does not change that: it only stops the container replacing the socket file, while API requests still go through. Music Scout itself runs unprivileged, but it joins the socket's group, and that membership grants exactly this level of access.

Music Scout makes only these Docker API calls (`music_scout/infra/dockerctl.py`, unversioned paths):

| Call | Used for |
|---|---|
| `GET /containers/{name}/json` | Container state and health, and the beets container's environment |
| `GET /containers/{name}/logs` | Recent log lines for the containers shown in the UI |
| `POST /containers/{name}/exec` | Create a `beet`/helper/script command inside the beets container |
| `POST /exec/{id}/start` | Run that command and collect its output |
| `GET /exec/{id}/json` | Read the command's exit code |

Music Scout joins the socket's group when that group may write the socket, including group `0` (root), which some NAS hosts use; the entrypoint logs a warning then, but a socket that group can write already makes the group root-equivalent. A world-writable socket needs no group. A socket that neither its group nor everyone may write leaves the Docker features off, with a warning. Under rootless Docker, set `PUID=0` (see [Container User](#container-user-puidpgid)); otherwise use a socket proxy whose socket its group may write.

Recommended: put a **socket proxy** between Music Scout and Docker that allows only those method/path pairs (ideally only for the container names Music Scout manages: `BEETS_CONTAINER` and the services you monitor) and denies everything else, notably `POST /containers/create`. Music Scout's Docker client connects only to a **Unix socket** at `DOCKER_SOCK`, so the proxy must expose a Unix socket (one that listens only on TCP cannot be used); mount that socket into Music Scout and point `DOCKER_SOCK` at it. Even behind a proxy, `exec` lets Music Scout run commands inside the allowed containers, so restrict container names wherever your proxy supports it.

---

## Reverse-Proxy Deployment

Music Scout's built-in HTTP server supports running behind any reverse proxy (Nginx, Caddy, Traefik, Apache, etc.):

- **Forwarded headers:** Music Scout evaluates `X-Forwarded-For` right-to-left and only trusts `X-Forwarded-Proto` / `X-Forwarded-Host` when the TCP peer is inside `MUSIC_SCOUT_TRUSTED_PROXIES`, which defaults to loopback only. If your proxy reaches Music Scout from another host or a Docker network, add its address or subnet (e.g. `MUSIC_SCOUT_TRUSTED_PROXIES=127.0.0.1/32,::1/128,172.18.0.0/16`); trust no wider range than the proxy needs, since any trusted peer can set these headers. Until then every request appears to come from the proxy's address, so the per-IP sign-in lockout applies to all users together, and HTTPS sign-ins through the proxy are refused as cross-origin (`403`); the log names any peer whose `X-Forwarded-*` headers are ignored. Request caps count each client (an IPv6 client by its `/64`) at the address a trusted proxy forwards, so users behind one proxy do not share them; a trusted proxy is exempt from the per-peer connection cap, though its connections count toward the server's total. If you also browse on the machine running Music Scout (bare metal or `network_mode: host`), set `MUSIC_SCOUT_ALLOWED_HOSTS`: a DNS-rebinding page in that browser connects from loopback, which is trusted as a proxy, and the allowlist is what refuses it.
- **Upgrading:** startup now logs a WARNING when `MUSIC_SCOUT_TRUSTED_PROXIES` lists a network as broad as a whole private range (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) or wider than a `/16` (IPv6 `/48`): every host in it could choose the client address that sign-in throttling and the audit trail record. Narrow it to your proxy's address (e.g. `172.18.0.2/32`) or its Docker network (e.g. `172.18.0.0/16`).
- **HTTPS & cookies:** When `X-Forwarded-Proto: https` is present from a trusted proxy, Music Scout sets `Secure` on session cookies and emits `Strict-Transport-Security`.
- **CSRF protection:** State-changing `POST` requests authenticated via cookies verify `Sec-Fetch-Site` and `Origin`/`Referer` against the effective `Host` (including trusted `X-Forwarded-Host`). Ensure your reverse proxy preserves the public `Host` or forwards `X-Forwarded-Host`.
- **Streaming & timeouts:** ZIP bundle downloads (`/api/dl/...`) support HTTP `Range` requests and can be large; disable proxy response buffering if needed and allow generous read timeouts for `/api/candidates` (up to ~45s).

---

## CLI Commands

Run commands inside the container via `docker exec music-scout music-scout <command>` (the `music-scout` wrapper runs them as `PUID`:`PGID`; see [Container User](#container-user-puidpgid)):

```sh
music-scout status                                   # Print want counts and open wants
music-scout pass [--apply|--dry-run] [--limit N]     # Run one orchestration pass
music-scout add "Artist" "Album" [--force]           # Add a manual want (checks owned-gate)
music-scout drop "Artist" ["Album"] [--source SRC]   # Un-want matching SQL LIKE patterns
music-scout seed-gaps [--dry-run]                    # Seed wants for partial albums in beets
music-scout seed-upgrades [--dry-run]                # Seed lossless-upgrade wants for lossy albums
music-scout auth                                     # Interactive Spotify OAuth token setup
music-scout health                                   # JSON healthcheck output (used by Compose)
```

### User Management (`music-scout user`)
```sh
music-scout user list
music-scout user add <username> [--role viewer|operator|admin] [--password-stdin]
music-scout user passwd <username> [--password-stdin]   # prompts on a TTY; never takes the password from argv
music-scout user role <username> <viewer|operator|admin>
music-scout user enable|disable|delete|revoke <username>
```

---

## Web UI Roles (RBAC)

Music Scout enforces role-based access control across all Web UI views and API routes:

| Role | Permissions |
|---|---|
| **`viewer`** | Read-only access to Dashboard, Discover, Queue, Artists, Spotify, Library, Downloads, Activity, and own Account/session management. Can download single tracks and ZIP bundles. |
| **`operator`** | All `viewer` permissions plus creating/editing/dropping wants, running passes, toggling Shadow/Live mode, managing peers and blocklists, running allowlisted Beets console commands/scripts, and performing journaled library removals/undos. |
| **`admin`** | All `operator` permissions plus user management (`Settings → Users`), viewing the audit trail (`Activity → Audit`), and full API token equivalence (`X-Music-Scout-Token` operates as a synthetic admin). |

> **Password recovery:** If all admin passwords are lost, reset one from the host shell with `docker exec -it music-scout music-scout user passwd <username>`.
