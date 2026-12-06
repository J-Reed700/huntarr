/* Library view (views/library.js): tab query ownership and the artist shelf. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, deferred } from "./support/browser.mjs";

let b;
before(async () => {
  b = await bootApp({
    hash: "#/library?tab=albums&filter=incomplete&sort=coverage",
    routes: {
      "/api/library/albums": () => ({ albums: [], total: 0 }),
      "/api/library/tracks": () => ({ tracks: [], total: 0 }),
      "/api/library/genres": () => ({ genres: [], types: [] }),
    },
  });
});

test("UI-2: switching library tabs drops the previous tab's filters from the URL and the query", async () => {
  await until(() => b.calls("/api/library/albums").length, { what: "albums load" });
  const since = b.requests.length;
  b.button("Tracks").click();
  await until(() => b.calls("/api/library/tracks", since).length, { what: "tracks load" });
  const q = b.app.route().q;
  assert.equal(q.tab, "tracks");
  assert.equal(q.filter, undefined, "UI-2: the albums tab's filter leaked into the tracks tab URL");
  assert.equal(q.sort, undefined, "UI-2: the albums tab's sort leaked into the tracks tab URL");
  const p = b.calls("/api/library/tracks", since).at(-1).url.searchParams;
  assert.equal(p.get("filter"), null, "UI-2: tracks were queried with the albums tab's filter");
  assert.equal(p.get("sort"), "added", "UI-2: tracks were queried with the albums tab's sort");
});

test("UI-2: a tab loads from the live URL, not the route captured at first render", async () => {
  const since = b.requests.length;
  b.button("Albums").click();
  await until(() => b.calls("/api/library/albums", since).length, { what: "albums reload" });
  const p = b.calls("/api/library/albums", since).at(-1).url.searchParams;
  assert.equal(p.get("filter"), null, "UI-2: albums reloaded with the stale captured filter=incomplete");
  assert.equal(b.app.route().q.filter, undefined);
});

test("UI-2: keys a tab does not own survive a tab switch", async () => {
  b.app.setQuery({ unrelated: "keep" });
  b.button("Tracks").click();
  await tick(5);
  assert.equal(b.app.route().q.unrelated, "keep");
  assert.equal(b.app.route().q.tab, "tracks");
});

const shelf = (tracks) => ({ albums: [], tracks, hours: 0, genres: [], followed: false, blocked: false, mbid: null });

test("UI-10: the artist shelf paints only its latest load when reloads overlap", async () => {
  const loads = [];
  const follow = deferred();
  b.route("/api/library/artist", () => { const d = deferred(); loads.push(d); return d.promise; });
  b.route("/api/canon", () => ({ canon: [], total: 0, note: "" }));
  b.route("/api/follow_by_name", () => follow.promise);
  b.route("/api/library/blocklist", () => ({ added: ["Air"], wants_parked: 0 }));
  await b.navigate("#/library/artist/Air");
  await until(() => loads.length === 1, { what: "shelf load 1" });
  loads[0].resolve(shelf(1));
  await until(() => b.button("Follow"), { what: "shelf paint" });
  b.button("Follow").click();                      // reload #3 fires when the follow call returns
  b.button("Block").click();
  const ok = await until(() => b.button("Block", b.$("#modal-host")), { what: "block confirm" });
  ok.click();                                      // reload #2
  await until(() => loads.length === 2, { what: "shelf load 2" });
  follow.resolve({ added: true, name: "Air" });
  await until(() => loads.length === 3, { what: "shelf load 3" });
  loads[2].resolve(shelf(3));
  await until(() => /· 3 tracks/.test(b.$("#view").textContent), { what: "load 3 paint" });
  loads[1].resolve(shelf(2));
  await tick(10);
  assert.match(b.$("#view").textContent, /· 3 tracks/, "UI-10: a stale shelf response overwrote the latest one");
});

test("UI-10: finishing a removal of 'Air' does not navigate away from the 'Airiel' shelf", async () => {
  const removeCall = deferred();
  b.route("/api/library/artist", (url) => shelf(url.searchParams.get("name") === "Air" ? 4 : 5));
  b.route("/api/library/remove/plan", () => ({ empty: false, artists: ["Air"], blocked: [], albums: [], albums_total: 0, tracks: 4, album_rows: 1, partial_albums: 0, est_bytes: 1, lossless: 0, console: true, preflight: { ok: true }, typed_confirm: false, open_wants: 0, followed: [], fingerprint: "fp" }));
  b.route("/api/library/remove", () => removeCall.promise);
  b.route("/api/library/job_result", () => ({ job: { status: "ok", exit_code: 0 }, result: { ok: true, moved: 4 } }));
  await b.navigate("#/library?tab=overview");
  await b.navigate("#/library/artist/Air", () => b.button("Remove artist…"));
  b.button("Remove artist…").click();
  const go = await until(() => b.button("Remove", b.$("#modal-host")), { what: "remove dialog" });
  await until(() => b.calls("/api/library/remove/plan").length, { what: "plan" });
  await tick(5);
  go.click();
  await until(() => b.calls("/api/library/remove").length, { what: "remove POST" });
  await b.navigate("#/library/artist/Airiel", () => /· 5 tracks/.test(b.$("#view").textContent));
  removeCall.resolve({ ok: true, job: { id: "j1" }, side: {} });
  await tick(30);
  assert.equal(decodeURIComponent(b.location.hash), "#/library/artist/Airiel", "UI-10: removing 'Air' navigated away from the 'Airiel' shelf");
});

// An old run summary still carries the blocked field that undo never acted on.
const REMOVAL = { id: "r1", ts: 1, artists: ["Air"], tracks: 4, albums: 1, bytes: 1, extras: 0, complete: true, errors: 0, blocked: ["Air"], run_dir: "/q/r1", requested_by: "me", jobs: [], album_rows: [], items: [] };

async function undoConfirmText(undo) {
  undo.click();
  const dlg = await until(() => b.$("#modal-host .modal"), { what: "the undo confirm" });
  const text = dlg.textContent;
  b.button("Close", dlg).click();
  await until(() => !b.$("#modal-host .modal"), { what: "the confirm to close" });
  return text;
}

test("X2: the removals list and its undo confirm say undo leaves the blocklist alone", async () => {
  b.route("/api/library/removals", () => ({ removals: [REMOVAL] }));
  await b.navigate("#/library?tab=removed", () => b.button("Undo", b.$("#view")));
  assert.doesNotMatch(b.$("#view tbody tr").textContent, /blocked/, "X2: the list flags the run as blocked from a field undo never acts on");
  const text = await undoConfirmText(b.button("Undo", b.$("#view")));
  assert.doesNotMatch(text, /unblock(s|ed)? Air/, "X2: the undo confirm promises an unblock that undo never does");
  assert.match(text, /blocklist is not changed/i, "X2: the undo confirm must say the blocklist is left as it is");
  assert.match(text, /Blocklist page/, "X2: the undo confirm must point at the Blocklist page");
});

test("X2: the removal drawer shows no blocked badge and its undo confirm leaves the blocklist alone", async () => {
  b.route("/api/library/removal", () => REMOVAL);
  const { openRemoval } = await b.import("_library_drawers.js");
  openRemoval("r1");
  const undo = await until(() => b.button("Undo removal"), { what: "the removal drawer" });
  assert.doesNotMatch(b.$(".drawer .drawer-body, .drawer").textContent, /blocked:/, "X2: the drawer shows a blocked badge from a field undo never acts on");
  const text = await undoConfirmText(undo);
  assert.doesNotMatch(text, /unblock(s|ed)? Air/, "X2: the undo confirm promises an unblock that undo never does");
  assert.match(text, /blocklist is not changed/i, "X2: the undo confirm must say the blocklist is left as it is");
  b.overlay.closeAllOverlays();
});

test("R2-6: a batch sent one request at a time words the pass by its worst answer", async () => {
  let failing = 0;
  b.route("/api/library/want", (_url, body) => ({ added: true, pass_request: body.album_id === failing ? "failed" : "queued" }));
  await b.navigate("#/library?tab=albums&r26=1", () => b.app.sel.label === "albums");
  const toasts = () => b.$$("#toasts .toast");
  const complete = async () => {
    b.app.sel.set(1, { id: 1 }, true);
    b.app.sel.set(2, { id: 2 }, true);
    const n = toasts().length;
    b.button("Complete", b.$("#selbar")).click();
    return until(() => toasts().length > n && toasts().at(-1), { what: "the batch toast" });
  };
  let t = await complete();
  assert.equal(t.textContent, "2 gap-fill wants. A pass is queued");
  failing = 2;
  t = await complete();
  assert.equal(t.textContent, "2 gap-fill wants. No pass could be queued — see the logs", "R2-6: one request of the batch could not queue its pass");
  assert.ok(t.classList.contains("warn"));
});

// Confirms an undo from `undo`, lets its job finish, and counts the genre/type
// facet fetches while it runs and after it is done.
async function facetFetchesAroundUndo(undo) {
  const result = deferred();
  b.route("/api/library/job_result", () => result.promise);
  b.route("/api/jobs/tail", (url) => ({ job: { id: url.searchParams.get("id"), title: "undo", status: "running", argv: [] }, text: "", progress: {} }));
  b.route("/api/library/removal/undo", () => ({ ok: true, job: { id: "u1", mode: "apply" } }));
  const facets = await b.import("_filters.js");
  await facets.genreOptions();
  const fetches = () => b.calls("/api/library/genres").length, since = b.requests.length;
  undo.click();
  b.button("Undo", await until(() => b.$("#modal-host .modal"), { what: "the undo confirm" })).click();
  await until(() => b.calls("/api/library/removal/undo", since).length, { what: "the undo" });
  await tick(10);
  await facets.genreOptions();                   // a view drawn while the undo runs
  const during = fetches();
  result.resolve({ job: { status: "done", exit_code: 0 }, result: null });
  await tick(20);
  await facets.genreOptions();
  b.overlay.closeAllOverlays();
  return { during, after: fetches() };
}

test("R2-5: undoing a removal from the removals list refreshes the facets once the undo is done", async () => {
  b.route("/api/library/removals", () => ({ removals: [REMOVAL] }));
  await b.navigate("#/library?tab=removed&r25=1", () => b.button("Undo", b.$("#view")));
  const n = await facetFetchesAroundUndo(b.button("Undo", b.$("#view")));
  assert.equal(n.after, n.during + 1, "R2-5: the restored albums must count in the genre/type facets once the undo is done");
});

test("R2-5: undoing a removal from its drawer refreshes the facets once the undo is done, not when it starts", async () => {
  b.route("/api/library/removal", () => REMOVAL);
  const { openRemoval } = await b.import("_library_drawers.js");
  openRemoval("r1");
  const n = await facetFetchesAroundUndo(await until(() => b.button("Undo removal"), { what: "the removal drawer" }));
  assert.equal(n.after, n.during + 1, "R2-5: facets read while the undo ran were kept after it, without the restored albums");
});

test("an artist's albums with closed wants offer Complete and Request again", async () => {
  const album = { id: 5, album: "Moon Safari", year: 1998, tracks: 2, tracktotal: 10, lossless_share: 1, formats: "FLAC", wants: { gapfill: { id: 1, status: "done" } } };
  b.route("/api/library/artist", () => ({ ...shelf(2), albums: [album] }));
  b.route("/api/canon", () => ({ canon: [{ rgid: "rg1", album: "Talkie Walkie", year: 2004, score: 0.9, owned: false, want: { id: 2, status: "skipped" } }], total: 1, owned: 0, note: "" }));
  await b.navigate("#/library?tab=overview");
  await b.navigate("#/library/artist/Air", () => /Talkie Walkie/.test(b.$("#view").textContent));
  assert.ok(b.button("Complete", b.$("#view")), "a done gap-fill want hid Complete");
  assert.ok(b.button("Request", b.$("#view")), "a skipped request hid Request");
});
