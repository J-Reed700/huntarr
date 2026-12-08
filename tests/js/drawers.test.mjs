/* Library drawers (views/_library_drawers.js) and drawer history handling. */
import { test, before, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, deferred, facetFetchesAround } from "./support/browser.mjs";

const TRACK = { title: "Roygbiv", artist: "Boards of Canada", album_id: 3, exists: true, length: 151 };
const ALBUM = { id: 3, artist: "Boards of Canada", album: "Music Has the Right to Children", year: 1998, tracks: 1, tracktotal: 1, lossless_share: 1, formats: "FLAC", length: 151, has_art: 0, dirs: ["/music/boc"], items: [], wants: {}, mb_albumid: "x" };
const PLAN = { empty: false, artists: ["Boards of Canada"], blocked: [], albums: [], albums_total: 0, tracks: 4, album_rows: 1, partial_albums: 0, est_bytes: 1, lossless: 0, console: true, preflight: { ok: true }, typed_confirm: false, open_wants: 0, followed: [], fingerprint: "fp" };
let b, drawers;
before(async () => {
  b = await bootApp({ hash: "#/jobs", routes: {
    "/api/jobs": () => ({ jobs: [] }), "/api/library/album": () => ALBUM,
    "/api/library/remove/plan": () => PLAN,
    "/api/library/remove": () => ({ ok: true, job: { id: "j9" }, side: {} }),
    "/api/library/modify": () => ({ ok: true, job: { id: "j7" } }),
    "/api/jobs/tail": (url) => ({ job: { id: url.searchParams.get("id"), title: "job", status: "running", argv: [] }, text: "", progress: {} }),
    "/api/library/job_result": () => ({ job: { status: "running" } }),
    "/api/library/genres": () => ({ genres: [], types: [] }),
  } });
  drawers = await b.import("_library_drawers.js");
});
beforeEach(async () => { b.overlay.closeAllOverlays(); await tick(5); });   // a failed test must not leak its drawer
const open = () => b.$$("#drawer-host .drawer");

test("UI-8: openTrack opens the drawer at once with a loading state", async () => {
  const d = deferred();
  b.route("/api/library/track", () => d.promise);
  drawers.openTrack(7);
  await tick();
  assert.equal(open().length, 1, "UI-8: the drawer must open before the track fetch resolves");
  assert.ok(open()[0].querySelector(".skel"), "UI-8: the drawer must show a loading skeleton");
  d.resolve(TRACK);
  await until(() => /Roygbiv/.test(open()[0]?.textContent || ""), { what: "track paint" });
});

test("UI-8: a track that loads after its drawer was torn down is not painted over the new view", async () => {
  const d = deferred();
  b.route("/api/library/track", () => d.promise);
  drawers.openTrack(8);
  await tick();
  const sheet = open()[0];
  b.overlay.closeAllOverlays();                   // a route change tears overlays down
  d.resolve(TRACK);
  await tick(10);
  assert.equal(open().length, 0, "UI-8: a late track response opened a drawer over the new view");
  // R1-F11: the drawer's alive() guard must stop the late response from building the dead sheet
  assert.ok(sheet.querySelector(".skel") && !/Roygbiv/.test(sheet.textContent), "R1-F11/UI-8: a late track response was painted into the torn-down drawer");
});

test("UI-7: replacing the track drawer with its album leaves no orphan history entry", async () => {
  b.route("/api/library/track", () => TRACK);
  const start = b.history.index;
  drawers.openTrack(9);
  const albumBtn = await until(() => b.button("Album", b.$("#drawer-host")), { what: "track drawer" });
  assert.equal(b.history.index, start + 1);
  albumBtn.click();
  await until(() => open().length === 1 && /Music Has the Right/.test(open()[0].textContent), { what: "album drawer" });
  await tick(5);
  assert.equal(b.history.index, start + 1, "UI-7: the dismissed track drawer left a dangling history entry");
  b.history.back();
  await until(() => open().length === 0, { what: "Back closes the album drawer" });
  assert.equal(b.history.index, start);
});

const modals = () => b.$$("#modal-host .modal");
async function removeFromAlbum() {
  drawers.openAlbum(3);
  (await until(() => b.button("Remove album…", b.$("#drawer-host")), { what: "album drawer" })).click();
  await until(() => /Tracks/.test(modals()[0]?.textContent || ""), { what: "removal plan" });
  b.button("Remove", modals()[0]).click();
}

test("R1-F4: Remove from the album drawer closes its modal, then shows the job over the album", async () => {
  b.route("/api/library/job_result", () => new Promise(() => {}));   // the job keeps running
  const start = b.history.index;
  await removeFromAlbum();
  await until(() => b.calls("/api/jobs/tail").length && !modals().length, { what: "job drawer, modal gone" });
  await tick(10);
  assert.deepEqual(open().map((d) => d.querySelector("h2").textContent.startsWith("Boards of Canada")), [true, false],
    "R1-F4: expected the album drawer with the job drawer on top");
  assert.equal(b.history.index - start, 2, "R1-F4: one history entry per open sheet, no dead Back press");
});

test("R1-F1: a removal still reports its outcome after the user closed its sheets", async () => {
  const result = deferred();
  b.route("/api/library/job_result", () => result.promise);
  const facets = await b.import("_filters.js");
  await facets.genreOptions();
  const fetched = b.calls("/api/library/genres").length;
  const start = b.history.index;
  await removeFromAlbum();
  await until(() => b.calls("/api/library/job_result").length, { what: "job wait" });
  while (b.history.index > start) { b.history.back(); await tick(5); }   // Back until every sheet is gone
  assert.equal(open().length + modals().length, 0);
  result.resolve({ job: { status: "done", exit_code: 0 }, result: { ok: true, moved: 12, albums_removed: 1 } });
  await until(() => /Removal finished · 12 files/.test(b.$("#toasts").textContent), { what: "R1-F1: the 'Removal finished' toast" });
  await facets.genreOptions();
  assert.equal(b.calls("/api/library/genres").length, fetched + 1, "R1-F1: the finished removal must invalidate the genre/type facet cache");
});

test("R2-1: a removal that finishes under the job drawer closes the album with no dead Back press", async () => {
  const result = deferred();
  b.route("/api/library/job_result", () => result.promise);
  const start = b.history.index;
  await removeFromAlbum();
  await until(() => open().length === 2 && !modals().length && b.calls("/api/library/job_result").length, { what: "job drawer over the album" });
  result.resolve({ job: { status: "done", exit_code: 0 }, result: { ok: true, moved: 4, albums_removed: 1 } });
  await until(() => open().length === 1, { what: "the album drawer closing under the job drawer" });
  assert.ok(open()[0].contains(b.document.activeElement), "R2-1: focus must stay in the job drawer");
  b.history.back();
  await until(() => !open().length, { what: "Back closes the job drawer" });
  await tick(10);
  assert.equal(b.history.index, start, "R2-1: the closed album drawer left its history entry behind, so the next Back does nothing");
});

test("R1-F16: waitForJob drops its cleanup from the scope once the job is done", async () => {
  b.route("/api/library/job_result", () => ({ job: { status: "done" }, result: { ok: true } }));
  const { waitForJob } = await b.import("_primitives.js");
  const live = new Set();
  const scope = { onCleanup: (fn) => { live.add(fn); return () => live.delete(fn); } };
  assert.ok(await waitForJob(scope, "j1"));
  assert.equal(live.size, 0, "R1-F16: a finished job's cancel stays registered on a long-lived scope");
});

async function modifyFromAlbum(label) {
  drawers.openAlbum(3);
  const edit = await until(() => b.button("Edit tags…", b.$("#drawer-host")), { what: "album drawer" });
  edit.focus(); edit.click();
  (await until(() => b.button(label, modals()[0]), { what: "modify modal" })).click();
}

test("R1-F4: Edit tags → Apply leaves the job drawer on top of the album, focused, with no dead Back press", async () => {
  b.route("/api/library/job_result", () => new Promise(() => {}));
  const start = b.history.index;
  await modifyFromAlbum("Apply");
  (await until(() => modals().length === 2 && b.button("Apply", modals()[1]), { what: "confirm" })).click();
  await until(() => open().length === 2 && !modals().length, { what: "R1-F4: job drawer over the album, modals gone" });
  await tick(10);
  assert.equal(open().length, 2, "R1-F4: the job drawer was torn down by the confirm's late Back");
  assert.ok(open()[1].contains(b.document.activeElement), "R1-F4: focus must be in the job drawer on top");
  assert.equal(b.history.index - start, 2, "R1-F4: one history entry per open sheet");
  b.history.back();
  await until(() => open().length === 1, { what: "Back closes the job drawer" });
  b.history.back();
  await until(() => open().length === 0, { what: "R1-F4: the next Back closes the album drawer" });
});

test("R2-3: an applied tag edit still invalidates the facet cache after the user closed its sheets, and skips `after`", async () => {
  const result = deferred();
  b.route("/api/library/job_result", () => result.promise);
  const facets = await b.import("_filters.js");
  await facets.genreOptions();
  const fetched = b.calls("/api/library/genres").length;
  const start = b.history.index;
  await modifyFromAlbum("Apply");
  (await until(() => modals().length === 2 && b.button("Apply", modals()[1]), { what: "confirm" })).click();
  await until(() => b.calls("/api/library/job_result").length && open().length === 2 && !modals().length, { what: "job wait, job drawer over the album" });
  while (b.history.index > start) { b.history.back(); await tick(5); }   // Back until every sheet is gone
  assert.equal(open().length + modals().length, 0);
  const albumLoads = b.calls("/api/library/album").length;
  result.resolve({ job: { status: "done", exit_code: 0 }, result: { ok: true } });
  await tick(20);
  await facets.genreOptions();
  assert.equal(b.calls("/api/library/genres").length, fetched + 1, "R2-3: the finished tag edit must invalidate the genre/type facet cache even with its sheets closed");
  assert.equal(b.calls("/api/library/album").length, albumLoads, "R2-3: `after` repainted the album drawer the user had closed");
});

test("R1-F4: Edit tags → Dry-run closes the modal, then shows the job over the album", async () => {
  const start = b.history.index;
  await modifyFromAlbum("Dry-run");
  await until(() => open().length === 2 && !modals().length, { what: "R1-F4: job drawer over the album, modal gone" });
  await tick(10);
  assert.equal(open().length, 2);
  assert.equal(b.history.index - start, 2, "R1-F4: one history entry per open sheet");
});

const DRY_RUN = { id: "dry1", title: "beet modify", status: "done", mode: "dry-run", kind: "beet", rerun: true, runner: "docker", argv: ["beet", "modify", "genre=Ambient", "album_id:3"],
  meta: { cmd: "modify" }, started_ts: 0, duration: 1, exit_code: 0, command: "beet modify genre=Ambient album_id:3" };

test("R2-5: Run for real from a dry-run beet job refreshes the facet cache once the real run is done", async () => {
  const result = deferred();
  b.route("/api/library/job_result", () => result.promise);
  b.route("/api/jobs/tail", (url) => {
    const id = url.searchParams.get("id");
    return { job: id === DRY_RUN.id ? DRY_RUN : { id, title: "job", status: "running", argv: [] }, text: "", progress: {} };
  });
  b.route("/api/beets/run", (url, body) => ({ ok: true, job: { id: "real1", mode: body.apply ? "apply" : "dry-run" } }));
  const facets = await b.import("_filters.js");
  await facets.genreOptions();
  const fetched = b.calls("/api/library/genres").length;
  const { openJob } = await b.import("_jobs_drawer.js");
  openJob(DRY_RUN.id);
  (await until(() => b.button("Run for real", b.$("#drawer-host")), { what: "the dry-run job drawer" })).click();
  await until(() => b.calls("/api/jobs/tail").some((c) => c.url.searchParams.get("id") === "real1"), { what: "the real run's job drawer" });
  assert.equal(b.calls("/api/beets/run").at(-1).body.apply, true);
  result.resolve({ job: { status: "done", exit_code: 0 }, result: null });
  await tick(20);
  await facets.genreOptions();
  assert.equal(b.calls("/api/library/genres").length, fetched + 1, "R2-5: an applied beet run must invalidate the genre/type facet cache once it is done");
});

const SCRIPT_DRY_RUN = { id: "sdry1", title: "Prune orphan rows", status: "done", mode: "dry-run", kind: "script", rerun: true, runner: "docker", argv: ["sh", "prune_orphan_rows.sh"],
  meta: { script: "prune_orphan_rows", date: null, limit: null }, started_ts: 0, duration: 1, exit_code: 0, command: "prune_orphan_rows.sh" };

test("R2-5: Run for real from a script's dry-run refreshes the facets once the real run is done", async () => {
  b.route("/api/jobs/tail", (url) => {
    const id = url.searchParams.get("id");
    return { job: id === SCRIPT_DRY_RUN.id ? SCRIPT_DRY_RUN : { id, title: "job", status: "running", argv: [] }, text: "", progress: {} };
  });
  b.route("/api/jobs/rerun", () => ({ ok: true, job: { id: "sreal1", mode: "apply" } }));
  const { openJob } = await b.import("_jobs_drawer.js");
  const n = await facetFetchesAround(b, async () => {
    openJob(SCRIPT_DRY_RUN.id);
    (await until(() => b.button("Run for real", b.$("#drawer-host")), { what: "the dry-run job drawer" })).click();
    await until(() => b.calls("/api/jobs/tail").some((c) => c.url.searchParams.get("id") === "sreal1"), { what: "the real run's job drawer" });
  });
  assert.deepEqual(b.calls("/api/jobs/rerun").at(-1).body, { id: SCRIPT_DRY_RUN.id, apply: true });
  assert.equal(n.after, n.during + 1, "R2-5: rows a script removes must leave the genre/type facets once it is done");
});

test("R2-5: a beets action from the album drawer refreshes the facet cache once its job is done", async () => {
  b.route("/api/library/beet", () => ({ ok: true, job: { id: "lg1", mode: "apply" } }));
  const since = b.requests.length;
  const n = await facetFetchesAround(b, async () => {
    drawers.openAlbum(3);
    (await until(() => b.button("Genre", b.$("#drawer-host")), { what: "the album drawer's beets actions" })).click();
    await until(() => b.calls("/api/library/beet", since).length, { what: "the beets action" });
  });
  assert.equal(b.calls("/api/library/beet").at(-1).body.action, "lastgenre");
  assert.equal(n.after, n.during + 1, "R2-5: a beets action from the album drawer must refresh the genre/type facets once its job is done");
});

test("R2-5: a beets action from the track drawer refreshes the facet cache once its job is done", async () => {
  b.route("/api/library/track", () => TRACK);
  b.route("/api/library/beet", () => ({ ok: true, job: { id: "fp1", mode: "apply" } }));
  const since = b.requests.length;
  const n = await facetFetchesAround(b, async () => {
    drawers.openTrack(7);
    (await until(() => b.button("Fingerprint", b.$("#drawer-host")), { what: "the track drawer's beets actions" })).click();
    await until(() => b.calls("/api/library/beet", since).length, { what: "the beets action" });
  });
  assert.equal(n.after, n.during + 1, "R2-5: a beets action from the track drawer must refresh the genre/type facets once its job is done");
});

test("an album whose wants are closed offers Complete and Upgrade again", async () => {
  b.route("/api/library/album", () => ({ ...ALBUM, tracks: 1, tracktotal: 3, lossless_share: 0.5,
    wants: { gapfill: { id: 1, status: "done" }, upgrade: { id: 2, status: "skipped" } } }));
  drawers.openAlbum(3);
  await until(() => /Music Has the Right/.test(open()[0]?.textContent || ""), { what: "album drawer" });
  const host = b.$("#drawer-host");
  assert.ok(b.button("Complete album (2 missing)", host), "a done gap-fill want hid Complete");
  assert.ok(b.button("Upgrade to lossless", host), "a skipped upgrade want hid Upgrade");
  b.route("/api/library/album", () => ALBUM);
});

test("waitForJob keeps polling through queued -> starting -> running until terminal status", async () => {
  const { waitForJob } = await b.import("_primitives.js");
  const states = ["queued", "starting", "running", "ok"];
  let idx = 0;
  b.route("/api/library/job_result", () => {
    const status = states[Math.min(idx++, states.length - 1)];
    return { job: { id: "jq1", status, queue_position: status === "queued" ? 1 : null, exit_code: status === "ok" ? 0 : null }, result: status === "ok" ? { ok: true } : null };
  });
  const live = new Set();
  const scope = { onCleanup: (fn) => { live.add(fn); return () => live.delete(fn); } };
  let res = null;
  waitForJob(scope, "jq1", { every: 5 }).then((r) => { res = r; });
  await until(() => res, { what: "waitForJob polling across queued/starting/running" });
  assert.equal(res.job.status, "ok", "waitForJob must not stop on queued or starting");
  assert.equal(idx, 4);
  assert.equal(live.size, 0);
});

test("removeDialog allows consecutive queued submissions and surfaces queued/cancelled toasts", async () => {
  let seq = 0;
  b.route("/api/library/remove", () => {
    seq += 1;
    return { ok: true, queued: true, job: { id: `qr${seq}`, status: "queued", queue_position: seq, mode: "apply" }, side: {} };
  });
  b.route("/api/jobs/tail", (url) => ({ job: { id: url.searchParams.get("id"), title: "Remove", status: "queued", queue_position: 1, queued_ts: 1_700_000_000, argv: [] }, text: "", progress: {} }));
  const waiters = [];
  b.route("/api/library/job_result", () => {
    const d = deferred();
    waiters.push(d);
    return d.promise;
  });

  await removeFromAlbum();
  await until(() => /Removal queued \(#1\)/.test(b.$("#toasts").textContent) && !modals().length, { what: "first queued removal toast" });
  b.overlay.closeAllOverlays();
  await tick(5);

  await removeFromAlbum();
  await until(() => /Removal queued \(#2\)/.test(b.$("#toasts").textContent) && !modals().length, { what: "second queued removal toast" });
  b.overlay.closeAllOverlays();
  await tick(5);

  waiters[0].resolve({ job: { status: "cancelled", exit_code: null }, result: null });
  await until(() => /Removal cancelled/.test(b.$("#toasts").textContent), { what: "cancelled removal toast" });
  waiters[1]?.resolve({ job: { status: "ok", exit_code: 0 }, result: { ok: true, moved: 1, albums_removed: 1 } });
  await tick(10);
});

test("undoRemoval announces queued status and openRemoval shows queued_ts when started_ts is 0", async () => {
  b.route("/api/library/removal/undo", () => ({ ok: true, queued: true, job: { id: "uq1", status: "queued", queue_position: 3, mode: "apply" } }));
  b.route("/api/library/job_result", () => new Promise(() => {}));
  const id = await drawers.undoRemoval("rem1");
  assert.equal(id, "uq1");
  await until(() => /Undo queued \(#3\)/.test(b.$("#toasts").textContent), { what: "queued undo toast" });

  b.route("/api/library/removal", () => ({
    id: "rem1", ts: 1_700_000_000, artists: ["Air"], tracks: 2, albums: 1, bytes: 100, extras: 0,
    requested_by: "me", reason: "", run_dir: "/q/rem1", errors: 0, undone_ts: 0,
    album_rows: [], items: [],
    jobs: [{ id: "uq1", title: "Undo removal", status: "cancelled", started_ts: 0, queued_ts: 1_700_000_050 }],
  }));
  drawers.openRemoval("rem1");
  const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes("Undo removal") && b.$("#drawer-host .drawer"), { what: "openRemoval drawer" });
  assert.ok(!drawer.textContent.includes("never"), "queued_ts fallback must replace 'never'");
  assert.ok(drawer.textContent.includes("queued "));
  b.overlay.closeAllOverlays();
  await tick(5);
});
