/* App core (music_scout/web/static/app.js) booted in the fake browser. */
import { test, before, afterEach } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, sameNode, reply } from "./support/browser.mjs";

// what an older version left in this browser's storage
const LEGACY = { music_scout_token: "stale-token", beet_hist: JSON.stringify([{ cmd: "beet ls", ts: 1 }]), lib_view: "list" };
let b;
before(async () => {
  b = await bootApp({ hash: "#/jobs", storage: LEGACY, routes: { "/api/jobs": () => ({ jobs: [] }) } });
});
afterEach(() => b.overlay.closeAllOverlays());   // a failed test must not leak its overlay

test("SEC-11: a stale music_scout_token is never sent as X-Music-Scout-Token and is removed at boot", () => {
  assert.ok(b.requests.length >= 2, "boot made no requests");
  for (const r of b.requests) assert.equal(r.headers["X-Music-Scout-Token"], undefined, `SEC-11: ${r.path} sent X-Music-Scout-Token`);
  assert.equal(b.localStorage.getItem("music_scout_token"), null, "SEC-11: the stale music_scout_token key must be removed at boot");
  assert.equal(b.app.token, undefined, "SEC-11: token() must be gone");
  assert.equal(b.app.setToken, undefined, "SEC-11: setToken() must be gone");
});

test("R2-8: boot drops the stale credential and the shared console history, and keeps current preferences", () => {
  assert.equal(b.localStorage.getItem("music_scout_token"), null, "R2-8: the old API credential must not survive a boot");
  assert.equal(b.localStorage.getItem("beet_hist"), null, "R2-8: the console history shared across accounts must not survive a boot");
  assert.equal(b.localStorage.getItem("lib_view"), "list", "R2-8: only legacy keys may be dropped");
});

test("UI-1: Enter and Space activate span chips and checks", () => {
  const view = b.$("#view");
  let clicks = 0;
  const chip = b.app.h("span", { class: "chip", onClick: () => clicks++ }, "Lossless");
  const check = b.app.h("span", { class: "check", onClick: () => clicks++ }, "✓");
  const label = b.app.h("label", { class: "chip", onClick: () => clicks++ }, "x");
  view.append(chip, check, label);
  const evs = [b.key(chip, "Enter"), b.key(check, " "), b.key(label, "Enter")];
  chip.remove(); check.remove(); label.remove();
  assert.equal(clicks, 3, "UI-1: span.chip / span.check / label.chip must be keyboard-operable");
  assert.ok(evs.every((e) => e.defaultPrevented), "UI-1: the handled key must not also scroll the page");
});

test("UI-1: native controls keep their own Enter/Space behaviour", () => {
  const view = b.$("#view");
  let clicks = 0;
  const controls = ["button", "a", "input", "select", "textarea"].map((t) => b.app.h(t, { class: "chip", onClick: () => clicks++ }));
  view.append(...controls);
  const evs = controls.map((c) => b.key(c, "Enter"));
  controls.forEach((c) => c.remove());
  assert.equal(clicks, 0);
  assert.ok(evs.every((e) => !e.defaultPrevented));
});

test("UI-13: h() keeps http(s) and relative hrefs and drops every other scheme", () => {
  for (const bad of ["javascript:alert(1)", " JavaScript:alert(1)", "java\tscript:alert(1)", "\u0001javascript:alert(1)", "data:text/html,<b>x</b>", "vbscript:msgbox(1)", "file:///etc/passwd"]) {
    const a = b.app.h("a", { href: bad }, "x");
    assert.equal(a.getAttribute("href"), null, `UI-13: ${JSON.stringify(bad)} must not become an href`);
  }
  for (const ok of ["https://open.spotify.com/playlist/1", "http://127.0.0.1:8888/callback", "#/library?tab=albums", "/api/dl/track?id=1", "?q=1", "//cdn.example/x"]) {
    assert.equal(b.app.h("a", { href: ok }).getAttribute("href"), ok, `UI-13: ${ok} must be kept`);
  }
});

test("UI-6: modal() takes focus, is labelled by its title, traps Tab and restores focus on close", async () => {
  const opener = b.app.h("button", {}, "open");
  b.$("#view").append(opener);
  opener.focus();
  const field = b.app.h("input", { class: "input" });
  const m = b.app.modal({ title: "Rename", body: field, actions: [{ label: "Save", onClick: () => {} }] });
  const box = m.box;
  const labelId = box.getAttribute("aria-labelledby");
  assert.ok(labelId, "UI-6: the modal must be aria-labelledby its title");
  assert.equal(b.document.getElementById(labelId)?.textContent, "Rename");
  sameNode(b.document.activeElement, field, "UI-6: focus must move to the first control in the modal");
  const focusables = box.querySelectorAll("button, input");
  const first = focusables[0], last = focusables[focusables.length - 1];
  last.focus();
  const ev = b.key(last, "Tab");
  sameNode(b.document.activeElement, first, "UI-6: Tab on the last control must wrap to the first");
  assert.ok(ev.defaultPrevented);
  b.key(first, "Tab", { shiftKey: true });
  sameNode(b.document.activeElement, last, "UI-6: Shift+Tab on the first control must wrap to the last");
  m.close();
  await until(() => !box.isConnected, { what: "modal teardown" });
  sameNode(b.document.activeElement, opener, "UI-6: closing the modal must return focus to the opener");
  opener.remove();
});

test("UI-6: promptText() focuses its input without a timer", () => {
  b.app.promptText({ title: "Playlist name", value: "picks" });
  const inp = b.$("#modal-host input");
  sameNode(b.document.activeElement, inp, "UI-6: the prompt input must be focused synchronously");
});

test("UI-6: drawer() is labelled by its title, takes focus, traps Tab and restores focus", async () => {
  const opener = b.app.h("button", {}, "open");
  b.$("#view").append(opener);
  opener.focus();
  const inner = b.app.h("button", {}, "inner");
  const d = b.app.drawer({ title: "Album", body: inner });
  const box = b.$("#drawer-host .drawer");
  const labelId = box.getAttribute("aria-labelledby");
  assert.ok(labelId, "UI-6: the drawer must be aria-labelledby its title");
  assert.equal(b.document.getElementById(labelId)?.textContent, "Album");
  d.setTitle("Air — Moon Safari");
  assert.equal(b.document.getElementById(labelId)?.textContent, "Air — Moon Safari");
  assert.ok(box.contains(b.document.activeElement), "UI-6: focus must move into the drawer");
  const focusables = box.querySelectorAll("button");
  const first = focusables[0], last = focusables[focusables.length - 1];
  last.focus();
  b.key(last, "Tab");
  sameNode(b.document.activeElement, first, "UI-6: Tab on the last control must wrap to the first");
  d.close();
  await until(() => !box.isConnected, { what: "drawer teardown" });
  sameNode(b.document.activeElement, opener, "UI-6: closing the drawer must return focus to the opener");
  opener.remove();
});

test("R2-6: Run pass words the pass as pass_request says, and a 503 is an error, not a save", async () => {
  let res = { detail: "pass requested (runs now or right after the current pass)", pass_request: "queued" };
  b.route("/api/pass", () => res);
  const run = await until(() => b.button("Run pass", b.$("#side-status")), { what: "the side panel's Run pass" });
  const toasts = () => b.$$("#toasts .toast");
  const press = async () => {
    const n = toasts().length;
    run.click();
    return until(() => toasts().length > n && toasts().at(-1), { what: "the Run pass toast" });
  };
  let t = await press();
  assert.equal(t.textContent, "A pass is queued", "R2-6: the server queued the pass, in the shared words");
  assert.ok(t.classList.contains("ok"));
  res = reply(503, { error: "pass request could not be recorded", pass_request: "failed" });
  t = await press();
  assert.equal(t.textContent, "pass request could not be recorded", "R2-6: nothing was saved, so the failure is the server's error");
  assert.ok(t.classList.contains("bad"));
});

test("R3-9: a pass that could not be queued keeps the action's own outcome, and claims no save", async () => {
  const { passToast } = await b.import("../core/pass.js");
  const toasts = () => b.$$("#toasts .toast");
  const said = (done, r) => { passToast(done, r); return toasts().at(-1).textContent; };
  assert.equal(said("0 retried", { pass_request: "failed" }), "0 retried. No pass could be queued — see the logs",
    "R3-9: the toast said Saved for an action that saved nothing");
  assert.equal(said("", { pass_request: "failed" }), "No pass could be queued — see the logs");
  assert.ok(toasts().at(-1).classList.contains("warn"));
});

test("R3-1: new open statuses wait for an open drawer to close before the view redraws", async () => {
  const host = b.$("#view .view-host");
  const d = b.app.drawer({ title: "Sheet", body: b.app.h("div", {}, "hello") });
  await tick(5);
  const status = b.status.store.status;
  b.status.store.status = { ...status, open_statuses: ["wanted", "grabbed"] };
  b.status.store.emit();
  await tick(10);
  assert.equal(b.$$("#drawer-host .drawer").length, 1, "R3-1: a status change closed the open drawer");
  assert.equal(b.$("#view .view-host"), host, "R3-1: the view redrew under the open drawer");
  d.close();
  await until(() => b.$("#view .view-host") !== host, { what: "the redraw after the drawer closed" });
  b.status.store.status = status;
  b.status.store.emit();
  await tick(10);
});

test("a toast with no message shows no text, not \"undefined\"", async () => {
  const { toast } = await b.import("../core/toast.js");
  toast(undefined, "bad");
  assert.equal(b.$$("#toasts .toast").at(-1).textContent, "", "an answer without an error field was toasted as \"undefined\"");
});

test("status pill and nav job count combine jobs_running and jobs_queued", async () => {
  b.route("/api/status", () => ({
    counts: {}, open_statuses: ["wanted", "grabbed", "exhausted"], heartbeat: null, interval: 60, apply: false,
    jobs_running: 1, jobs_queued: 2, jobs: [{ id: "r1", title: "Running job" }], queued_jobs: [{ id: "q1", title: "Queued 1" }, { id: "q2", title: "Queued 2" }],
    console: true, storage: null, spotify: null,
  }));
  b.app.refreshStatusSoon();
  await until(() => b.$("#top-status").textContent.includes("1 running · 2 queued"), { what: "combined running+queued status pill" });
  assert.equal(b.$('[data-count="jobs"]').textContent, "3");

  b.route("/api/status", () => ({
    counts: {}, open_statuses: ["wanted", "grabbed", "exhausted"], heartbeat: null, interval: 60, apply: false,
    jobs_running: 0, jobs_queued: 2, jobs: [], queued_jobs: [{ id: "q1", title: "Queued 1" }, { id: "q2", title: "Queued 2" }],
    console: true, storage: null, spotify: null,
  }));
  b.app.refreshStatusSoon();
  await until(() => !b.$("#top-status").textContent.includes("running") && b.$("#top-status").textContent.includes("2 queued"), { what: "queued-only status pill" });
  assert.equal(b.$('[data-count="jobs"]').textContent, "2");
});
