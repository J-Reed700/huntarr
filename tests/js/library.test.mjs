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
