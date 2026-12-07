/* Recently landed and the want drawer render library cover art (with CAA
   fallback) and imported metadata even for Spotify-keyed wants. */
import { test, before, afterEach } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, STATUS } from "./support/browser.mjs";
import { FakeEvent } from "./support/dom.mjs";

const RGID = "637e500f-be0e-443a-b4d1-f2ded87f8784";
const WANT_ROW = {
  id: 77,
  status: "done",
  active: true,
  lossless_only: false,
  artist: "Malaa",
  album: "How it is",
  year: 2022,
  source: "playlist:Pt 6 club house",
  track_count: 1,
  attempts: 1,
  search_misses: 6,
  upd: "2026-12-06 16:15:00",
  note: "beets album 48393 (1 items)",
  grabbed_username: "ytmusic",
  priority: 0,
  spotify_album_id: "2DjP7cXRnwyry7ji5iVYcc",
  created_ts: 1700000000,
  updated_ts: 1700001000,
  album_id: 48393,
  has_art: false,
  rgid: RGID,
  formats: "AAC",
  lossless: 0,
  lossless_share: 0,
  tracks: 1,
  max_bitrate: 256005,
  max_bitdepth: 16,
};

let b;
before(async () => {
  b = await bootApp({
    hash: "#/dashboard",
    routes: {
      "/api/status": () => STATUS,
      "/api/pulse": () => ({
        counts: { done: 1 },
        sources: {},
        passes: [],
        events: [],
        recent_done: [WANT_ROW],
        library: null,
        jobs: [],
        apply: true,
        interval: 900,
      }),
      "/api/transfers": () => ({ grabbed: [] }),
      "/api/services": () => ({ available: false, services: [] }),
      "/api/want": () => ({
        want: WANT_ROW,
        attempts: [],
        events: [],
        owned: {
          owned: true,
          have: 1,
          expected: 1,
          album_id: 48393,
          has_art: false,
          rgid: RGID,
          formats: "AAC",
          lossless: 0,
          lossless_share: 0,
          tracks: 1,
          max_bitrate: 256005,
          max_bitdepth: 16,
          label: "Illegal Music Ltd.",
          genre: "House",
          year: 2022,
          albumtype: "single",
          mb_albumid: "79f3b881-1f4c-4b1b-8817-365d794b21d7",
        },
      }),
    },
  });
});

afterEach(() => b.overlay.closeAllOverlays());

test("Recently landed shows library cover art (with CAA fallback) and quality badge for Spotify wants", async () => {
  await until(() => b.$("#view .list .item img"), "Recently landed cover did not render");
  const item = b.$("#view .list .item");
  const img = item.querySelector("img");
  assert.ok(img, "expected an <img> inside Recently landed");
  assert.equal(img.getAttribute("src"), "/api/library/album_art?id=48393");
  assert.ok(item.querySelectorAll(".badge").some((el) => el.textContent === "aac"));

  // If library art fails to load, cover() falls back once to Cover Art Archive.
  img.dispatchEvent(new FakeEvent("error"));
  assert.equal(img.getAttribute("src"), `/api/art/${RGID}`);
  assert.ok(img.parentNode, "img should stay mounted while loading fallbackSrc");

  // If the fallback also fails, img removes itself to reveal the placeholder.
  img.dispatchEvent(new FakeEvent("error"));
  assert.equal(img.parentNode, null);
});

test("Want drawer shows library cover art and imported metadata summary", async () => {
  await until(() => b.$("#view .list .item"), "Recently landed item missing");
  b.$("#view .list .item").click();
  await until(() => b.$(".drawer .cover img"), "Want drawer cover did not render");
  await tick();

  const img = b.$(".drawer .cover img");
  assert.equal(img.getAttribute("src"), "/api/library/album_art?id=48393");

  const drawerEl = b.$(".drawer .drawer-body");
  const body = drawerEl.textContent;
  assert.match(body, /owned 1\/1/);
  assert.ok(drawerEl.querySelectorAll(".badge").some((el) => el.textContent === "aac"));
  assert.match(body, /256 kbps/);
  assert.match(body, /House/);
  assert.match(body, /Illegal Music Ltd\./);
  assert.match(body, /MusicBrainz tagged/);
});
