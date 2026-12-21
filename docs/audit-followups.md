# Audit follow-ups

This is the handoff list for the next agent working on the codebase-audit branch (`fix/audit-defects`). It lists what is still open after the audit-fix PR. Every item below was checked against the merged tree when this was written. Line numbers drift, so grep before editing.

## Ground rules

These carry over from the audit work.

- **Commits:** commit as the repo's configured git user only. No `Co-Authored-By`, no "Generated with", and no AI attribution in commits, PRs or code.
- **Bug fixes:** write a test that fails on the current code first. Then fix, one commit per item.
- **Quality bar:** orthogonal, SOLID, no split brain (one mechanism per concern), no god objects, no smells. When you replace something, delete the old one.
- **Layers:** keep `tests/test_architecture.py` green. It enforces the 6-layer `LAYER_MAP` in `music_scout/__init__.py`. Don't move a module across layers without saying why.
- **Tests:** run all of the following, which must pass with 0 failures. At the last hand-off (`fix/review-defects`) there were 1013 Python tests (1 skipped) and 120 JS tests.
  - `python -m unittest discover -s tests -t .` (the CI form)
  - `python -m unittest discover -s tests` (plain form)
  - `node --test tests/js/`
- **Lint:** ruff and mypy must pass clean: `ruff check music_scout tests` and `mypy music_scout`, with the versions pinned in the `dev` extra (`pip install -e ".[dev]"`). CI's lint job runs both.
- **Spend:** keep it proportional. The app is about 28.6k lines. Do at most about 2 review rounds per area, then one final review.

## Side branches

`wip/migration-runner`, `wip/proc-registry` and `wip/g5-log-redaction` are superseded by `fix/backend-followups`, which took their tests. They can be deleted.

## From the second review of PR #4

Another agent reviewed PR #4. Its claims were checked against the code.

**Fixed on `fix/review-defects`** (one commit each, with a test that failed first):
- `lock.is_locked()` missed held locks on Btrfs, where `/proc/locks` names a device that isn't `st_dev`.
- A same-script parenthetical counted as an artist alias ("Genesis (band)" matched "The Band").
- The removal manifest write crashed on undecodable path bytes, after the files had moved.
- State writes used Python's implicit transactions, so a failed write was committed by the next `transaction()`. The connection is now autocommit, and `StateDB.commit()` is gone.
- The removal sweep quarantined leftovers in folders outside the music root.
- The removal preflight passed when a required fstype couldn't be read.
- `X-Forwarded-Proto`/`-Host` were read from the client-written left end.
- An empty `Transfer-Encoding` header passed as absent.
- Item 10 below (`beetcmd` default roots).
- "(Taylor's Version)" was stripped like an edition, so owning the original owned the re-recording.
- A removal killed between a file move and its row drop left the file in quarantine; the finalizer now starts an undo.

**False, don't chase:** "a 501 loops `handle_one_request()` on a half-closed socket". The stdlib's `send_error` sends `Connection: close`, which sets `close_connection`.

**Fixed on `fix/acquisition-bugs`** (one commit each, with a test that failed first):
- Pass: when `BeetsLibrary` failed to open, `run_pass` skipped reconcile but still hunted. The hunt is now skipped too.
- YouTube Music:
  - A download was kept at 60% of the tracks, while reconcile needs `owned_coverage` (80%). It now uses reconcile's rule. That also settles "a non-zero yt-dlp exit with a partial file": a non-zero exit with enough tracks means some were unavailable, and `.part` files aren't audio files.
  - A want deferred, or past `ytmusic_max_per_pass`, counted a miss and could end `exhausted` untried. It now backs off without a miss.
- Wants:
  - Retry on any want that isn't `wanted` starts its hunt afresh.
  - `bump_backoff` is compare-and-set on the want the hunt read.
  - A Discover (`browse:`) download is done when its transfer finishes, closed when it fails, and never hunted.
- Prowlarr ranks `[ALAC M4A]` as lossless.

**Fixed on `fix/spotify-and-downloads`** (one commit each, with a test that failed first):
- A parked playlist sync could mirror a mixed-generation playlist to Navidrome. Only the last complete crawl is mirrored now (`playlists.tracks_gen`).
- The Spotify OAuth refresh holds the token-file lock from read to write-back, so two processes never spend the same rotating refresh token.
- Unsaving an album, or dropping it from a playlist, unlinks that source after the next complete crawl. The want and its files stay; re-saving links it again.
- The downloads registry is the `download_bundles` table, edited in write transactions. A legacy `downloads/index.json` is imported once at startup and removed.

**Fixed on `fix/process-and-security`** (one commit each, with a test that failed first):
- `Jobs.cancel()` signals a local job's PID only while the process identity recorded at spawn still matches.
- A shutdown during a timed-out pass's 10 s `TIMEOUT_GRACE` cuts it to `STOP_GRACE`; that path took up to 12.2 s.
- The PID-1 reaper reaps an orphan that reuses the PID of a tracked child already collected, instead of asking the stale `Popen`.
- `throttle.py`:
  - Live lockouts are never evicted. A table holding only lockouts refuses new keys until one expires.
  - A sign-in password over `MAX_PASSWORD` (256) fails unhashed and still counts against the throttle.
- `MUSIC_SCOUT_ALLOWED_HOSTS` reads a URL as its host and port; an entry that is still not a host is logged and matches nothing.
- `/api/radio` uses `HttpSession`, whose errors are redacted.
- A crashed pass's error is redacted (`http_client.redact_text`) in `heartbeat.json` and the pass history; viewers get pass stats with error texts reduced to "error".
- `start_ui` takes one config source, asked at start and on every request.

**Fixed on `fix/ui-bugs`** (one commit each, with a test that failed first):
- A `#/jobs?id=<id>` link drops the id from its history entry before the drawer opens, so closing the drawer lands on `#/jobs` instead of opening it again.
- "Run for real" and "Re-run" post the job's id to `POST /api/jobs/rerun`. The server starts the job again from what it recorded: `beets_scripts.rerun_script` for a script job, or the recorded argv for a `music_scout` job.
  - Smart-merge runs through its own `beets_scripts.smart_merge`, so its `--apply` is reachable.
  - Import and yt-grab re-run as well.
  - Only `beet` commands still go through the console's confirm.
- A blank optional number in Beets → Scripts → music-scout CLI is left out of the command.
- Every Request, Complete, Upgrade and Hunt button asks one question, `requestable(want)`: is there no want, or only a closed one?
  - An explicit request (`resurrect=True`) now reopens a `done` want, as it already did a `skipped` or `exhausted` one.
  - Automatic sources still leave a closed want closed.

**Owner decisions** (both taken as recommended):
- **Downloads registry:** move it into SQLite.
- **Spotify unsave:** drop the source link and keep downloaded files.

## P1 and P2: done on `fix/backend-followups`

Each of these has its own commit and a test that failed first.

- **Item 1, one finalization ledger.** `Jobs.complete(job)` hands a library finalizer a `MusicScoutState` in `BEGIN IMMEDIATE`. The job's `finalize_state='done'` mark commits with the hook's effects, under a compare-and-set on its attempt. A duplicate run rolls back and gets `FinalizationSuperseded`. libops' `library_job_finalized:*` ledger is gone. A migration step marks the jobs it finalized as done, then deletes its rows.
- **Item 2, one migration runner.** `db._MIGRATIONS` lists the steps in order (`tables`, `columns`, `indexes`, `want-sources`, `finalization-ledger`). Each step has a `needed` check and an apply.
  - An up-to-date DB takes no lock.
  - Otherwise the runner does everything in one `BEGIN IMMEDIATE` and checks each step again under the lock. It backs up before the destructive step and commits once.
- **Item 3, process groups.** `proc_registry` is the one place that spawns a child in its own process group, signals one, or kills a group on timeout or interrupt (`spawn_group`, `signal_group`, `run_group`). yt-dlp and jobs both go through it. PDEATHSIG is set only while the process has one thread; the reasoning is in the commit.
- **Item 4.** Playlist ownership is recorded in `state.transaction()`. `nd_playlists.lock` is gone.
- **Item 5, busy DB.** `db.is_busy` (SQLITE_BUSY only; LOCKED is a bug a retry repeats) makes the router answer 503 with `Retry-After` for any route. The recovery route's own handling is gone.
- **Item 7, HTTP clients.**
  - Clients take their User-Agent and the Spotify proxy from `cfg` only.
  - The playlist-mirror error and ytmusic's proxy go through `http_client` redaction (`redact_text`, `redact_known_url`).
  - `http_client.RedactingLogFilter` is attached to the log handlers in the CLI and in PID 1.
- **Item 8.** `domain.fold_and` is the one `&` / `+` / `and` rule. `identity_name` and `matching` use it. A table test pins `identity_name`, `norm_artist`, `norm_album` and `manual_key`; no stored key changed.
- **Item 11.** Recovery's storage check that ignored the mount table was dead code (`quarantine_dir` is required), so it is deleted.
- **Item 12.** The library cache is dropped once per finished job, by the finalizer registry.
- **Item 14.** Spotify's `connected` aliases are gone; readers use `sync_ready`.
- **Item 15.** A route that returns anything but a `Response` is a logged 500.
- **Item 16.**
  - The want drawer looks up ownership by the want's stored `ident_rgid`.
  - The smart_merge re-run claim no longer holds on the current re-run path, so nothing changed.

## Done on `fix/config-sweep`

- **Item 9, config access.**
  - Config fields are read as plain attributes. The 22 `getattr(cfg, …, default)` reads are gone, along with the duplicates behind them (`downloads`' own bundle limits, and the `getattr`-based beets accessors in `config.py`).
  - MusicBrainz and ListenBrainz lookups take a required `cfg`. `PoliteClient` takes an injected limiter, and `MusicScoutConfig.from_env()` is called only in `cli.py` and `scheduler.py`.
  - Every blocklist function and `upsert_want` takes a required `cfg`. `blocklist._resolve()` decides the path with a single mount check; before, `snapshot()` checked twice, and a mount change between the checks read neither file.
  - `tests/support/configs.make_cfg(**overrides)` is the one test factory.
- **Item 13, `auth.py` split.**
  - The cookie helpers are in `web/cookies.py`, the password primitives and `AuthError` in `passwords.py` (L1), and `Perm` in `web/router.py`.
  - The audit trail is opened beside `Auth`, not through it.
  - `_Server` owns the `RefusalTally` and the `Throttle`, and `Ctx` is handed both.
  - A refusal is counted in memory by `audit.note_refusal`, which opens the store only to write a window that has closed.
  - A refused `create_user` rolls back, so it holds no write lock.

## Done on `refactor/split-modules`

- **Module splits.** Each large module is now split into one module per responsibility:
  - `ytmusic.py` → `ytmusic_errors`, `ytmusic_cookies`, `ytdlp`, `ytmusic_account`, `ytmusic_search`, `ytmusic_download`.
  - `libops.py` → `removal_helper`, `removal_plan`, `removal_runs`, `blocklist_admin`, `removal_saga`.
  - `libquery_browse.py` → `libquery_albums`, `libquery_artists`, `libquery_tracks`, `libquery_facets`.
  - `config.py` (951 → 684 lines) → `envparse`, `ui_settings`, `spotify_creds`.
  - `WantsRepo` → `want_rows`, `wants`, `grabs`, `hunt_queue`, `want_status`, `want_queries`. All six share the state's one connection, and none commits on its own.
- **Thin routes.** The library, wants and Spotify routes parse the request, call a service and answer. The rules moved to `library_catalogue`, `beet_actions`, `album_requests`, `link_resolver`, `spotify_views`, `hunting`, `seeding`, `spsync` and `playlist_sync`.
- **One refusal mechanism.** Every service refusal raises `refusal.Refused(kind, message, **detail)`. `web/context.py` maps kind → status in one table, and `answer()` turns a refusal into the response. The per-service exception classes, the `(status, body)` tuples and the per-route status tables are gone.
- **One way to write an audit row.** `audit.record_row`, reached from a request through `Ctx.record`, writes a row after the `Auth` connection has closed, and only on paths that write. Neither a refused sign-in nor a locked-out UI token opens a store, and `_authorize` counts its refusals after `Auth` exits. `RefusalTally.count` adds a refusal and closes its window under one lock.
- **Fixes:**
  - `/api/add` asks the owned check with the track count it was given.
  - A blocked artist sent with a bad count still gets 409.
  - `/api/candidates` closes the state before its slskd search.
  - Every request key comes from `domain.request_key`.

## Done on `fix/leftovers`

- **Item 18, small leftovers.**
  - A blocked-artist browse download whose post-send `record_peer_grab` meets a busy DB is logged and answered 200, not 503, so a retry doesn't send it again.
  - `removal_saga`'s two `blocklist.invalidate()` calls are gone. `blocklist_admin.edit` invalidates on every write.
  - No private name crosses modules. The shared helpers are `domain.backoff_delay`, `domain.is_safe_segment` and `domain.walk_confined`. No `__all__` or re-export lists a private name.
  - `answer()` maps `SlskdError`, `MBUnavailable`, `YtMusicError` and `DockerError` to their statuses, beside the refusal mapping. A test pins every moved site. Three mappings stay per route, on purpose:
    - `RequestException`/`ValueError` → `"musicbrainz: …"`: the types aren't MusicBrainz's own.
    - The two Spotify routes, which disagree on the message.
    - `PolicyError`, a `ValueError` caught as input validation.
  - `run_group` killing the group after `communicate()` reaped the child is correct, so it stays. The group outlives the child while any member lives, and that member keeps the PGID reserved. Skipping the signal would leave yt-dlp's ffmpeg running after a Ctrl-C, and a test now pins this.

## Done on `chore/lint-gate`

- **Item 17, lint gate.**
  - `pyproject.toml` configures ruff (py311; E, F, W, I, B, SIM, UP, RUF and BLE; E501 ignored) and mypy (python 3.11, unused ignores warned). The `dev` extra pins both.
  - BLE is on, so each deliberate catch-all carries `noqa: BLE001`. Before, those markers were dead.
  - All 178 ruff findings and all 65 mypy errors are fixed. None of the mypy errors was a live None bug. The only `type: ignore` left is the beets import in `helpers/library_remove.py`, since beets is installed only in its own container.
  - CI has a `lint` job, and the image job needs it. `pull_request` runs for every base branch, so stacked PRs get CI.

## Item 6, Linux verification: done by CI

CI on `main` after #4–#14 merged (`3419127`) passed:
- **Tests:** the suite on Linux, Python 3.11–3.14, with every declared dependency installed (yt-dlp, `urllib3>=2.0`). That covers the Linux-only reaper, PDEATHSIG and mountinfo tests.
- **Image:** the image build, and its smoke test:
  - the app runs as `PUID`/`PGID`;
  - the docker socket's group and an added group survive the privilege drop;
  - `music-scout health` runs as the HEALTHCHECK runs it;
  - nothing under the state dir ends up owned by root.

The suite has not run inside the Alpine image itself.

No items are left open.

## P3: front end (WP-F round-3 review): done on `fix/ui-bugs`

The UI lives in `music_scout/web/static/`. JS tests live in `tests/js/`.

- **R3-1:** a status answer that names new open statuses redraws the view only once no sheet is open (`redrawIfStale`). If a render has since drawn the view afresh, it doesn't redraw at all.
- **R3-3:** `wants_status_map` sends `active`, and `wantBadge` adds the idle badge. Artist and playlist views now say when nothing hunts a want.
- **R3-4:** the sheet stack's retired-sheet, reload and double-pick paths have tests. The reload fixture carries another page's `ovlPage`.
- **R3-5:** these behaviours have tests:
  - the idle badge when `active` is missing;
  - the want drawer's Drop;
  - a paused program's Pause, Resume and Clear. The fixture is `{ wanted: 4 }`.
- **R3-6:** missing fields fail closed.
  - The idle badge needs `active === false`.
  - YouTube Music needs `lossless_only === false`.
  - The queue shows "waiting for status…" until it knows the open statuses.
  - Only full want rows (`/api/wants`, `/api/want`) carry `lossless_only`, and only the views built on them offer YouTube Music.
- **R3-7:** every Request, Complete, Upgrade and Hunt site uses one `requestable(w)`. It is true for no want or a closed one, and stays false until the open statuses are known.
- **R3-8:** a library job refreshes the facets when the server answers `job.mode === "apply"` (`followLibraryJob`). `startLibraryJob` and `confirmBeetsRun` share it.
- **R3-9:** `passToast` keeps the action's own outcome and adds "No pass could be queued — see the logs".
- **R3-10:** `leaveSheets` (`core/overlay.js`) steps history back over every open sheet, then navigates, so the new view's entry takes the sheets' place. `navigate()`, the palette, the phone menu and any in-app link inside a sheet all go through it.
- **R3-11:** what `app.js` used to own now has its own modules, and views import them directly:
  - `core/status.js`: the status store and the open-status helpers;
  - `core/toast.js`: `toast` and `errToast`;
  - `core/pass.js`: `passToast`.
- **Contract test:** `tests/test_ui_reads_fields_the_api_sends.py` lists each field the UI relies on, the JS that reads it and the route that sends it.
  - One test checks that each JS file still reads its field.
  - One test checks, against a live server, that each route still sends its field.

## Known limitations (documented, not bugs to fix now)

- A crash between a grab being claimed and being recorded leaves a short window. Reconcile releases the unsent claim after a threshold that grows with `MUSIC_SCOUT_PASS_DEADLINE`. A fast failure that is cleared early is released unsent.
- ALAC in `.m4a` isn't detected as lossless from the file extension.
- Upgrade rows (DATA-6): on the old code, a finalizer that raised was still stamped finalized. Those rows migrate to `done`, so wants they parked stay `skipped`; there's no marker to detect them.
- The beets container's own `maintenance.sh` cron, the watcher and imports don't take the `library:mutate` lock. Covering them needs a shared `flock` in the beets config dir.
- Credit matching misses transliterations and short forms, which would need MusicBrainz ids or aliases. The slskd/Prowlarr path matcher trades precision for recall.
- The schema upgrade is one-way (the backup is `<db>.pre-want-sources`) and needs SQLite ≥ 3.35.

## Done on `refactor/state-facade`

- **The `MusicScoutState` facade is gone.** Every caller names its store, e.g. `state.wants.upsert_want(...)` or `st.peers.banned_peers()`.
  - `__getattr__`, `_repos` and `WantsRepo`'s `owner` back-reference are removed.
  - `events_repo` is now `events`.
  - The three type errors the facade's `Any` had hidden are fixed.

The roadmap has no items left.
