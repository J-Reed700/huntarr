# Audit follow-ups

This is the handoff list for the next agent working on the codebase-audit branch (`fix/audit-defects`). It lists what is still open after the audit-fix PR. Every item below was checked against the merged tree when this was written. Line numbers drift, so grep before editing.

## Ground rules

These carry over from the audit work.

- **Commits:** commit as the repo's configured git user only. No `Co-Authored-By`, no "Generated with", and no AI attribution in commits, PRs or code.
- **Bug fixes:** write a test that fails on the current code first. Then fix, one commit per item.
- **Quality bar:** orthogonal, SOLID, no split brain (one mechanism per concern), no god objects, no smells. When you replace something, delete the old one.
- **Layers:** keep `tests/test_architecture.py` green. It enforces the 6-layer `LAYER_MAP` in `huntarr/__init__.py`. Don't move a module across layers without saying why.
- **Tests:** run all of the following, which must pass with 0 failures. At the last hand-off (`fix/review-defects`) there were 1013 Python tests (1 skipped) and 120 JS tests.
  - `python -m unittest discover -s tests -t .` (the CI form)
  - `python -m unittest discover -s tests` (plain form)
  - `node --test tests/js/`
- **Lint:** ruff and mypy must show nothing new on files you touch. There is no ruff config yet; until item 17 lands, use `ruff check --select E,F,W,I,B,SIM,RUF,UP --ignore E501`.
- **Spend:** keep it proportional. The app is about 28.6k lines. Do at most about 2 review rounds per area, then one final review.

## Unfinished work on side branches

None of these are merged. Each has a red test or a partial change from a paused agent. Use them as a starting point, or discard them.

| Branch | Contents | Item |
|---|---|---|
| `wip/migration-runner` | A red test for one migration runner; `db.py` partly changed | 2 |
| `wip/proc-registry` | Red tests for process groups, plus a `tests/support/processes.py` helper | 3 |
| `wip/g5-log-redaction` | A red test for redacting urllib3 log records. It is based on the pre-merge WP-A branch, so cherry-pick the test only. | 7 |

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
- `HUNTARR_ALLOWED_HOSTS` reads a URL as its host and port; an entry that is still not a host is logged and matches nothing.
- `/api/radio` uses `HttpSession`, whose errors are redacted.
- A crashed pass's error is redacted (`http_client.redact_text`) in `heartbeat.json` and the pass history; viewers get pass stats with error texts reduced to "error".
- `start_ui` takes one config source, asked at start and on every request.

**Reported, not yet checked.** Verify each with a failing test before fixing; drop any that don't reproduce.
- UI:
  - `#/jobs?id=<id>` opens a drawer that can't be closed.
  - "Run for real"/"Re-run" fails for `smart_merge` (`--apply` unreachable), `resilient_import` and `yt-grab`.
  - A blank optional int in Beets → Scripts → huntarr CLI sends `0` (HTTP 400).
  - `skipped`/`done` wants hide Complete/Upgrade/Request in Library views.

**Owner decisions** (both taken as recommended):
- **Downloads registry:** move it into SQLite.
- **Spotify unsave:** drop the source link and keep downloaded files.

## P1: correctness and robustness

1. **One finalization ledger (M2).**
   - **Now:** `libops._claim_finalization` writes `library_job_finalized:{job_id}` meta rows (`huntarr/libops.py`, about lines 330-446). This is a second "done" ledger beside the Jobs outbox (`jobs.finalize_state` and `job_finalizers`).
   - **Change:** have Jobs hand the finalizer a `complete(job)` context manager:
     - On entry, it opens `BEGIN IMMEDIATE`, and the hook writes its effects on that connection.
     - On exit, it runs `UPDATE jobs SET finalize_state='done' WHERE id=? AND finalize_attempts=? AND finalize_state='pending'`. If `rowcount != 1`, roll back, because it's a duplicate. Otherwise commit.
     - A hook that never calls `complete` is still marked done by the outbox.
     - The blocklist add stays before the transaction, because it is idempotent.
     - Cache invalidation goes after the commit.
     - Add a migration step that deletes leftover `library_job_finalized:%` rows.
   - **Tests:**
     - A crash after commit causes no double effects.
     - A hook that raises leaves the row pending with no partial effects.
     - Two concurrent reconcilers produce one effect.
   - Check the real column and state names in `jobs.py` and `db.py` first.
   - **Reported traps (check first):**
     - The hook must write on the same connection Jobs holds the transaction on. A second `HuntarrState` connection would wait on the write lock until "database is locked".
     - State writes are autocommit now, so they join the transaction only inside `transaction()`.
     - Backfill `jobs.finalize_state='done'` for finalized jobs before deleting the `library_job_finalized:%` rows. Otherwise those finalizers run again.

2. **One migration runner.**
   - **Now:** `db.py` has WP-C's `_migrate_columns` / `_COLUMN_BACKFILLS` (a double-checked `BEGIN IMMEDIATE`) and WP-E's `_migrate_want_sources`. The want-sources migration takes a backup to `<db>.pre-want-sources`, backfills legacy links, runs `_rekey_by_title` and `DROP COLUMN source`, and guards on SQLite ≥ 3.35. The merge glued the two into one transaction as a stopgap.
   - **Change:** make one ordered list of steps, each with a cheap "needed?" check and an apply. The runner:
     - takes no write lock when no step is needed;
     - otherwise takes `BEGIN IMMEDIATE`, re-checks, applies the steps in order, and commits once;
     - takes the backup before any destructive step.
   - **Tests:**
     - Opening a current DB succeeds while another connection holds `BEGIN IMMEDIATE`.
     - A base-era DB runs every step exactly once, and reopening it is a no-op.
     - `os._exit` inside each step, followed by a reopen, ends in the same state as a clean run.

3. **`proc_registry` owns process groups and timeouts.**
   - **Now:** `ytmusic._run_ytdlp` (about `huntarr/ytmusic.py:512`) does its own session spawn, `killpg` on timeout or interrupt, and unregister-in-finally. It also passes `preexec_fn=_die_with_parent_hook()` (PDEATHSIG) for downloads. `preexec_fn` can deadlock in a multi-threaded process.
   - **Change:**
     - Move spawn-in-new-session, group kill on timeout or `BaseException`, and always-unregister into `proc_registry`.
     - Migrate every `subprocess.` / `os.kill` / `killpg` site in `huntarr/`. `huntarr/helpers/` is exempt, because it runs inside the beets container.
     - Decide on PDEATHSIG with evidence. Is the pass/job process multi-threaded (heartbeat threads)? Then pick one: keep it only where provably single-threaded; exec through a tiny wrapper that sets PDEATHSIG; or drop it and rely on the group kill.
   - **Tests:**
     - On timeout, a grandchild doesn't survive.
     - On `KeyboardInterrupt` / `SystemExit`, the group dies and the child is unregistered.
     - A Linux-only live race test (`skipUnless` linux with `os.waitid`): the scheduler's PID-1 zombie reaper must not steal the yt-dlp probe's return code.

4. **D-18: `nd_playlists.lock` side file.**
   - **Now:** `huntarr/playlist_sync.py:192` uses `hold(state_dir / "nd_playlists.lock")`.
   - **Change:** replace it with `state.transaction()` (`BEGIN IMMEDIATE`) around the `get_meta`/`set_meta` it protects. Keep the existing race test, and make sure it fails if the transaction is removed.

5. **Central BUSY/LOCKED → 503.**
   - **Now:** only `huntarr/web/routes/recovery.py` (about line 118) classifies `sqlite3.OperationalError` itself.
   - **Change:** add a `db.is_busy(exc)` predicate. The router maps BUSY/LOCKED to 503 with `Retry-After` for every route. Then delete the per-route handling and its `sqlite3` import. Test it through the router.

6. **Linux verification.**
   - CI runs Linux, but the audit was run on macOS. The 1 skipped test, and the Linux-only paths (mountinfo, PDEATHSIG, the reaper), need a run on Linux.
   - Build the Docker image (`python:3.12-alpine`). Run it as `PUID`/`PGID` and check the HEALTHCHECK. Run the full suite inside a Linux container.
   - Confirm the declared-dependencies test passes there (the `urllib3>=2.0` declaration).

## P2: architecture and duplication

7. **One HTTP client and one redaction.**
   - `huntarr/http_client.py:204` re-reads `HUNTARR_APP_NAME` from the env; take it from `cfg.app_name` only.
   - `huntarr/spotify.py:292` re-reads `SPOTIFY_PROXY` from the env; take it from cfg.
   - `huntarr/pipeline.py:422` hand-strips query strings with a regex. Use `http_client`'s central redaction.
   - `ytmusic._redact_proxy` (about line 433) is another redaction rule. Fold it into the central one, or justify it.
   - **G5:** add one redacting `logging.Filter`, attached to huntarr's handlers in `_setup_logging`. A filter on the `"urllib3"` logger doesn't see child-logger records. It redacts the message and args of every record. Lines that carry URLs:
     - `urllib3.connection` "Failed to parse headers (url=…)"
     - `urllib3.connectionpool` "Retrying … "
     - `urllib3.poolmanager` "Redirecting … "
   - Test with real records that have Subsonic `t`/`s` params and userinfo in the URL.
   - **Reported traps (check first):**
     - The container's PID 1 (the scheduler, which also hosts the web UI) may never call `_setup_logging`, so attach the filter where PID 1 sets up logging too.
     - urllib3 logs relative URLs (`/rest/search3?u=…&t=…`), which `http_client._redact_text` may not match.
     - Some HTTP clients may not pass `cfg` yet, so removing the env read could drop a custom User-Agent.

8. **One `&` / `and` / `+` fold.**
   - `matching._key` (used by `artist_matches` / `credit_match`) and `domain.identity_name` / `norm_artist` / `norm_album` each fold these their own way.
   - Make one Layer-0 helper in `domain.py` and use it in both.
   - Stored want keys were rekeyed through `identity_name`, so **don't change `identity_name`'s output**. Have `matching` reuse the domain helper. If that turns out impossible, stop and plan a data migration.
   - Pin it first with a table test over these names:
     - "Hall & Oates", "Simon and Garfunkel", "Earth, Wind & Fire"
     - "Rock & Roll" / "Rock and Roll", "Florence + the Machine"
     - "AC/DC", "Guns N' Roses", "Beyoncé", "Sigur Rós"
     - names with a real "and" in them: "Band of Horses", "Andrew Bird", "Sandra"
   - Matcher regression tests must not get worse.
   - **Traps:**
     - `norm_artist` feeds `manual_key`, so its output is a stored key too. Changing it needs a rekey migration.
     - `matching` reads the haystack through `domain.normalize`, which drops `&`. If a name folds `&` to the word "and", "Hall & Oates" stops matching a "Hall & Oates - Album" folder. Fold the name and the haystack the same way.
     - Ownership (`BeetsLibrary`, keyed by `norm_artist`) still tells "Florence + the Machine" from "Florence and the Machine", and "R.E.M." from "REM".

9. **Config-access sweep.**
   - There are 24 `getattr(cfg, "<field>", default)` reads of real `HuntarrConfig` fields, for example `huntarr/libops.py:73` (`storage_fstype`) and `:486` (`beets_container`). Each default duplicates the dataclass default. Replace them with plain attribute reads.
   - **D-11:** in `huntarr/mb.py`, `mb_get` (`cfg` optional), `rg_track_count`, `search` and `artist_release_groups` should take a required `cfg`.
     - About 12 callers: `pipeline.py`, `web/common.py`, `web/routes/{discover,wants,artists}.py`.
     - Delete the `from_env` fallback in `mb._limiter` / `_session`.
     - `PoliteClient` gets an injected limiter.
     - Add a test that production callers pass `cfg`.
   - **G-12:** in `huntarr/blocklist.py`, every public function takes `cfg: Any = None`. Make `cfg` required, delete `_settings`, and resolve the path once in `snapshot()`. Do the same for `repos/wants.upsert_want`.
   - Add one `make_cfg(**overrides)` test factory to replace the `SimpleNamespace` fakes.

10. **Done on `fix/review-defects`.** The default roots are gone. A path option with no roots is refused, and the roots come from `beetcmd.allowed_roots(cfg)`. The library routes build no path options. Making `allowed_roots` required, as first planned, would have broken those routes' calls.

11. **`huntarr/recovery.py:75`** calls `storage.probe(cfg.music_root)` without `mountinfo=cfg.mountinfo`.
    - Pass it, or prove the branch is dead and delete it.
    - Test that it uses the configured mount table.

12. **Library cache invalidated twice (NIT-2).**
    - Both `job_finalizers._library_job` and `libops._invalidate_library()` invalidate. Keep only the finalizer's call; first check that libops' finish functions have no other caller.
    - Fix the stale libops docstring, which says "Wired into Jobs from Layer 5 composition roots". The registry is L4 `job_finalizers`, and finalizers are retried, so they must be idempotent.
    - Test: one invalidation per finished job.

13. **Finish splitting `auth.py` (A-38).** It is 765 lines and mixes concerns.
    - Move the cookie helpers (`SESSION_COOKIE`, the legacy cookie name, `parse_cookies`, `session_token`, `session_cookie`, `clear_cookie`) to `huntarr/web/cookies.py` (L5). Make `parse_cookies` private (G6).
    - Remove the `Auth.audit` pass-through, which `Auth` never uses itself. Build `AuditLog` beside `Auth` at the composition point; there are about 24 call sites.
    - Make the refusal tally owned state:
      - Today `audit._refusals` is module-global, and tests clear it through privates.
      - `_Server` should own it and pass it to `note_refusal` / `record`.
      - Do the same for `throttle._fails`.
    - Move the password primitives to `huntarr/passwords.py` (L1): `_scrypt`, `hash_password`, `needs_rehash`, `_rehashed`, `verify_password`, `_dummy_hash`, `check_password_policy`, `_verify_attempt`.
    - Move `Perm` to `web/router.py`.
    - Prune exports:
      - Names with no outside users go private or leave `__all__`: `HASH_CONCURRENCY`, `MIN_PASSWORD`, `SESSION_TTL*`, `check_username`.
      - Test-only names (`FAIL_DELAY`, `HASH_WAIT_S`) shouldn't be exported for tests.
    - Update `LAYER_MAP`.

14. **Spotify alias keys.**
    - `huntarr/web/routes/core.py:356` (`settings.spotify.connected`) and `huntarr/spsync.py:723` (`overview.connected`) duplicate `sync_ready`.
    - Grep the JS for readers. Then switch them to `sync_ready` and delete the aliases.
    - `tests/test_spotify_oauth_only_contract.py` switches to `sync_ready`.
    - Keep YouTube's and Navidrome's own `configured`/`connected` keys; those are not aliases.

15. **Route return contract.** A route returns a `Response`. Check whether the server/router still handles a dict or `None` route return. It was 0 of 389 routes at audit time; if that handling is still there, delete it.

16. **Small leftovers.**
    - `huntarr/web/routes/wants.py` (about line 49) derives the release group with `domain.extract_rgid_from_key`; use `Want.rgid`.
    - The `smart_merge` re-run path (`web/routes/beets.py:95` → `beetsops.smart_merge`) was flagged as calling `scripts/run` without a directory. Reproduce it first, then fix it.

17. **Lint gate.**
    - Add `[tool.ruff]` to `pyproject.toml` (E, F, W, I, B, SIM, UP, RUF; ignore E501), and fix every finding. There were about 145.
    - Add a CI lint job with ruff pinned.
    - mypy must show nothing new; about 53-66 errors are pre-existing.

## P3: front end (WP-F round-3 review, all minor)

The UI lives in `huntarr/web/static/`. JS tests live in `tests/js/`.

- **R3-1:** the open-status listener (`app.js`, about line 663) redraws the whole view, which closes an open drawer or `confirm()` and leaves a dead Back press. Guard it with `!topOverlay()`.
  - Test: with a drawer open, `open_statuses` arrives and the drawer stays put. After close, the view redraws.
- **R3-3:** the idle badge doesn't show in the artist and playlist views.
  - Backend: add `active` to both SELECTs in `WantsRepo.wants_status_map` (`huntarr/repos/wants.py:749`), using the same expression as `_api_row`.
  - Frontend: render `idleBadge(w)` in `wantBadge` (`views/_want_drawer.js`).
- **R3-4:** six overlay behaviours have no test.
  - Change the reload test fixture to `{ ovl: 1e6, ovlPage: 0.5 }`.
  - Add tests for these:
    - navigate after a retired sheet's step-over;
    - navigate after retiring under a pending Back;
    - second teardown of a retired sheet keeps focus;
    - no focus hand-back to a retired sheet;
    - the palette's double-pick guard.
- **R3-5:** some behaviours have no test:
  - the idle badge when `active` is missing;
  - Drop closing when nothing was dropped;
  - Pause offered on a paused program;
  - Clear on a paused program with nothing open.

  Also, the paused-program test fixture should be `{ wanted: 4 }` (a paused program keeps its open wants).
- **R3-6:** missing fields should fail closed.
  - `idleBadge` only when `w.active === false`.
  - YouTube Music only when `w.lossless_only === false`, at both sites. **Trap:** `wants_status_map` doesn't send `lossless_only` (R3-3 adds only `active`). Add it to both SELECTs first, or the artist and playlist drawers lose their YouTube Music buttons.
  - The queue shouldn't fetch while `openStatuses()` is null: show "waiting for status…".
- **R3-7:** use one `requestable(w)` predicate, `!w || isOpen(w.status) === false`, at the 7 request/Hunt sites (`_want_drawer.js`, `spotify.js`).
- **R3-8:** use one "this job applies" check, `res.job.mode === "apply"`, shared by `startLibraryJob` and `confirmBeetsRun`.
- **R3-9:** `passToast`'s failed branch says "Saved…" even when nothing was saved. Keep the action's own outcome, then add "No pass could be queued — see the logs".
- **R3-10:** navigating from inside a sheet leaves a dead Back press. Write one overlay helper that closes all pushed sheets through history and then navigates. Use it in `navigate()`, links inside sheets, the palette and the menu.
- **R3-11:** `app.js` (680 lines) is gathering domain policy. Move `store` and the open-status helpers into `core/status.js`, and move `passToast` out, so `app.js` is just the router and shell.
- **Contract test:** add one test that checks the JS reads only fields the API sends. Cover:
  - `active`, `lossless_only`, `open_statuses`, `dropped`
  - `gapfill_paused` / `upgrade_paused`
  - `pass_request`, `sync_ready` / `api_ready` / `creds_saved`

## Known limitations (documented, not bugs to fix now)

- A crash between a grab being claimed and being recorded leaves a short window. Reconcile releases the unsent claim after a threshold that grows with `HUNTARR_PASS_DEADLINE`. A fast failure that is cleared early is released unsent.
- ALAC in `.m4a` isn't detected as lossless from the file extension.
- Upgrade rows (DATA-6): on the old code, a finalizer that raised was still stamped finalized. Those rows migrate to `done`, so wants they parked stay `skipped`; there's no marker to detect them.
- The beets container's own `maintenance.sh` cron, the watcher and imports don't take the `library:mutate` lock. Covering them needs a shared `flock` in the beets config dir.
- Credit matching misses transliterations and short forms, which would need MusicBrainz ids or aliases. The slskd/Prowlarr path matcher trades precision for recall.
- The schema upgrade is one-way (the backup is `<db>.pre-want-sources`) and needs SQLite ≥ 3.35.

## Roadmap (larger refactors, not started)

- `WantsRepo` (`huntarr/repos/wants.py`, 933 lines): split it by concern.
- Remove the `HuntarrState.__getattr__` facade: callers should use the repos directly.
