/* Library drawers (views/_library_drawers.js) and drawer history handling. */
import { test, before, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, deferred } from "./support/browser.mjs";

const TRACK = { title: "Roygbiv", artist: "Boards of Canada", album_id: 3, exists: true, length: 151 };
const ALBUM = { id: 3, artist: "Boards of Canada", album: "Music Has the Right to Children", year: 1998, tracks: 1, tracktotal: 1, lossless_share: 1, formats: "FLAC", length: 151, has_art: 0, dirs: ["/music/boc"], items: [], wants: {}, mb_albumid: "x" };
let b, drawers;
before(async () => {
  b = await bootApp({ hash: "#/jobs", routes: { "/api/jobs": () => ({ jobs: [] }), "/api/library/album": () => ALBUM } });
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
  b.overlay.closeAllOverlays();                   // a route change tears overlays down
  d.resolve(TRACK);
  await tick(10);
  assert.equal(open().length, 0, "UI-8: a late track response opened a drawer over the new view");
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
