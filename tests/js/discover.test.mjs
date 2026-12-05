/* Discover view (views/discover.js): artist results/paging and the manual form. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick } from "./support/browser.mjs";

const PAGES = {
  0: { results: [{ id: "a1", name: "Air", extra: "Group, French duo, France" }], has_more: true, next_offset: 8 },
  8: { results: [{ id: "a2", name: "Air Supply", extra: "Group" }], has_more: false, next_offset: 9 },
};
let b;
before(async () => {
  b = await bootApp({ hash: "#/discover?kind=artist&q=air", routes: { "/api/search": (url) => PAGES[url.searchParams.get("offset") || "0"] } });
});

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
  await tick(500);                          // the debounced search-as-you-type path too
  assert.equal(field("Artist").value, "Boards of Canada", "UI-12: the debounced search remounted the manual form");
});
