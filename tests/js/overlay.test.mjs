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
