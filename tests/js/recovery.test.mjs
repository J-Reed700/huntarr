/* Recovery pane: cold background scan banner and automatic polling. */
import { test } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until } from "./support/browser.mjs";

test("cold recovery scan shows scanning banner and polls until results arrive", async () => {
  let calls = 0;
  const b = await bootApp({
    hash: "#/recovery",
    routes: {
      "/api/recovery": () => {
        calls += 1;
        if (calls === 1) {
          return {
            tracks: [],
            albums: [],
            total: 0,
            albums_total: 0,
            bytes: 0,
            library_items: 0,
            missing: 0,
            library_bytes: 0,
            scanned_ts: 0,
            trusted: true,
            untrusted_reason: "",
            music_root: "/music",
            formats: [],
            scanning: true,
          };
        }
        return {
          tracks: [
            {
              id: 7,
              album_id: 1,
              albumartist: "Artist A",
              artist: "Artist A",
              album: "Album A",
              title: "Lost Track",
              year: 2024,
              track: 1,
              disc: 1,
              format: "FLAC",
              length: 200,
              bytes: 10000000,
            },
          ],
          albums: [
            {
              key: "a1",
              album_id: 1,
              artist: "Artist A",
              album: "Album A",
              year: 2024,
              tracks: 1,
              album_track_total: 1,
              bytes: 10000000,
              item_ids: [7],
            },
          ],
          total: 1,
          albums_total: 1,
          bytes: 10000000,
          library_items: 10,
          missing: 1,
          library_bytes: 10000000,
          scanned_ts: 1700000000,
          trusted: true,
          untrusted_reason: "",
          music_root: "/music",
          formats: ["FLAC"],
          scanning: false,
        };
      },
    },
  });

  await until(
    () => b.$("#view").textContent.includes("Scanning library on disk"),
    { what: "initial scanning banner" },
  );
  assert.ok(
    !b.$("#view").textContent.includes("Every file in the library is present on disk"),
    "must not claim all files present while scanning",
  );

  await until(
    () => b.$("#view").textContent.includes("Lost Track"),
    { what: "polled scan results render", timeoutMs: 4000 },
  );
  assert.ok(calls >= 2);
});
