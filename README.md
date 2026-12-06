# Huntarr v5.0.0

Huntarr is a lightweight, self-hosted music acquisition orchestrator and library console. It connects your MusicBrainz requests, Spotify library, Soulseek (`slskd`), Prowlarr, beets library, and Navidrome playlists into a single container with a minimal dependency footprint (`python:3.12-alpine` + `requests`).

```
                    ┌──────────────────────── huntarr container ─────────────────────────┐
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

Huntarr never deletes or modifies your media files directly. It enqueues downloads and syncs playlists; optional library mutations (tagging, journaled removal to quarantine, undo) execute inside your beets container through allowlisted, dry-run-first jobs.

---

## Requirements & How Huntarr Fits Your Stack

- **Required:**
  - **[beets](https://beets.io/)** (`musiclibrary.db` mounted into Huntarr, opened strictly `mode=ro`) — Huntarr uses beets as its single source of truth for what you already own, browsing the library, gap-fill/lossless-upgrade seeding, and retiring wants once downloads land.
  - **Your own beets import workflow** (e.g., `beet import`, a cron job, or a folder watcher) — Huntarr enqueues downloads into `slskd` / Prowlarr; once your importer adds those files to `musiclibrary.db`, Huntarr's next reconcile pass marks the wants done.
  - **[slskd](https://github.com/slskd/slskd)** (and/or **Prowlarr**) — for searching and downloading albums.
- **Optional (disabled automatically when unconfigured/unmounted):**
  - **Spotify** (browser `sp_dc` cookie or developer OAuth app) for syncing playlists, saved albums, liked songs, and followed artists.
  - **Navidrome** (Subsonic API + optional read-only `navidrome.db`) for playlist mirroring and play-weighted backlog sorting.
  - **Prowlarr**, **YouTube Music (yt-dlp + YouTube Premium 256k AAC)**, **AudioMuse**, **ntfy/Gotify/Discord webhooks**.
  - **Docker socket** (`/var/run/docker.sock:ro`) to enable the live `beet` console, container status checks, and journaled undoable removals inside any stock beets container (Huntarr bundles its own portable removal/undo helper and native `/state/artist_blocklist.txt` — no external helper scripts required; if you mount custom maintenance scripts at `HUNTARR_BEETS_AUTOMATION`, they appear automatically in **Beets → Scripts**).

---

## Quick Start

1. **Download the compose and environment templates:**
   ```sh
   curl -fsSLO https://raw.githubusercontent.com/J-Reed700/huntarr/main/docker-compose.example.yml
   curl -fsSLO https://raw.githubusercontent.com/J-Reed700/huntarr/main/.env.example
   mv docker-compose.example.yml docker-compose.yml
   mv .env.example .env
   ```

2. **Edit `.env` and `docker-compose.yml`:**
   - Mount your persistent state directory to `/state`, your music library (read-only) to `/music`, and your beets config directory (`musiclibrary.db`) to `/beets`.
   - Set `SLSKD_URL` and `SLSKD_API_KEY` (and optionally `NAVIDROME_*`, `PROWLARR_*`, `SPOTIFY_*`, `NOTIFY_WEBHOOK_URL`).
   - Keep `HUNTARR_APPLY=0` initially to run in **Shadow Mode** (syncs, reconciles, and searches without enqueueing downloads or writing playlists).

3. **Start Huntarr (pulls multi-arch `ghcr.io/j-reed700/huntarr:latest`):**
   ```sh
   docker compose up -d
   ```

4. **Open the Web UI** at `http://<host>:8080`.
   - On first visit, Huntarr starts in **setup mode** and prompts you to create the initial `admin` account.
   - Connect Spotify from **Settings → Spotify** (either via `sp_dc` browser cookie or OAuth developer app) if you want playlist/album sync.
   - Flip the **SHADOW ⇄ LIVE** switch in the top bar (or set `HUNTARR_APPLY=1` in `.env`) when you are ready to enqueue real downloads.

---

## Upgrading: Want Sources

This release replaces each want's single `source` label with links to every source that wants the album: playlists by Spotify id, followed artists by MBID, the gap-fill/upgrade programs, requests. The first start converts the state DB, one way:

- **Backup first.** Before changing anything, Huntarr copies the state DB to `huntarr.db.pre-want-sources` beside it. An existing file of that name is never overwritten.
- **SQLite ≥ 3.35.** The conversion drops a column. The Docker image ships a new enough SQLite; on an older platform Huntarr refuses to start with `huntarr's schema upgrade needs SQLite ≥ 3.35 (found X); use the Docker image or a newer platform` and leaves the DB as it was.
- **Rolling back.** Stop Huntarr, delete `huntarr.db-wal` and `huntarr.db-shm`, and move `huntarr.db.pre-want-sources` over `huntarr.db`. Changes made since the upgrade are lost.
- **What carries over.** A program whose last Pause, Resume or Clear in the old release was a Pause stays paused (read from its event log); one last cleared is not paused, and its cleared wants stay skipped. Wants the old release parked because their playlist's hunt was off, or their program paused, return as `wanted` but idle, and are hunted again when that source is turned back on (or at once, if another hunted playlist holds the album). The old release recorded nothing to tell a playlist's cleared wants from its parked ones, so those return the same way. A `wanted` want the old release hunted that no source would hunt now keeps hunting as the user's own (`manual`) where the user asked for it: a pick from a playlist whose hunt is off or that was forgotten, or a want of a paused program that was requested from the library or retried. Other wants of a paused program wait for resume; releases of artists no longer followed stop. Explicit drops, blocklist skips and removal-job parks stay as they were. An album asked for by name is keyed by its full title, edition included, so an edition and its plain album are two wants.

### How sources decide what is hunted
- A want is hunted while it is `wanted` and one of its sources is active: a playlist with hunt on, a followed artist, an unpaused program, or a source without a switch (request, manual, saved albums).
- Turning a source off (hunt off, forgetting a playlist, unfollowing an artist, pausing a program) changes no want's status: its wants stay `wanted`, idle, until it or another source wants them again. `skipped` means an explicit drop, a Clear, a blocklist hit or a removal job.
- **Retry** on an idle want makes it the user's own (a `manual` source), so it is hunted. So does a grab you start of a dropped, exhausted or finished want, once it is sent: the want is hunted afresh if the grab fails. A grab slskd refuses leaves the want as it was. Completing or upgrading one album from the library is a `request` as well as the program's: hunted while the program is paused, kept when it is cleared.
- **Clear** (a program's Clear, or `/api/drop_source` with `kind:name` or a bare kind for all sources of that kind) unlinks that source from every want, then skips the open wants no other source wants, noted `cleared: <source>`. Clearing a program also lifts its pause.
- A grab is claimed before it is sent, by the hunter only while a source still wants the album; a failed send hands the claim back. A claim whose process died before sending is released by reconcile once it is older than 2 × (`HUNTARR_PASS_DEADLINE` + 900 s), if nothing was recorded for it and slskd shows no transfer. No grab goes stale before that bound either, whatever `HUNTARR_GRAB_STALE_SECONDS` says; a stale claim with nothing recorded is released the same way, its peer uncharged, when slskd shows no transfer for it or cannot be asked (then a cancel of any transfer it left is tried; it fails while slskd is unreachable). A claim whose transfer slskd shows was sent fails like any grab, fast or at stale. One that fails fast before its grab is recorded waits for the record, or, if its process died, for that same bound, when the grab is counted if slskd still lists the failed transfer then: an attempt spent, its peer charged, and its folder not sent again. One whose failed transfer slskd cleared before the bound is released as unsent.

### API changes
- `/api/wants` and `/api/want` rows add `active` (bool): whether a source that is not paused or cleared still wants the album (a playlist with its hunt off counts as paused). A `wanted` want is hunted only while it is active. `source` stays the label of the want's first source.
- `/api/wants` and `/api/want` rows add `lossless_only` (bool): only a lossless copy satisfies the want. It is the rule the hunter, Prowlarr, YouTube Music and the manual grab apply: true for an upgrade want, cleared and retried or not. For such a want `/api/candidates` lists only lossless folders, and `/api/grab` answers 400 `a lossless upgrade takes only a lossless copy` to a folder with no audio file or with an audio file whose extension is not a lossless one. The check is by file extension, so ALAC in `.m4a` is not recognised as lossless.
- `/api/status` adds `open_statuses` (`["wanted", "grabbed", "exhausted"]`): what counts as open in the queue, the Spotify views and `huntarr status`.
- `/api/automation` adds `programs.gapfill_paused` and `programs.upgrade_paused` (bool). Program and `sources` counts count each want once per source kind.
- `/api/automation/program`: `pause` returns `paused` (wants that stopped hunting) and `resume` returns `resumed` (wants that started again).
- `/api/drop` returns in `dropped` the wants actually dropped (open ones), not the number of ids sent.
- `/api/grab` answers 409 `already grabbed from <peer> — Retry to release it first` for a want already grabbed, and 409 `want changed meanwhile — reload and try again` if it changed during the request; `/api/slskd_download` answers the same for a folder whose want is already grabbed.
- `/api/playlist_toggle` with hunt on returns `moved` (wants already linked to the playlist that it queues again; with hunt off, the ones it idles) and `added` (albums its sync then queues: new wants, or existing ones newly linked to it). `/api/spotify/playlist_forget`'s `parked` counts the wants that stopped hunting.
- `/api/spotify/request` with `source: "playlist:<name>"` records the albums as a request (`request:<name>`); the playlist itself wants only what its sync links.

---

## Architecture Overview

Huntarr is organized into strict, acyclic layers under `huntarr/`:

1. **Layer 0–1 — Foundation (`domain.py`, `config.py`, `storage.py`, `lock.py`, `db.py`, `http_client.py`, `dockerctl.py`, `notify.py`):**
   Pure normalization and path-confinement helpers, env/override configuration (`HuntarrConfig`), mount and filesystem health probes, `flock` concurrency locks, SQLite schema/WAL helpers, bounded-timeout HTTP sessions, Docker socket client, and rate-limited webhook alerts.
2. **Layer 2 — Data & Auth (`state.py`, `auth.py`, `library.py`, `blocklist.py`, `libquery.py`, `sp_store.py`):**
   `huntarr.db` wants/events/audit store, scrypt password hashing + cookie/token RBAC, read-only beets library queries (`mode=ro`), faceted album/artist/track filtering, duplicate detection, Spotify cache storage, and import blocklist reader.
3. **Layer 3 — External Clients (`slskd_client.py`, `prowlarr.py`, `ytmusic.py`, `spotify.py`, `spgql.py`, `spsync.py`, `playlist_sync.py`, `subsonic.py`, `mb.py`, `listenbrainz.py`):**
   Integrations for Soulseek (`slskd`), Prowlarr fallback search, YouTube Music Tier-3 official album/single fallback (with optional YouTube Premium cookie sign-in for 256 kbps AAC format `141`), resumable Spotify sync (OAuth Web API + cookie GraphQL), Subsonic/Navidrome playlist mirroring, MusicBrainz metadata/cover art, and ListenBrainz popularity data.
4. **Layer 4 — Operations & Pipelines (`pipeline.py`, `beetcmd.py`, `beetsops.py`, `jobs.py`, `libops.py`, `downloads.py`, `recovery.py`, `helpers/library_remove.py`):**
   Orchestration pass (`sync` → `reconcile` → `hunt` → `mirror`), allowlisted `beet` command builder with blast-radius previews, optional beets automation script runner, background job tracker, journaled undoable library removals, streaming ZIP bundle builder, and quarantine recovery.
5. **Layer 5 — Entrypoints (`cli.py`, `scheduler.py`, `web/`):**
   Supervisor PID 1 (`scheduler.py`) spawning bounded `huntarr pass` subprocesses, the `huntarr` operator CLI, and the threaded stdlib HTTP server (`context.py`, `router.py`, `common.py`, `server.py`, `routes/`) + zero-build ES-module SPA (`huntarr/web/static/`).

### Key Design Guarantees
- **beets DB is the single owned-oracle:** Opened strictly read-only (`mode=ro`) to avoid dual-truth re-grab loops.
- **Shadow mode by default (`HUNTARR_APPLY=0`):** Toggleable live from the Web UI via `/state/apply_override` without restarting the container.
- **Bounded HTTP timeouts:** External client requests enforce explicit timeouts and retry/circuit-breaker guards.
- **Journaled, undoable library removals:** Removing artists/albums/tracks from the Web UI moves files to quarantine with a JSON manifest so removals can be undone from **Library → Removed**.

---

## Environment Variables

See [`.env.example`](.env.example) for the complete annotated list. Key variables include:

### Core & Storage
| Variable | Default | Description |
|---|---|---|
| `HUNTARR_APPLY` | `0` | `0` = shadow mode, `1` = live mode (overridden by UI toggle `/state/apply_override`) |
| `HUNTARR_INTERVAL` | `1800` | Seconds between scheduled passes (`300`–`86400`) |
| `HUNTARR_PASS_DEADLINE` | `1200` | Wall-clock timeout in seconds for a single pass |
| `HUNTARR_STATE_DIR` | `/state` | Persistent directory for `huntarr.db`, logs, art cache, tokens, and backups |
| `HUNTARR_MUSIC_ROOT` | `/music` | Music library root mounted inside Huntarr (read-only) |
| `HUNTARR_BEETS_DB` | `/beets/musiclibrary.db` | Path to beets SQLite database (opened `mode=ro`) |
| `HUNTARR_NAVIDROME_DB` | `/navidrome/navidrome.db` | Optional Navidrome SQLite DB (read-only) for play-weighted backlog sorting |
| `HUNTARR_QUARANTINE_DIR` | `/quarantine` | Quarantine root; disabled automatically if unset and `/quarantine` does not exist |
| `HUNTARR_STORAGE_FSTYPE` | *(empty)* | Optional required filesystem type (e.g. `fuse.mergerfs`). Leave empty for standard filesystems (`ext4`, `xfs`, `zfs`, `btrfs`, `apfs`, etc.) |
| `HUNTARR_APP_NAME` | `Huntarr` | Application prefix used in outbound HTTP `User-Agent` headers |
| `HUNTARR_USER_AGENT_CONTACT` | *(empty)* | Optional contact email or URL appended to MusicBrainz/CoverArtArchive `User-Agent` |

### Integrations & Hunting
| Variable | Default | Description |
|---|---|---|
| `SLSKD_URL` / `SLSKD_API_KEY` | `http://slskd:5030` / *(empty)* | `slskd` REST endpoint and API key |
| `NAVIDROME_URL` / `NAVIDROME_USER` / `NAVIDROME_PASS` | `http://navidrome:4533` / *(empty)* | Navidrome server and credentials for Subsonic playlist mirroring |
| `PROWLARR_URL` / `PROWLARR_API_KEY` | `http://prowlarr:9696` / *(empty)* | Optional Prowlarr fallback after `HUNTARR_PROWLARR_AFTER_MISSES` Soulseek misses |
| `AUDIOMUSE_URL` / `AUDIOMUSE_API_TOKEN` | `http://audiomuse:8000` / *(empty)* | Optional AudioMuse endpoint for sonic radio playlists |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | *(empty)* | Optional Spotify developer app credentials (can also be saved in the Web UI) |
| `SPOTIFY_PROXY` | *(empty)* | Optional HTTP/SOCKS proxy URL for outbound Spotify requests |
| `NOTIFY_WEBHOOK_URL` | *(empty)* | Optional webhook URL (ntfy-compatible) for grab/exhaustion/health alerts |
| `HUNTARR_WANT_SOURCES` | `saved_albums,playlists` | Comma-separated Spotify auto-want sources (`saved_albums`, `playlists`) |
| `HUNTARR_OWNED_COVERAGE` | `0.8` | Minimum track coverage ratio (`0.1`–`1.0`) to treat an album as owned |
| `HUNTARR_PREFER_LOSSLESS` | `1` | Prefer lossless candidates over lossy |
| `HUNTARR_MIN_BITRATE` | `192` | Minimum kbps for lossy candidates (`0` disables) |

### Web UI, Reverse Proxy & Beets Console
| Variable | Default | Description |
|---|---|---|
| `HUNTARR_UI_PORT` | `8080` | Web UI listen port (`0` disables the HTTP server) |
| `HUNTARR_UI_TOKEN` | *(empty)* | Optional static admin API token (`X-Huntarr-Token` header) for scripts/automation |
| `HUNTARR_TRUSTED_PROXIES` | `127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16` | Trusted reverse-proxy CIDRs for `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host` |
| `DOCKER_SOCK` | `/var/run/docker.sock` | Docker socket path (mount `:ro` to enable container health checks and Beets console) |
| `HUNTARR_SERVICES` | *(empty)* | Comma-separated container names to monitor on Dashboard/Settings; empty auto-discovers core containers (`huntarr`, `beets`, `slskd`, `navidrome`, `prowlarr`) |
| `BEETS_CONTAINER` | `beets` | Target beets container name for `docker exec` |
| `BEETS_EXEC_USER` | *(empty)* | User for `docker exec` inside the beets container (empty uses the container's default user) |
| `BEETS_PYTHON` | `python3` | Python interpreter inside the beets container |
| `BEETS_CLI` | `beet` | `beet` command inside the beets container (supports space-separated args) |
| `HUNTARR_BEETS_MUSIC_ROOT` | `HUNTARR_MUSIC_ROOT` | Music root path inside the beets container (if mapped differently from Huntarr) |
| `HUNTARR_BEETS_QUARANTINE_ROOT` | `HUNTARR_QUARANTINE_DIR` | Quarantine root path inside the beets container |
| `HUNTARR_BEETS_AUTOMATION` | `/beets-automation` | Optional automation scripts & blocklist mount inside Huntarr |
| `HUNTARR_BEETS_AUTOMATION_CONTAINER_DIR` | `/config/automation` | Matching automation directory path inside the beets container |
| `HUNTARR_SCHEDULE_FILE` | *(empty)* | Optional JSON file of scheduled jobs (`[{"time": "...", "job": "...", "what": "..."}]`); defaults to `<HUNTARR_BEETS_AUTOMATION>/schedule.json` |

---

## Reverse-Proxy Deployment

Huntarr's built-in HTTP server supports running behind any reverse proxy (Nginx, Caddy, Traefik, Apache, etc.):

- **Forwarded headers:** Huntarr evaluates `X-Forwarded-For` right-to-left and only trusts `X-Forwarded-Proto` / `X-Forwarded-Host` when the TCP peer is inside `HUNTARR_TRUSTED_PROXIES`. If your proxy runs on a non-RFC1918 IP or custom bridge subnet, add its CIDR to `HUNTARR_TRUSTED_PROXIES`.
- **HTTPS & cookies:** When `X-Forwarded-Proto: https` is present from a trusted proxy, Huntarr sets `Secure` on session cookies and emits `Strict-Transport-Security`.
- **CSRF protection:** State-changing `POST` requests authenticated via cookies verify `Sec-Fetch-Site` and `Origin`/`Referer` against the effective `Host` (including trusted `X-Forwarded-Host`). Ensure your reverse proxy preserves the public `Host` or forwards `X-Forwarded-Host`.
- **Streaming & timeouts:** ZIP bundle downloads (`/api/dl/...`) support HTTP `Range` requests and can be large; disable proxy response buffering if needed and allow generous read timeouts for `/api/candidates` (up to ~45s).

---

## CLI Commands

Run commands inside the container via `docker exec huntarr huntarr <command>`:

```sh
huntarr status                                   # Print want counts and open wants
huntarr pass [--apply|--dry-run] [--limit N]     # Run one orchestration pass
huntarr add "Artist" "Album" [--force]           # Add a manual want (checks owned-gate)
huntarr drop "Artist" ["Album"] [--source SRC]   # Un-want matching SQL LIKE patterns
huntarr seed-gaps [--dry-run]                    # Seed wants for partial albums in beets
huntarr seed-upgrades [--dry-run]                # Seed lossless-upgrade wants for lossy albums
huntarr auth                                     # Interactive Spotify OAuth token setup
huntarr health                                   # JSON healthcheck output (used by Compose)
```

### User Management (`huntarr user`)
```sh
huntarr user list
huntarr user add <username> [--role viewer|operator|admin]
huntarr user passwd <username>
huntarr user role <username> <viewer|operator|admin>
huntarr user enable|disable|delete|revoke <username>
```

---

## Web UI Roles (RBAC)

Huntarr enforces role-based access control across all Web UI views and API routes:

| Role | Permissions |
|---|---|
| **`viewer`** | Read-only access to Dashboard, Discover, Queue, Artists, Spotify, Library, Downloads, Activity, and own Account/session management. Can download single tracks and ZIP bundles. |
| **`operator`** | All `viewer` permissions plus creating/editing/dropping wants, running passes, toggling Shadow/Live mode, managing peers and blocklists, running allowlisted Beets console commands/scripts, and performing journaled library removals/undos. |
| **`admin`** | All `operator` permissions plus user management (`Settings → Users`), viewing the audit trail (`Activity → Audit`), and full API token equivalence (`X-Huntarr-Token` operates as a synthetic admin). |

> **Password recovery:** If all admin passwords are lost, reset one from the host shell with `docker exec -it huntarr huntarr user passwd <username>`.
