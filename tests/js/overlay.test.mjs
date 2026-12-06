/* The sheet stack behind modal() and drawer(): focus trap, focus hand-back, scrim clicks. */
import { test, before, afterEach } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, sameNode } from "./support/browser.mjs";
import { FakeEvent } from "./support/dom.mjs";

const CAND = { dir_leaf: "Moon Safari", lossless: true, count: 10, slot: true, username: "peer1", files: [{ filename: "a/01.flac", size: 1 }], size: 1, dir: "a" };
let b;
before(async () => {
  b = await bootApp({ hash: "#/jobs", routes: {
    "/api/jobs": () => ({ jobs: [] }),
    "/api/candidates": () => ({ query: "air", candidates: [CAND, { ...CAND, username: "peer2" }] }),
  } });
});
afterEach(() => b.overlay.closeAllOverlays());   // a failed test must not leak its sheet
const opener = () => { const btn = b.app.h("button", {}, "open"); b.$("#view").append(btn); btn.focus(); return btn; };

test("R1-F5: Tab from a candidate's <summary> in the Pick source drawer is left to the browser", async () => {
  const pickers = await b.import("_pickers.js");
  pickers.pickCandidates(1, { title: "Air — Moon Safari" });
  await until(() => b.$$("#drawer-host summary").length === 2, { what: "candidates" });
  const [first, second] = b.$("#drawer-host .drawer").querySelectorAll("summary");
  first.focus();
  assert.equal(b.key(first, "Tab").defaultPrevented, false, "R1-F5: Tab on a mid-sheet <summary> jumped back to the first control");
  second.focus();
  assert.equal(b.key(second, "Tab", { shiftKey: true }).defaultPrevented, false, "R1-F5: Shift+Tab on a mid-sheet <summary> jumped to the last control");
});

test("R1-F5: Tab on a <summary> that is the sheet's last stop wraps to the first, skipping its collapsed content", () => {
  const summary = b.app.h("summary", {}, "More");
  b.app.drawer({ title: "Details", body: b.app.h("details", {}, summary, b.app.h("div", {}, b.app.h("button", {}, "Grab"))) });
  const box = b.$("#drawer-host .drawer");
  summary.focus();
  const ev = b.key(summary, "Tab");
  assert.ok(ev.defaultPrevented, "R1-F5: a <summary> must count as a focusable stop, or Tab on it leaves the sheet");
  sameNode(b.document.activeElement, box.querySelector("button"), "R1-F5: Tab on the last stop must wrap to the first");
});

test("R1-F5: Tab from a focused element the trap does not list is left to the browser", () => {
  const heading = b.app.h("h3", { tabindex: "-1" }, "Section");
  b.app.drawer({ title: "Album", body: b.app.h("div", {}, b.app.h("button", {}, "a"), heading, b.app.h("button", {}, "b")) });
  heading.focus();
  assert.equal(b.key(heading, "Tab").defaultPrevented, false, "R1-F5: Tab from a mid-sheet element must move on, not wrap to the first control");
});

test("R1-F5: closing a sheet opened from outside the sheet below it hands focus to that sheet", async () => {
  const btn = opener();
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "inner") });
  const lower = b.$("#drawer-host .drawer");
  b.$("#search-btn").focus();                    // the upper sheet is opened from outside the lower one
  const upper = b.app.drawer({ title: "Job", body: b.app.h("button", {}, "job") });
  upper.close();
  await until(() => b.$$("#drawer-host .drawer").length === 1, { what: "upper sheet closed" });
  assert.ok(lower.contains(b.document.activeElement), "R1-F5: focus went behind the open sheet instead of into it");
  btn.remove();
});

test("R1-F5: closing a sheet whose opener is gone hands focus to the view", async () => {
  const btn = opener();
  const d = b.app.drawer({ title: "Album", body: b.app.h("button", {}, "inner") });
  btn.remove();                                  // e.g. the list row it was opened from was repainted
  d.close();
  await until(() => !b.$("#drawer-host .drawer"), { what: "drawer closed" });
  sameNode(b.document.activeElement, b.$("#view"), "R1-F5: focus must land on the view, not be dropped to <body>");
});

test("R1-F10: the second click of a double-click does not close the sheet it opened", async () => {
  b.app.drawer({ title: "Album", body: "x" });
  b.$("#drawer-host .drawer-scrim").dispatchEvent(new FakeEvent("click", { bubbles: true, detail: 2 }));
  b.app.modal({ title: "Remove", body: "x" });
  const scrim = b.$("#modal-host .modal-scrim");
  scrim.dispatchEvent(new FakeEvent("click", { bubbles: true, detail: 2 }));
  await tick(10);
  assert.equal(b.$$("#drawer-host .drawer").length, 1, "R1-F10: a double-click on a row closed the drawer it had just opened");
  assert.equal(b.$$("#modal-host .modal").length, 1, "R1-F10: a double-click closed the modal it had just opened");
  scrim.dispatchEvent(new FakeEvent("click", { bubbles: true, detail: 1 }));
  await until(() => !b.$("#modal-host .modal"), { what: "a single scrim click still closes" });
});

// A fresh history entry for the view, so a stray Back would show in the hash.
async function freshView(tag) {
  await b.navigate(`#/jobs?probe=${tag}`, () => b.$("#view .view-host"));
  await tick(5);
  return { hash: b.location.hash, start: b.history.index };
}
const press = (key) => b.key(b.document.activeElement, key);
// what a browser does with a click on a link nobody prevented
function follow(a) {
  if (a.dispatchEvent(new FakeEvent("click", { bubbles: true }))) b.location.hash = a.getAttribute("href");
}

test("R2-2: a second Escape while the first close is pending stays on the view", async () => {
  const { hash, start } = await freshView("esc1");
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  press("Escape"); press("Escape");
  await until(() => !b.$("#drawer-host .drawer"), { what: "the drawer to close" });
  await tick(10);
  assert.equal(b.location.hash, hash, "R2-2: the second Escape popped the entry under the sheet and left the view");
  assert.equal(b.history.index, start);
});

test("R2-2: two stacked drawers close one per Escape, even pressed back to back", async () => {
  const { hash, start } = await freshView("esc2");
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  b.app.drawer({ title: "Job", body: b.app.h("button", {}, "y") });
  press("Escape");
  await until(() => b.$$("#drawer-host .drawer").length === 1, { what: "the top drawer to close" });
  assert.equal(b.$("#drawer-host h2").textContent, "Album", "R2-2: Escape must close the top drawer first");
  press("Escape");
  await until(() => !b.$("#drawer-host .drawer"), { what: "the second drawer to close" });
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  b.app.drawer({ title: "Job", body: b.app.h("button", {}, "y") });
  press("Escape"); press("Escape");
  await until(() => !b.$("#drawer-host .drawer"), { what: "both drawers to close" });
  await tick(10);
  assert.equal(b.location.hash, hash, "R2-2: two quick Escapes on two drawers left the view");
  assert.equal(b.history.index, start, "R2-2: two quick Escapes on two drawers left a history entry behind");
});

const titles = () => b.$$("#drawer-host h2").map((t) => t.textContent);

test("R2-2: a sheet opened while another's Back is pending leaves that Back to close the sheet it was for", async () => {
  const { hash, start } = await freshView("overtaken");
  const album = b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  press("Escape");                               // its Back is pending...
  b.app.drawer({ title: "Job", body: b.app.h("button", {}, "y") });   // ...when a newer sheet opens
  let closed = false;
  album.close().then(() => { closed = true; });
  await tick(20);
  assert.deepEqual(titles(), ["Job"], "R2-2: the pending Back must close Album, not the sheet opened after it");
  assert.ok(closed, "R2-2: Album's close must resolve once its Back lands");
  assert.equal(b.history.index, start + 1, "R2-2: Job must own exactly one entry over the view");
  press("Escape");
  await until(() => !titles().length, { what: "Job to close" });
  await tick(10);
  assert.equal(b.location.hash, hash);
  assert.equal(b.history.index, start);
});

test("R2-2: Ctrl+K while a drawer's Back is pending opens the palette, and the drawer still closes", async () => {
  const { hash, start } = await freshView("palette-pending");
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  press("Escape");                               // its Back is pending...
  b.key(b.document.activeElement, "k", { ctrlKey: true });   // ...when the palette opens
  await tick(20);
  assert.deepEqual(titles(), [], "R2-2: the drawer the user dismissed must close");
  assert.ok(!b.$("#palette").hidden, "R2-2: the pending Back tore down the palette opened after it");
  assert.equal(b.history.index, start + 1, "R2-2: the palette must own exactly one entry over the view");
  press("Escape");
  await until(() => b.$("#palette").hidden, { what: "the palette to close" });
  await tick(10);
  assert.equal(b.location.hash, hash);
  assert.equal(b.history.index, start);
});

test("R2-2: a sheet opened while another's Back is pending keeps focus once that Back lands", async () => {
  await freshView("focus-pending");
  const btn = opener();
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  press("Escape");                               // its Back is pending...
  b.key(b.document.activeElement, "k", { ctrlKey: true });   // ...when the palette opens
  await tick(20);
  sameNode(b.document.activeElement, b.$("#palette input"), "R2-2: the drawer's late teardown took focus from the palette opened after it");
  press("Escape");
  await until(() => b.$("#palette").hidden, { what: "the palette to close" });
  btn.focus();
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  press("Escape");
  const answer = b.app.promptText({ title: "Playlist name", value: "Picks" });
  const input = b.$("#modal-host .modal input");
  await tick(20);
  sameNode(b.document.activeElement, input, "R2-2: the drawer's late teardown took focus from the prompt opened after it");
  b.key(input, "Enter");
  await answer;
  btn.remove();
});

test("R2-2: an entry left by an earlier load of the page closes none of this load's sheets", async () => {
  const { hash, start } = await freshView("reloaded");
  // a reload keeps the history but numbers sheets from 1 again: this entry
  // still names a sheet the earlier load had open
  b.history.replaceState({ ovl: 1e6, ovlPage: 0.5 }, "", b.location.href);
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  press("Escape");
  await tick(20);
  assert.deepEqual(titles(), [], "R2-2: Escape went Back but left the drawer open");
  assert.equal(b.location.hash, hash);
  assert.equal(b.history.index, start);
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "x") });
  b.history.back();                              // the phone's Back gesture
  await tick(20);
  assert.deepEqual(titles(), [], "R2-2: Back left the drawer open");
  assert.equal(b.history.index, start);
});

test("R2-1: a sheet opened once the sheet over a retired one has closed stays open", async () => {
  const { hash, start } = await freshView("retired-next");
  const lower = b.app.drawer({ title: "Lower", body: b.app.h("button", {}, "x") });
  const upper = b.app.drawer({ title: "Upper", body: b.app.h("button", {}, "y") });
  lower.close();                                 // retired: Upper still sits on its entry
  await upper.close();
  b.app.drawer({ title: "Next", body: b.app.h("button", {}, "z") });
  await tick(20);
  assert.deepEqual(titles(), ["Next"], "R2-1: the Back stepping over the retired sheet tore down the sheet opened after the close resolved");
  assert.equal(b.location.hash, hash);
  assert.equal(b.history.index, start + 1, "R2-1: the new sheet must own exactly one entry over the view");
});

test("R2-2: pressing Enter twice in promptText answers once and stays on the view", async () => {
  const { hash, start } = await freshView("enter");
  const answer = b.app.promptText({ title: "Playlist name", value: "Picks" });
  const inp = await until(() => b.$("#modal-host .modal input"), { what: "the prompt" });
  b.key(inp, "Enter"); b.key(inp, "Enter");
  assert.equal(await answer, "Picks");
  await tick(10);
  assert.equal(b.location.hash, hash, "R2-2: the second Enter popped the entry under the prompt and left the view");
  assert.equal(b.history.index, start);
});

test("R2-1: picking a page in the command palette leaves no dead Back press", async () => {
  const { hash, start } = await freshView("palette");
  b.$("#search-btn").click();
  const jobs = await until(() => b.$$("#palette .opt").find((o) => o.querySelector(".t")?.textContent === "Jobs"), { what: "the palette's page list" });
  jobs.click();
  await until(() => b.location.hash === "#/jobs" && b.$("#palette").hidden, { what: "the jump to Jobs" });
  await tick(10);
  assert.equal(b.history.index, start + 1, "R2-1: the palette left its history entry between the two views");
  b.history.back();
  await until(() => b.location.hash === hash, { what: "R2-1: one Back to return to the previous view" });
});

test("R2-1: picking a page in the phone menu leaves no dead Back press", async () => {
  const { hash, start } = await freshView("menu");
  b.$("#tabbar button.more").click();
  assert.ok(b.$("#sidebar").classList.contains("open"), "the menu should be open");
  follow(b.$$("#nav .nav-item").find((a) => a.getAttribute("href") === "#/jobs"));
  await until(() => b.location.hash === "#/jobs" && !b.$("#sidebar").classList.contains("open"), { what: "the jump to Jobs" });
  await tick(10);
  assert.equal(b.history.index, start + 1, "R2-1: the menu left its history entry between the two views");
  b.history.back();
  await until(() => b.location.hash === hash, { what: "R2-1: one Back to return to the previous view" });
});

test("R2-1: picking the page already shown in the phone menu only closes the menu", async () => {
  await b.navigate("#/jobs", () => b.$("#view .view-host"));
  await tick(5);
  const view = b.$("#view .view-host"), loads = b.calls("/api/jobs").length, start = b.history.index;
  b.$("#tabbar button.more").click();
  follow(b.$$("#nav .nav-item").find((a) => a.getAttribute("href") === "#/jobs"));
  await until(() => !b.$("#sidebar").classList.contains("open"), { what: "the menu to close" });
  await tick(10);
  assert.ok(b.$("#view .view-host") === view, "R2-1: picking the page already shown drew it again");
  assert.equal(b.calls("/api/jobs").length, loads, "R2-1: picking the page already shown fetched it again");
  assert.equal(b.history.index, start);
});

// Leaves the view from inside an open drawer; how many history entries the
// trip added. The drawer's entry left under the new view would be a Back
// press that closes nothing.
async function leaveFromSheet(tag, leave) {
  const { hash, start } = await freshView(tag);
  const to = `#/jobs?r310=${tag}`;
  b.app.drawer({ title: "Sheet", body: b.app.h("a", { href: to }, "elsewhere") });
  await until(() => b.history.index === start + 1, { what: "the drawer's entry" });
  leave(to);
  await until(() => b.location.hash === to && !b.$$("#drawer-host .drawer").length, { what: `the trip to ${to}` });
  await tick(10);
  const added = b.history.index - start;
  b.history.back();
  await until(() => b.location.hash === hash, { what: "Back to the view the drawer was on" });
  return added;
}

test("R3-10: navigating from inside a sheet takes the sheet's place in history", async () => {
  assert.equal(await leaveFromSheet("nav", (to) => b.app.navigate(to)), 1, "R3-10: navigate() left the drawer's entry under the new view");
  assert.equal(await leaveFromSheet("link", () => follow(b.$("#drawer-host a"))), 1, "R3-10: a link in the drawer left the drawer's entry under the new view");
});

function spyFocus(el) {
  const seen = [];
  const focus = el.focus;
  el.focus = function (opts) { seen.push(opts); return focus.call(this, opts); };
  return { seen, restore: () => { el.focus = focus; } };
}

// Retires Lower under Upper (closing them in `order`), navigates while the
// Backs are still on their way, and returns how many entries the trip added.
async function navigateOverRetired(tag, order) {
  const { hash, start } = await freshView(tag);
  const sheets = { lower: b.app.drawer({ title: "Lower", body: b.app.h("button", {}, "x") }), upper: b.app.drawer({ title: "Upper", body: b.app.h("button", {}, "y") }) };
  await until(() => b.history.index === start + 2, { what: "both sheets' entries" });
  for (const s of order) sheets[s].close();
  const to = `#/jobs?r34=${tag}`;
  b.app.navigate(to);
  await until(() => b.location.hash === to && !titles().length, { what: `the trip to ${to}` });
  await tick(10);
  const added = b.history.index - start;
  b.history.back();
  await until(() => b.location.hash === hash, { what: "Back to the view the sheets were on" });
  return added;
}

test("R3-4: navigating while a retired sheet's entry is being stepped over lands once, over the view", async () => {
  assert.equal(await navigateOverRetired("stepover", ["lower", "upper"]), 1, "R3-4: the step-over and the navigation fought over history");
});

test("R3-4: navigating after a sheet is retired under a pending Back lands once, over the view", async () => {
  assert.equal(await navigateOverRetired("pending", ["upper", "lower"]), 1, "R3-4: the pending Back and the navigation fought over history");
});

test("R3-4: a retired sheet gets no focus back, and its last teardown moves none", async () => {
  const btn = opener();
  const lower = b.app.drawer({ title: "Lower", body: b.app.h("button", {}, "x") });
  const lowerBox = b.$("#drawer-host .drawer");
  b.$("#search-btn").focus();                    // the upper sheet is opened from outside the lower one
  const upper = b.app.drawer({ title: "Upper", body: b.app.h("button", {}, "y") });
  lower.close();                                 // retired: torn down now, its entry stepped over later
  const box = spyFocus(lowerBox), back = spyFocus(btn);
  await upper.close();                           // resolves once the step-over has landed
  box.restore(); back.restore();
  assert.deepEqual(box.seen, [], "R3-4: closing the upper sheet handed focus to the retired one below it");
  assert.deepEqual(back.seen, [], "R3-4: stepping over the retired sheet tore it down again and handed focus to its opener");
  sameNode(b.document.activeElement, b.$("#search-btn"), "R3-4: focus must go back to the upper sheet's opener");
  btn.remove();
});

test("R3-4: a second pick in the command palette is ignored", async () => {
  const { start } = await freshView("double-pick");
  b.$("#search-btn").click();
  const pick = (t) => b.$$("#palette .opt").find((o) => o.querySelector(".t")?.textContent === t);
  await until(() => pick("Jobs") && pick("Queue"), { what: "the palette's page list" });
  const [jobs, queue] = [pick("Jobs"), pick("Queue")];
  jobs.click();
  queue.click();                                 // before the first pick has left the palette
  await until(() => b.location.hash === "#/jobs" && b.$("#palette").hidden, { what: "the jump to Jobs" });
  await tick(10);
  assert.equal(b.location.hash, "#/jobs", "R3-4: the second pick navigated too");
  assert.equal(b.history.index, start + 1, "R3-4: the second pick left an extra entry");
});

test("R2-9: handing focus back to the view or the sheet below does not scroll", async () => {
  const btn = opener();
  const d = b.app.drawer({ title: "Album", body: b.app.h("button", {}, "inner") });
  btn.remove();
  const view = spyFocus(b.$("#view"));
  d.close();
  await until(() => !b.$("#drawer-host .drawer"), { what: "drawer closed" });
  view.restore();
  assert.deepEqual(view.seen.at(-1), { preventScroll: true }, "R2-9: focusing the view scrolled it");
  b.app.drawer({ title: "Album", body: b.app.h("button", {}, "inner") });
  const lower = spyFocus(b.$("#drawer-host .drawer"));
  b.$("#search-btn").focus();
  b.app.drawer({ title: "Job", body: b.app.h("button", {}, "job") }).close();
  await until(() => b.$$("#drawer-host .drawer").length === 1, { what: "upper sheet closed" });
  lower.restore();
  assert.deepEqual(lower.seen.at(-1), { preventScroll: true }, "R2-9: focusing the sheet below scrolled it");
});
