/* Spotify view (views/spotify.js): a playlist's track list. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until } from "./support/browser.mjs";

const TRACK = { title: "Song", album: "Album", artist: "Artist", year: 2001, duration_s: 200, owned: 0, have: 0, want: null, album_id: "al1" };
let b;
before(async () => {
  b = await bootApp({ hash: "#/spotify?tab=playlists&id=pl1", routes: {
    "/api/spotify/overview": () => ({ connected: true, counts: {}, playlists: { total: 1, hunting: 0, mirroring: 0 }, wants_from_spotify: {}, job: null }),
    "/api/spotify/playlist_tracks": () => ({ name: "Road trip", track_count: 1, state: "ok", synced_ts: 0, hunt: 0, mirror: 0,
      summary: { tracks: 1, owned: 0, albums: 1, albums_owned: 0, albums_wanted: 0 }, tracks: [TRACK], albums: [] }),
    "/api/spotify/request": () => ({ added: 1, skipped_owned: 0 }),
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
