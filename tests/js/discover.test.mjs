/* Discover view (views/discover.js): result rows, paging and the manual form. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick } from "./support/browser.mjs";
// Album and song pages exactly as /api/search returns them; a Python test
// (test_discover_search_paging) keeps this file in step with the route.
import SEARCH from "./support/search_pages.json" with { type: "json" };

const PAGES = {
  ...SEARCH,
  "artist@0": { results: [{ id: "a1", name: "Air", extra: "Group, French duo, France" }], has_more: true, next_offset: 8 },
  "artist@8": { results: [{ id: "a2", name: "Air Supply", extra: "Group" }], has_more: false, next_offset: 9 },
};
let b;
before(async () => {
  b = await bootApp({ hash: "#/discover?kind=artist&q=air", routes: {
    "/api/search": (url) => PAGES[`${url.searchParams.get("kind")}@${url.searchParams.get("offset") || "0"}`],
  } });
});
const rows = () => b.$$("#view .list .item");

test("UI-5: artist results render the backend's extra field and page by has_more/next_offset", async () => {
  await until(() => /Air/.test(b.$("#view .list")?.textContent || ""), { what: "artist results" });
  assert.match(b.$("#view").textContent, /French duo/, "UI-5: the artist subtitle must render the backend's `extra`");
  const more = b.button("Load more");
  assert.ok(more, "UI-5: has_more must offer the next page even when the page is shorter than 20");
  more.click();
  await until(() => b.calls("/api/search").length === 2, { what: "second page" });
  assert.equal(b.calls("/api/search")[1].url.searchParams.get("offset"), "8", "UI-5: the next page must start at next_offset");
  await until(() => /Air Supply/.test(b.$("#view").textContent), { what: "second page paint" });
  assert.equal(b.button("Load more"), null, "UI-5: no more pages once has_more is false");
});

test("R1-F2: song results show the song title the backend sends", async () => {
  await b.navigate("#/discover?kind=song&q=air", () => rows().length);
  assert.match(rows()[0].querySelector(".t").textContent, /^La femme d'argent · T1$/, "R1-F2: a song row must lead with its `song` field");
});

test("R1-F8: a song's album that already showed on an earlier page is not listed again", async () => {
  await b.navigate("#/discover?kind=song&q=air+songs", () => b.button("Load more"));
  b.button("Load more").click();
  await until(() => b.calls("/api/search").at(-1).url.searchParams.get("offset") === "2" && rows().length >= 3, { what: "second song page" });
  await tick(10);
  assert.deepEqual(rows().map((r) => r.querySelector(".t").textContent.split(" · ")[1]), ["T1", "T2", "T3"],
    "R1-F8: each release group must appear once across pages");
});

test("R1-F3: a page that filters down to no rows still offers the next page", async () => {
  await b.navigate("#/discover?kind=album&q=air", () => /No matches|No results/.test(b.$("#view").textContent));
  const more = b.button("Load more");
  assert.ok(more, "R1-F3: 'No results.' hid Load more while MusicBrainz has more");
  more.click();
  await until(() => rows().length === 2, { what: "R1-F3: the next album page" });
});

test("R2-6: adding a want words the pass as the server's pass_request says", async () => {
  let pass = "queued";
  b.route("/api/add", () => ({ added: true, pass_request: pass }));
  await b.navigate("#/discover?tab=manual&r26=1", () => b.$$("#view input").find((i) => i.placeholder === "Artist"));
  const field = (ph) => b.$$("#view input").find((i) => i.placeholder === ph);
  b.input(field("Artist"), "Air");
  b.input(field("Album"), "Talkie Walkie");
  const toasts = () => b.$$("#toasts .toast");
  const add = async () => {
    const n = toasts().length;
    b.button("Add want", b.$("#view")).click();
    return until(() => toasts().length > n && toasts().at(-1), { what: "the add toast" });
  };
  let t = await add();
  assert.equal(t.textContent, "Want added. A pass is queued", "R2-6: the server queued a pass, so say so");
  assert.ok(t.classList.contains("ok"));
  pass = "failed";
  t = await add();
  assert.equal(t.textContent, "Want added. No pass could be queued — see the logs", "R2-6: the pass request failed, so the toast must not promise one");
  assert.ok(t.classList.contains("warn"));
  pass = "not_needed";
  t = await add();
  assert.equal(t.textContent, "Want added", "R2-6: no pass was needed, so the toast says nothing about one");
  assert.ok(t.classList.contains("ok"));
  pass = "started";
  t = await add();
  assert.equal(t.textContent, "Want added", "R2-6: a pass the route ran itself is shown by its job drawer, so the toast adds nothing");
  assert.ok(t.classList.contains("ok"));
});

test("UI-12: searching from the manual tab keeps the manual form's typed fields", async () => {
  await b.navigate("#/discover?tab=manual", () => b.$$("#view input").find((i) => i.placeholder === "Artist"));
  const field = (ph) => b.$$("#view input").find((i) => i.placeholder === ph);
  b.input(field("Artist"), "Boards of Canada");
  b.input(field("Album"), "Geogaddi");
  const main = b.$$("#view input").find((i) => i.placeholder.startsWith("Album, artist, song"));
  b.input(main, "something else");
  b.key(main, "Enter");
  assert.equal(field("Artist").value, "Boards of Canada", "UI-12: the manual form was remounted and lost the typed artist");
  assert.equal(field("Album").value, "Geogaddi", "UI-12: the manual form was remounted and lost the typed album");
  b.input(main, "typed on");                // the debounced search-as-you-type path too
  await until(() => b.location.hash.includes("q=typed"), { what: "the debounced search (R1-F15)" });
  assert.equal(field("Artist").value, "Boards of Canada", "UI-12: the debounced search remounted the manual form");
});
