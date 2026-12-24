/* Library Studio UI + Interactive Album Re-Matcher tests. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until } from "./support/browser.mjs";

const STUDIO_HEALTH = {
  supported: true,
  score: 84,
  pillars: { identity: 88, dedup: 79, taxonomy: 82, enrichment: 86 },
  totals: { albums: 13066, tracks: 87849, artists: 3909 },
  identity: { missing_mb_album: 167, missing_mb_rg: 170, missing_mb_artist: 129, missing_mb_track: 18783, missing_fingerprint: 500 },
  metadata: { missing_year: 16, missing_original_year: 799, missing_label: 791, missing_track_num: 594, null_format: 220, whitespace_albums: 3, whitespace_tracks: 257, blank_titles: 12 },
  dedup: { duplicate_rg_groups: 253, duplicate_rg_albums: 528, duplicate_name_groups: 106, same_album_track_dups: 300, mixed_quality_albums: 1247, incomplete_albums: 3171 },
  taxonomy: { distinct_genres: 1369, blank_genre_albums: 1107, blank_genre_tracks: 37016, propagatable_genre_tracks: 14000, junk_genre_albums: 365, genre_case_dupes: 40, artist_case_dupes: 7, collab_artists: 808 },
  organize: { split_folder_albums: 9, relocated_files: 12, zero_year_folders: 16, blank_title_files: 5 },
  enrichment: { missing_art: 882, missing_rg_album: 6941, missing_rg_track: 325, missing_bpm: 4400, missing_lyrics: 62751 },
};

let b;
let drawers;

before(async () => {
  b = await bootApp({
    hash: "#/library?tab=studio",
    routes: {
      "/api/studio/health": () => STUDIO_HEALTH,
      "/api/studio/editions": () => ({
        total: 1,
        offset: 0,
        limit: 30,
        groups: [
          {
            rgid: "11111111-2222-3333-4444-555555555555",
            artist: "Pink Floyd",
            album: "The Dark Side of the Moon",
            count: 2,
            suggest_keep: 101,
            editions: [
              { id: 101, artist: "Pink Floyd", album: "The Dark Side of the Moon", year: 1973, has_art: true, tracks: 10, tracktotal: 10, lossless_share: 1, formats: "FLAC", max_bitdepth: 24, dir: "/merged/Music/Pink Floyd/DSOTM (1973)" },
              { id: 102, artist: "Pink Floyd", album: "Dark Side of the Moon", year: 2011, has_art: false, tracks: 9, tracktotal: 10, lossless_share: 0, formats: "MP3", max_bitdepth: 0, dir: "/merged/Music/Pink Floyd/DSOTM (2011)" },
            ],
          },
        ],
      }),
      "/api/library/album": () => ({
        id: 5,
        artist: "Cattle Decapitation",
        album: "Human Jerky- Remastered",
        year: 2020,
        albumtype: "album",
        genre: "Deathgrind",
        tracks: 1,
        tracktotal: 1,
        length: 66,
        formats: "FLAC",
        lossless_share: 1,
        has_art: false,
        mb_albumid: "",
        dirs: ["/merged/Music/Cattle Decapitation/Human Jerky"],
        items: [
          { id: 50, disc: 1, track: 1, title: "Cloned for Carrion", artist: "Cattle Decapitation", format: "FLAC", kbps: 900, length: 66, lossless: 1, exists: true, mb_trackid: "" },
        ],
        jobs: [],
        wants: {},
      }),
      "/api/studio/rematch/preview": () => ({
        ok: true,
        album_id: 5,
        current: { albumartist: "Cattle Decapitation", album: "Human Jerky- Remastered", year: 2020, tracks: 1 },
        candidates: [
          {
            release_id: "11111111-2222-3333-4444-555555555555",
            rgid: "bbbb1111-2222-3333-4444-555555555555",
            title: "Human Jerky",
            artist: "Cattle Decapitation",
            year: 2020,
            country: "US",
            label: "Three One G",
            catalognum: "31G-10",
            track_count: 1,
            confidence: 0.96,
            art_url: "",
            album_diff: {
              before: { album: "Human Jerky- Remastered", mb_albumid: "" },
              after: { album: "Human Jerky", mb_albumid: "11111111-2222-3333-4444-555555555555" },
              changed_fields: ["album", "mb_albumid"],
            },
            tracks: [
              {
                item_id: 50,
                matched: true,
                before: { disc: 1, track: 1, title: "Cloned for Carrion", artist: "Cattle Decapitation", length: 66 },
                after: { disc: 1, track: 1, title: "Cloned for Carrion", artist: "Cattle Decapitation", mb_trackid: "cccc", length: 66 },
                length_delta_s: 0.0,
                changed_fields: ["mb_trackid"],
              },
            ],
            matched_tracks: 1,
            total_local_tracks: 1,
          },
        ],
      }),
    },
  });
  drawers = await b.import("_library_drawers.js");
});

test("Library Studio renders Health Score, diagnostic cards, and Editions Workbench", async () => {
  await until(
    () => b.$("#view").textContent.includes("84") && b.$("#view").textContent.includes("Duplicate Release Groups"),
    { what: "Studio Health score and cards render" },
  );
  assert.ok(b.$("#view").textContent.includes("167"));
  assert.ok(b.$("#view").textContent.includes("Folder & filename drift"));

  const edBtn = [...b.$$("#view .tabs button")].find((el) => el.textContent.includes("Editions"));
  assert.ok(edBtn, "Editions sub-tab button present");
  edBtn.click();

  await until(
    () => b.$("#view").textContent.includes("The Dark Side of the Moon") && b.$("#view").textContent.includes("keeper"),
    { what: "Editions workbench renders" },
  );
});

test("Album drawer Match & Fix opens interactive Re-Matcher with Before/After diff", async () => {
  drawers.openAlbum(5);
  await until(
    () => b.$("#drawer-host").textContent.includes("Match & Fix"),
    { what: "Album drawer Match & Fix button renders" },
  );
  const btn = [...b.$$("#drawer-host button")].find((el) => el.textContent.includes("Match & Fix"));
  assert.ok(btn);
  btn.click();

  await until(
    () => b.$("#drawer-host").textContent.includes("96% match") && b.$("#drawer-host").textContent.includes("Three One G"),
    { what: "Re-Matcher drawer shows scored candidate and diff" },
  );
  assert.ok(b.$("#drawer-host").textContent.includes("Apply match (96%)"));
});
