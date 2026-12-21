/* Spotify view (views/spotify.js): a playlist's track list. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, STATUS } from "./support/browser.mjs";

const TRACK = { title: "Song", album: "Album", artist: "Artist", year: 2001, duration_s: 200, owned: 0, have: 0, want: null, album_id: "al1" };
let b, overview = { sync_ready: true, api_ready: true };
before(async () => {
  b = await bootApp({ hash: "#/spotify?tab=playlists&id=pl1", routes: {
    "/api/spotify/overview": () => ({ ...overview, counts: {}, playlists: { total: 1, hunting: 0, mirroring: 0 }, wants_from_spotify: {}, job: null }),
    "/api/spotify/playlist_tracks": () => ({ name: "Road trip", track_count: 1, state: "ok", synced_ts: 0, hunt: 0, mirror: 0,
      summary: { tracks: 1, owned: 0, albums: 1, albums_owned: 0, albums_wanted: 0 }, tracks: [TRACK], albums: [] }),
    "/api/spotify/request": () => ({ added: 1, skipped_owned: 0, pass_request: "queued" }),
  } });
});

test("R1-N1: a playlist opens to its track list", async () => {
  await until(() => b.calls("/api/spotify/playlist_tracks").length, { what: "the playlist load" });
  await until(() => b.button("Hunt album", b.$("#view")) || b.button("Retry", b.$("#view")), { what: "the playlist to paint" });
  assert.doesNotMatch(b.$("#view").textContent, /before initialization/, "R1-N1: the track list crashed while building its Tracks/Albums switch");
  assert.ok(b.$$("#view td").some((td) => td.textContent === "Song"), "R1-N1: the playlist's tracks are not listed");
});

test("R1-F7: hunting an album from a playlist reloads the playlist", async () => {
  const hunt = await until(() => b.button("Hunt album", b.$("#view")), { what: "the Hunt album button" });
  const loads = b.calls("/api/spotify/playlist_tracks").length;
  hunt.click();
  await until(() => b.calls("/api/spotify/request").length, { what: "the hunt request" });
  await until(() => b.calls("/api/spotify/playlist_tracks").length > loads, { what: "R1-F7: the playlist reloading after the hunt" });
  assert.doesNotMatch(b.$("#toasts").textContent, /not defined/, "R1-F7: the reload threw instead of running");
});

test("R2-6: hunting an album whose pass request failed says so instead of claiming the hunt", async () => {
  await b.navigate("#/spotify?tab=playlists&id=pl1&r26=1");
  const hunt = await until(() => b.button("Hunt album", b.$("#view")), { what: "the Hunt album button" });
  b.route("/api/spotify/request", () => ({ added: 1, skipped_owned: 0, pass_request: "failed" }));
  const toasts = () => b.$$("#toasts .toast"), n = toasts().length;
  hunt.click();
  const t = await until(() => toasts().length > n && toasts().at(-1), { what: "the hunt toast" });
  assert.equal(t.textContent, "Hunting the album. No pass could be queued — see the logs", "R2-6: the want was saved but no pass is coming");
  assert.ok(t.classList.contains("warn"));
});

test("X3: a playlist's hunt switch says its linked wants went back in the queue or idle, not resurrected or parked", async () => {
  b.route("/api/spotify/playlists", () => ({ playlists: [{ spotify_id: "pl2", name: "Gym", owner: "", track_count: 3, hunt: 0, mirror: 0, wants: {} }] }));
  await b.navigate("#/spotify?tab=playlists&x3=1");
  const hunt = await until(() => b.$("#view .toggle.warn"), { what: "the Gym hunt switch" });
  const toasts = () => b.$$("#toasts .toast");
  const flip = async (answer) => {
    b.route("/api/playlist_toggle", () => answer);
    const n = toasts().length;
    hunt.click();
    return (await until(() => toasts().length > n && toasts().at(-1), { what: "the hunt toast" })).textContent;
  };
  assert.equal(await flip({ added: 2, moved: 1, pass_request: "queued" }), "Hunt on: 2 new wants, 1 back in the queue. A pass is queued");
  assert.equal(await flip({ added: 0, moved: 3, pass_request: "not_needed" }), "Hunt off: 3 wants idle",
    "X3: hunt off leaves its wants open and idle; nothing is parked");
});

// The overview head: the status banner, if any, sits above the counts row.
async function headBanner(ov, tag) {
  overview = ov;
  const n = b.calls("/api/spotify/overview").length;
  await b.navigate(`#/spotify?tab=playlists&id=pl1&x7=${tag}`);
  const row = await until(() => b.calls("/api/spotify/overview").length > n && b.$$("#view .row.mb.small.muted").find((r) => /playlists ·/.test(r.textContent)), { what: "the overview head" });
  const first = row.parentNode.firstChild;
  return first === row ? null : first;
}

test("X7: the Spotify view asks for an sp_dc cookie until sync is ready, whatever app is linked", async () => {
  const bar = await headBanner({ sync_ready: false, api_ready: true }, "app");
  assert.match(bar?.textContent || "", /^Spotify sync needs an sp_dc cookie\. /, "X7: a linked developer app cannot sync; the banner must say what sync needs");
  assert.equal(await headBanner({ sync_ready: true, api_ready: true }, "ready"), null, "X7: sync_ready means there is nothing to set up");
});

// The row of a playlist's one track, whose album has `want`, drawn afresh.
async function trackRow(want, tag) {
  b.route("/api/spotify/playlist_tracks", () => ({ name: "Road trip", track_count: 1, state: "ok", synced_ts: 0, hunt: 0, mirror: 0,
    summary: { tracks: 1, owned: 0, albums: 1, albums_owned: 0, albums_wanted: 0 }, tracks: [{ ...TRACK, want }], albums: [] }));
  const n = b.calls("/api/spotify/playlist_tracks").length;
  await b.navigate(`#/spotify?tab=playlists&id=pl1&x4=${tag}`);
  return until(() => b.calls("/api/spotify/playlist_tracks").length > n && b.$$("#view tr").find((tr) => tr.querySelectorAll("td").some((td) => td.textContent === "Song")), { what: "the track row" });
}

test("X4: a track whose album the server counts as open is not offered to hunt again", async () => {
  assert.ok(!b.button("Hunt album", await trackRow({ id: 9, status: "exhausted" }, "open")), "X4: an exhausted want is open by the server's list, so its album is not hunted again");
  assert.ok(b.button("Hunt album", await trackRow({ id: 9, status: "done" }, "closed")), "a done want is not open, so its album can be hunted again");
});

test("X4: before status names the open statuses, no track is offered to hunt", async () => {
  const unknown = { ...STATUS, open_statuses: undefined };
  b.status.store.status = unknown;
  b.route("/api/status", () => unknown);
  try {
    assert.ok(!b.button("Hunt album", await trackRow(null, "unknown")), "X4: whether the album is wanted already is unknown, so Hunt is left out");
  } finally {
    b.status.store.status = STATUS;
    b.route("/api/status", () => STATUS);
  }
});

test("R3-3: a playlist's track whose want nothing hunts says it is idle", async () => {
  const idle = /idle — no hunting source/;
  assert.match((await trackRow({ id: 9, status: "wanted", active: false }, "idle")).textContent, idle, "R3-3: an idle want looked hunted");
  assert.doesNotMatch((await trackRow({ id: 9, status: "wanted", active: true }, "hunted")).textContent, idle);
  assert.doesNotMatch((await trackRow({ id: 9, status: "wanted" }, "unsent")).textContent, idle, "R3-6: a want whose activity is unknown is not called idle");
});

test("Sync all passes reset=true, shows completion toast, and refreshes playlists tab", async () => {
  let job = { status: "partial", scope: "all", gen: 1, updated_ts: 10, plan: ["playlist_tracks"], requests: 5, new_wants: 0 };
  let pls = [{ spotify_id: "pl1", name: "Old Mix", owner: "josh", track_count: 10, hunt: 0, mirror: 0, wants: {} }];
  let syncBody = null;
  b.route("/api/spotify/overview", () => ({
    sync_ready: true, api_ready: true, counts: { playlists: pls.length },
    playlists: { total: pls.length, hunting: 0, mirroring: 0 }, wants_from_spotify: {}, job,
  }));
  b.route("/api/spotify/playlists", () => ({ playlists: pls }));
  b.route("/api/spotify/sync", (_url, body) => {
    syncBody = body;
    job = { status: "running", scope: "all", gen: 2, updated_ts: 11, plan: ["playlists"], requests: 1, new_wants: 0 };
    return { status: "started", scope: "all" };
  });

  await b.navigate("#/spotify?tab=playlists&sync_refresh=1");
  await until(() => b.$$("#view .b").some((el) => el.textContent === "Old Mix"), { what: "initial playlists render" });

  const syncBtn = await until(() => b.button("⟳ Sync all", b.$("#top-actions")), { what: "Sync all button" });
  const toasts = () => b.$$("#toasts .toast");
  syncBtn.click();

  await until(() => syncBody !== null, { what: "POST /api/spotify/sync" });
  assert.equal(syncBody.scope, "all");
  assert.equal(syncBody.reset, true);
  await until(() => /Syncing /.test(b.$("#view").textContent), { what: "immediate Syncing banner" });

  const loadsBeforeFinish = b.calls("/api/spotify/playlists").length;
  pls = [
    ...pls,
    { spotify_id: "pl_new", name: "Fresh Folder Mix", owner: "josh", track_count: 15, hunt: 0, mirror: 0, wants: {} },
  ];
  job = { status: "done", scope: "all", gen: 2, updated_ts: 12, plan: [], requests: 6, new_wants: 4 };

  await until(() => b.$$("#view .b").some((el) => el.textContent === "Fresh Folder Mix"), { what: "auto-refreshed playlist row", ms: 8000 });
  assert.ok(b.calls("/api/spotify/playlists").length > loadsBeforeFinish);
  assert.ok(toasts().some((t) => /Sync complete · 4 new wants/.test(t.textContent)));
});

test("Partial sync banner shows progress and Continue button sends reset=false", async () => {
  let syncBody = null;
  let toggleCalled = false;
  let job = {
    status: "partial",
    scope: "all",
    gen: 10,
    updated_ts: 100,
    plan: ["playlist_tracks"],
    cursor: { done_ids: ["p1", "p2"] },
    requests: 80,
    new_wants: 3,
  };
  b.route("/api/spotify/overview", () => ({
    sync_ready: true,
    api_ready: true,
    counts: { playlists: 5 },
    playlists: { total: 5, hunting: 1, mirroring: 1 },
    wants_from_spotify: {},
    job,
  }));
  b.route("/api/spotify/playlists", () => ({
    playlists: [{ spotify_id: "pl_p", name: "Best of 2026", owner: "Shane Price", track_count: 0, tracks_state: "pending", hunt: 0, mirror: 0, wants: {} }],
  }));
  b.route("/api/spotify/sync", (_url, body) => {
    syncBody = body;
    job = { ...job, status: "running", gen: 11, updated_ts: 101 };
    return { status: "started", scope: body.scope };
  });
  b.route("/api/playlist_toggle", () => {
    toggleCalled = true;
    job = { status: "running", scope: "playlist", gen: 12, updated_ts: 102, plan: ["one_playlist"], requests: 0, new_wants: 0 };
    return { added: 0, moved: 0, pass_request: "not_needed", sync: "started", sync_started: true };
  });

  await b.navigate("#/spotify?tab=playlists&partial_banner=1");
  await until(() => /Sync paused \(budget reached\)\. 2\/5 playlists cached/.test(b.$("#view").textContent), { what: "partial sync banner" });
  const cont = await until(() => b.button("Continue", b.$("#view")), { what: "Continue button" });
  cont.click();

  await until(() => syncBody !== null, { what: "Continue sync request" });
  assert.equal(syncBody.scope, "all");
  assert.equal(syncBody.reset, false);

  // Toggling Hunt on a pending playlist with sync_started=true triggers immediate overview poll.
  const ovBefore = b.calls("/api/spotify/overview").length;
  const hunt = await until(() => b.$("#view .toggle.warn"), { what: "pending playlist hunt toggle" });
  hunt.click();
  await until(() => toggleCalled, { what: "playlist_toggle POST" });
  await until(() => b.calls("/api/spotify/overview").length > ovBefore, { what: "immediate overview poll on sync_started" });
});

test("Add playlist by URL refreshes list and tracks sync_started; Mirror toggle toasts; Artists shows total", async () => {
  let job = { status: "done", scope: "all", gen: 20, updated_ts: 200, plan: [], requests: 0, new_wants: 0 };
  let plList = [{ spotify_id: "pl_1", name: "Existing", owner: "me", track_count: 10, tracks_state: "ok", hunt: 0, mirror: 0, wants: {} }];
  b.route("/api/spotify/overview", () => ({
    sync_ready: true,
    api_ready: true,
    counts: { playlists: plList.length, artists: 450 },
    playlists: { total: plList.length, hunting: 0, mirroring: 0 },
    wants_from_spotify: {},
    job,
  }));
  b.route("/api/spotify/playlists", () => ({ playlists: plList }));
  b.route("/api/resolve_url", (_url, body) => {
    plList = [...plList, { spotify_id: "pl_url", name: "Added URL Playlist", owner: "me", track_count: 0, tracks_state: "pending", hunt: 0, mirror: 0, wants: {} }];
    job = { status: "running", scope: "playlist", gen: 21, updated_ts: 201, plan: ["one_playlist"], requests: 0, new_wants: 0 };
    return { ok: true, kind: "playlist", detail: `registered ${body.url}`, sync_started: true, pass_request: "not_needed" };
  });
  b.route("/api/playlist_toggle", () => ({ added: 0, moved: 0, pass_request: "not_needed", sync_started: false, mirror_started: true }));
  b.route("/api/spotify/artists", () => ({
    artists: [{ name: "Artist 1", genres: "electronic", library_albums: 2, music_scout_followed: false }],
    total: 450,
  }));

  await b.navigate("#/spotify?tab=playlists&url_mirror=1", () => /Existing/.test(b.$("#view").textContent));
  const ovBefore = b.calls("/api/spotify/overview").length;
  b.button("+ Add playlist by URL", b.$("#view")).click();
  const modal = await until(() => b.$("#modal-host .modal"), { what: "Add playlist modal" });
  b.input(modal.querySelector("input"), "https://open.spotify.com/playlist/pl_url");
  b.button("Add", modal).click();

  await until(() => b.calls("/api/resolve_url").length === 1, { what: "resolve_url call" });
  await until(() => /Added URL Playlist/.test(b.$("#view").textContent), { what: "playlists refreshed after resolve_url" });
  await until(() => b.calls("/api/spotify/overview").length > ovBefore && /Syncing/.test(b.$("#view").textContent), { what: "immediate Syncing head after sync_started" });

  // Mirror toggle feedback when mirror_started=true and !sync_started
  const mirrorBtn = b.$("#view .toggle.good");
  mirrorBtn.click();
  await until(() => /Mirroring to Navidrome…/.test(b.$("#toasts").textContent), { what: "mirror toast" });

  // Followed Artists shows "Showing X of Y" when total > artists.length
  const artistsTab = b.$$("#view .tabs button").find((t) => t.textContent.includes("Followed artists"));
  artistsTab.click();
  await until(() => /Showing 1 of 450/.test(b.$("#view").textContent), { what: "artists cap summary" });
});
