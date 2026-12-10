/* Want rows, the want drawer and the source picker against the want-sources
   shapes: `active` on want rows, status.open_statuses, what Clear does, and
   the grab route's 409s. */
import { test, before, afterEach } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, reply, deferred, STATUS } from "./support/browser.mjs";
import { FakeEvent } from "./support/dom.mjs";

const IDLE = "idle — no hunting source";
const GRABBED = "already grabbed from peerA — Retry to release it first";
const CHANGED = "want changed meanwhile — reload and try again";
const CANDIDATE = { username: "peerB", dir: "Music\\Air\\Album", dir_leaf: "Album", files: [{ filename: "01.flac", size: 1 }], size: 1, count: 1, lossless: true, bitrate: 0, slot: true, queue: 0, tried: false };

const want = (id, status, extra = {}) => ({
  id, status, active: true, lossless_only: false, artist: "Air", album: `Album ${id}`, source: "gapfill", track_count: 10, attempts: 0, search_misses: 0,
  upd: 0, note: "", grabbed_username: "", priority: 0, spotify_album_id: `gapfill:beets:${id}`, created_ts: 0, updated_ts: 0, ...extra,
});

let b, rows = [], status = STATUS;
before(async () => {
  b = await bootApp({ hash: "#/queue", routes: {
    "/api/status": () => status,
    "/api/wants": () => ({ wants: rows, total: rows.length, sources: ["gapfill"] }),
    "/api/transfers": () => ({ grabbed: [] }),
    "/api/want": (url) => {
      const w = rows.find((r) => r.id === +url.searchParams.get("id"));
      return w ? { want: w, attempts: [], events: [], owned: null } : reply(404, { error: "unknown want" });
    },
    "/api/candidates": () => ({ query: "Air Album", candidates: [CANDIDATE] }),
  } });
});
afterEach(() => {
  b.overlay.closeAllOverlays();
  if (status !== STATUS) setStatus(STATUS);   // a failed test must not leak its status
});

async function showQueue(list, tag, query = "status=wanted,grabbed,exhausted,done") {
  rows = list;
  const n = b.calls("/api/wants").length;
  await b.navigate(`#/queue?${query}&t=${tag}`, () => b.calls("/api/wants").length > n && b.$$("#view tbody tr").length === list.length);
}
const rowOf = (id) => b.$$("#view tbody tr").find((tr) => tr.textContent.includes(`Album ${id}`));
const buttonTitled = (root, title) => [...root.querySelectorAll("button")].find((x) => x.getAttribute("title") === title) || null;
// What the next status answer says, taken as the answer refreshStatus would store.
function setStatus(next) {
  status = next;
  b.status.store.status = next;
}
const toasts = () => b.$$("#toasts .toast");

test("X3: an open want no source is hunting says so, in its queue row and in its drawer", async () => {
  await showQueue([want(1, "wanted", { active: false }), want(2, "wanted"), want(3, "done", { active: false })], "x3");
  assert.ok(rowOf(1).textContent.includes(IDLE), "X3: an open want with active false must say no source is hunting it");
  assert.ok(!rowOf(2).textContent.includes(IDLE), "X3: an active want is being hunted");
  assert.ok(!rowOf(3).textContent.includes(IDLE), "X3: a done want is not hunted by design; idle says nothing about it");
  rowOf(1).click();
  const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes("Retry now") && b.$("#drawer-host .drawer"), { what: "the want drawer" });
  assert.ok(drawer.textContent.includes(IDLE), "X3: the want drawer must say it too");
});

test("X4: which statuses are open comes from status.open_statuses", async () => {
  await showQueue([want(4, "exhausted")], "x4a");
  assert.ok(buttonTitled(rowOf(4), "retry now"), "an exhausted want is open by the default list, so it can be retried");
  assert.ok(buttonTitled(rowOf(4), "drop"));
  const { requestBtn } = await b.import("_want_drawer.js");
  assert.equal(requestBtn({ want: { id: 4, status: "exhausted" } }).textContent, "Exhausted", "X4: an open exhausted want opens its drawer, not a request");
  setStatus({ ...STATUS, open_statuses: ["wanted", "grabbed"] });
  await showQueue([want(4, "exhausted")], "x4b");
  assert.ok(!buttonTitled(rowOf(4), "retry now"), "X4: the server no longer counts exhausted as open, so neither may the UI");
  assert.ok(!buttonTitled(rowOf(4), "drop"));
  assert.equal(requestBtn({ want: { id: 4, status: "exhausted" } }).textContent, "Request",
    "X4: a want the server no longer counts as open can be requested again");
});

test("X4: until status names the open statuses, actions that need the answer are left out, not guessed", async () => {
  setStatus({ ...STATUS, open_statuses: undefined });
  await showQueue([want(5, "wanted", { active: false })], "x4c");
  assert.ok(!buttonTitled(rowOf(5), "retry now"), "X4: no open list from the server, so no fallback list either");
  assert.ok(!buttonTitled(rowOf(5), "drop"));
  assert.ok(!rowOf(5).textContent.includes(IDLE), "X4: idle needs to know the want is open");
  const { requestBtn } = await b.import("_want_drawer.js");
  assert.ok(!requestBtn({ want: { id: 5, status: "wanted" } }), "X4: neither Request nor Queued can be said without the open list");
});

test("X4: a view drawn before status names the open statuses is drawn again once it does, and only then", async () => {
  setStatus({ ...STATUS, open_statuses: undefined });
  rows = [want(20, "wanted")];
  const n = b.calls("/api/wants").length;
  await b.navigate("#/queue?t=x4d", () => /waiting for status…/.test(b.$("#view").textContent));
  await tick(5);
  assert.equal(b.calls("/api/wants").length, n, "R3-6: the queue's default filter is the open list, so it waits for it instead of listing every status");
  setStatus(STATUS);
  b.status.store.emit();                            // the next status answer names them
  await tick(20);
  assert.ok(b.calls("/api/wants").length > n && buttonTitled(rowOf(20), "drop"), "X4: the queue drawn before the open statuses were known must be drawn again with them");
  assert.equal(b.calls("/api/wants").at(-1).url.searchParams.get("status"), "wanted,grabbed,exhausted", "X4: the queue's default filter is the server's open list");
  const host = b.$("#view .view-host");
  b.status.store.emit();
  await tick(10);
  assert.ok(b.$("#view .view-host") === host, "X4: a status answer naming the same open statuses must leave the view as drawn");
});

const PULSE = { counts: {}, jobs: [], passes: [], recent_done: [], events: [], interval: 60, sources: { gapfill: { wanted: 2, done: 1 }, upgrade: { done: 3 } } };

test("X4: an open-want count nobody knows yet says —, and a known zero says 0", async () => {
  b.route("/api/pulse", () => PULSE);
  const bar = (name) => b.$$("#view .bars .bar").find((x) => x.querySelector(".lbl").textContent === name)?.querySelector(".n").textContent;
  const sidePanel = () => b.$$("#side-status .row").find((r) => r.textContent.startsWith("Open wants"))?.textContent;
  const nextStatus = async (next) => {           // the next status answer, as the app polls it
    setStatus(next);
    const n = b.calls("/api/status").length;
    b.document.dispatchEvent(new FakeEvent("visibilitychange"));
    await until(() => b.calls("/api/status").length > n, { what: "the status poll" });
    await tick(5);
  };
  await nextStatus({ ...STATUS, open_statuses: undefined });
  await b.navigate("#/dashboard?x4=1", () => bar("gapfill"));
  assert.equal(bar("gapfill"), "—/3", "X4: without the open list a program's open count is unknown, not counted by hand");
  assert.equal(bar("upgrade"), "—/3");
  assert.equal(sidePanel(), "Open wants—", "X4: the side panel cannot count open wants without the open list either");
  await nextStatus(STATUS);
  await tick(20);
  assert.equal(bar("gapfill"), "2/3", "X4: once the open list is known the dashboard is drawn again with it");
  assert.equal(bar("upgrade"), "0/3", "X4: a program with nothing open has a known zero");
  assert.equal(sidePanel(), "Open wants0");
});

test("X5: clearing a source says what Clear now does", async () => {
  await showQueue([want(6, "wanted")], "x5", "status=wanted&source=gapfill");
  const clear = b.$$("#view button").find((x) => x.textContent.startsWith("Clear source"));
  clear.click();
  const dialog = await until(() => b.$("#modal-host .modal"), { what: "the Clear confirm" });
  assert.equal(dialog.querySelector("p.hint").textContent, "Clearing unlinks this source from all its wants: done albums stay done, and open wants no other source wants are skipped.",
    "X5: Clear unlinks the source; only open wants no other source wants are skipped");
  b.$$("#modal-host .modal input").forEach((i) => b.input(i, "gapfill"));
  b.route("/api/drop_source", () => ({ dropped: 2 }));
  const n = toasts().length;
  b.button("Clear", dialog).click();
  const t = await until(() => toasts().length > n && toasts().at(-1), { what: "the Clear toast" });
  assert.equal(t.textContent, "2 wants skipped");
  assert.deepEqual(b.calls("/api/drop_source").at(-1).body, { source: "gapfill" });
});

test("X5: a drop says how many wants it actually dropped", async () => {
  await showQueue([want(7, "wanted"), want(8, "wanted")], "x5d");
  b.route("/api/drop", () => ({ dropped: 1 }));
  b.app.sel.set(7, rows[0], true);
  b.app.sel.set(8, rows[1], true);
  b.button("Drop", b.$("#selbar")).click();
  const dialog = await until(() => b.$("#modal-host .modal"), { what: "the Drop confirm" });
  const n = toasts().length;
  b.button("Drop", dialog).click();
  const t = await until(() => toasts().length > n && toasts().at(-1), { what: "the Drop toast" });
  assert.equal(t.textContent, "1 dropped", "X5: dropped counts only the open wants the server actually dropped");
});

test("X5: a row whose drop dropped nothing stays, reloaded, instead of vanishing", async () => {
  await showQueue([want(9, "wanted")], "x5r");
  b.route("/api/drop", () => ({ dropped: 0 }));
  rows = [want(9, "done")];             // it finished before the drop landed
  const n = b.calls("/api/wants").length;
  buttonTitled(rowOf(9), "drop").click();
  await until(() => b.calls("/api/drop").length && (b.calls("/api/wants").length > n || !rowOf(9)), { what: "the drop to land" });
  await tick(10);
  assert.ok(rowOf(9), "X5: the server dropped nothing, so the row must not be removed");
});

test("R3-5: an open want that doesn't say whether it is hunted is not called idle", async () => {
  await showQueue([want(4, "wanted", { active: undefined })], "r35i");
  assert.ok(!rowOf(4).textContent.includes(IDLE), "R3-5: a queue row without active was called idle");
  rowOf(4).click();
  const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes("Retry now") && b.$("#drawer-host .drawer"), { what: "the want drawer" });
  assert.ok(!drawer.textContent.includes(IDLE), "R3-5: a want drawer without active was called idle");
});

test("R3-5: the want drawer's Drop closes it only when the want was dropped", async () => {
  await showQueue([want(10, "wanted")], "r35d");
  rowOf(10).click();
  const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes("Retry now") && b.$("#drawer-host .drawer"), { what: "the want drawer" });
  b.route("/api/drop", () => ({ dropped: 0 }));
  const loads = b.calls("/api/want").length;
  b.button("Drop", drawer).click();
  await until(() => b.calls("/api/want").length > loads && b.button("Drop", drawer), { what: "the drawer to reload" });
  assert.ok(drawer.isConnected, "R3-5: the server dropped nothing, so the drawer must stay open");
  b.route("/api/drop", () => ({ dropped: 1 }));
  b.button("Drop", drawer).click();
  await until(() => !drawer.isConnected, { what: "the drawer to close once the want is dropped" });
});

test("X9: YouTube Music is offered by the server's lossless_only, not by the source label", async () => {
  await showQueue([want(12, "wanted", { source: "upgrade" }), want(13, "wanted", { source: "request", lossless_only: true }), want(14, "wanted", { lossless_only: undefined })], "x9");
  assert.ok(buttonTitled(rowOf(12), "search YouTube Music"), "X9: an upgrade-labelled want the server lets take lossy audio offers YouTube Music");
  assert.ok(!buttonTitled(rowOf(13), "search YouTube Music"), "X9: a lossless-only want hides it, whatever its first link says");
  assert.ok(!buttonTitled(rowOf(14), "search YouTube Music"), "R3-6: a want that doesn't say it takes lossy audio is not offered YouTube Music");
  for (const [id, offered] of [[12, true], [13, false], [14, false]]) {
    rowOf(id).click();
    const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes(`Album ${id}`) && b.$("#drawer-host .drawer"), { what: `the drawer of want ${id}` });
    assert.equal(!!b.button("YouTube Music…", drawer), offered, `X9: the drawer of want ${id} must ${offered ? "offer" : "hide"} YouTube Music`);
    b.overlay.closeAllOverlays();
  }
});

test("X6: a grab refused because the want is already grabbed shows the server's words and offers Retry there", async () => {
  rows = [want(10, "grabbed", { grabbed_username: "peerA" })];
  b.route("/api/grab", () => reply(409, { error: GRABBED }));
  b.route("/api/retry", () => ({ retried: 1, pass_request: "queued" }));
  const { pickCandidates } = await b.import("_pickers.js");
  pickCandidates(10, { title: "Air — Album 10" });
  const grab = await until(() => b.button("Grab", b.$("#drawer-host .drawer")), { what: "the candidate list" });
  const n = toasts().length;
  grab.click();
  const notice = () => b.$("#drawer-host .drawer .notice.warn");
  await until(() => toasts().length > n || notice(), { what: "the refusal" });
  assert.ok(notice(), "X6: the refusal belongs in the picker, where the grab was tried");
  assert.ok(notice().textContent.includes(GRABBED), "X6: the server's text, as it sent it");
  const retry = await until(() => b.button("Retry", notice()), { what: "X6: the inline Retry" });
  retry.click();
  await until(() => b.calls("/api/retry").length, { what: "the retry" });
  assert.deepEqual(b.calls("/api/retry").at(-1).body, { id: 10 });
  await tick(10);
  assert.ok(!notice(), "X6: once Retry has released the want, its refusal no longer stands");
});

test("X6: a grab refused because the want changed meanwhile shows the server's words and reloads the view", async () => {
  await showQueue([want(11, "wanted")], "x6");
  b.route("/api/grab", () => reply(409, { error: CHANGED }));
  b.button("Pick", rowOf(11)).click();
  const grab = await until(() => b.button("Grab", b.$("#drawer-host .drawer")), { what: "the candidate list" });
  rows = [want(11, "done")];             // what changed meanwhile
  const loads = b.calls("/api/wants").length, n = toasts().length;
  grab.click();
  const notice = () => b.$("#drawer-host .drawer .notice.warn");
  await until(() => toasts().length > n || notice(), { what: "the refusal" });
  assert.ok(notice(), "X6: the refusal belongs in the picker, where the grab was tried");
  assert.ok(notice().textContent.includes(CHANGED), "X6: the server's text, as it sent it");
  assert.ok(!b.button("Retry", notice()), "X6: the want is not grabbed, so there is nothing for Retry to release");
  await until(() => b.calls("/api/wants").length > loads, { what: "X6: the queue reloading the want that changed" });
});

test("X6: grabbing again clears the last refusal, and a grab that lands reloads the view", async () => {
  await showQueue([want(14, "wanted")], "x6c");
  b.route("/api/grab", () => reply(409, { error: CHANGED }));
  b.button("Pick", rowOf(14)).click();
  const grab = await until(() => b.button("Grab", b.$("#drawer-host .drawer")), { what: "the candidate list" });
  const notice = () => b.$("#drawer-host .drawer .notice.warn"), n = toasts().length;
  grab.click();
  await until(() => toasts().length > n || notice(), { what: "the refusal" });
  assert.ok(notice(), "X6: the refusal belongs in the picker, where the grab was tried");
  await tick(10);                                // the refused grab's reload
  const landed = deferred();
  b.route("/api/grab", () => landed.promise);
  grab.click();
  await tick(5);
  assert.ok(!notice(), "X6: a new grab must clear the last one's refusal");
  const loads = b.calls("/api/wants").length;
  landed.resolve({ ok: true });
  await until(() => !b.$("#drawer-host .drawer"), { what: "the picker to close" });
  await tick(10);
  assert.ok(b.calls("/api/wants").length > loads, "X6: a grab that lands must reload the view that opened the picker");
});

test("Queue single-row Retry refreshes status and reloads the queue", async () => {
  b.route("/api/retry", () => ({ retried: 1, pass_request: "queued" }));
  await showQueue([want(31, "exhausted")], "row_retry", "status=exhausted");
  const wantsBefore = b.calls("/api/wants").length;
  const statusBefore = b.calls("/api/status").length;
  rows = [want(31, "wanted")];
  buttonTitled(rowOf(31), "retry now").click();
  await until(() => b.calls("/api/retry").length && b.calls("/api/wants").length > wantsBefore, { what: "single-row retry reload" });
  await until(() => b.calls("/api/status").length > statusBefore, { what: "status refresh after single-row retry" });
  assert.deepEqual(b.calls("/api/retry").at(-1).body, { id: 31 });
});
