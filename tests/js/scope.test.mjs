/* View lifecycle scope (music_scout/web/static/core/scope.js). */
import { test } from "node:test";
import assert from "node:assert/strict";
import { createScope } from "../../music_scout/web/static/core/scope.js";
import { until } from "./support/browser.mjs";

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

test("UI-3: a cleanup registered after the view is gone runs at once instead of attaching to the next view", () => {
  const scope = createScope();
  scope.dispose();                       // the user navigated away while the view awaited
  let ran = false;
  scope.onCleanup(() => { ran = true; });
  assert.equal(ran, true, "UI-3: onCleanup after dispose must run immediately, not wait for a later view's teardown");
});

test("UI-3: a poll registered after the view is gone never ticks", async () => {
  const scope = createScope();
  scope.dispose();
  let ticks = 0;
  scope.poll(() => { ticks++; }, 5);
  await wait(30);
  assert.equal(ticks, 0, "UI-3: poll started by a view that is already gone must be a no-op");
});

test("UI-3: dispose stops polls and reports the scope dead", async () => {
  const scope = createScope();
  let ticks = 0;
  scope.poll(() => { ticks++; }, 5);
  await wait(1);
  scope.dispose();
  const seen = ticks;
  await wait(30);
  assert.equal(ticks, seen, "UI-3: a disposed scope's poll kept ticking");
  assert.equal(scope.alive?.(), false, "UI-3: scope.alive() must report false after dispose");
});

test("UI-3: a child scope (one tab of a view) dies with its parent", () => {
  const view = createScope();
  const tab = view.child?.();
  assert.ok(tab, "UI-3: scopes must hand out child scopes for tabs");
  let ran = false;
  tab.onCleanup(() => { ran = true; });
  view.dispose();
  assert.equal(ran, true, "UI-3: disposing the view must dispose its tabs");
  assert.equal(tab.alive(), false);
});

test("R1-F16: a cleanup can be unregistered once its work is done", () => {
  const scope = createScope();
  let ran = false;
  const unregister = scope.onCleanup(() => { ran = true; });
  unregister();
  scope.dispose();
  assert.equal(ran, false, "R1-F16: an unregistered cleanup still ran at dispose");
});

test("UI-4: poll reports a failed tick to the scope and clears the report once a tick succeeds", async () => {
  const seen = [];
  const scope = createScope({ onError: (e) => seen.push(e ? e.message : null) });
  let n = 0;
  scope.poll(() => { if (++n === 1) throw new Error("boom"); }, 5);
  await until(() => n >= 3, { what: "three ticks (R1-F15)" });
  scope.dispose();
  assert.deepEqual(seen.slice(0, 2), ["boom", null], "UI-4: poll must report errors to its scope instead of only console.warn");
  assert.equal(seen.length, 2, "UI-4: success after success must not re-report");
});

test("UI-4: a poll that stops while failing withdraws its report", async () => {
  const seen = [];
  const view = createScope({ onError: (e) => seen.push(e ? e.message : null) });
  const tab = view.child();
  tab.poll(() => { throw new Error("tab down"); }, 5);
  await until(() => seen.length, { what: "the failure report (R1-F15)" });
  tab.dispose();
  assert.equal(seen[0], "tab down");
  assert.equal(seen.at(-1), null, "UI-4: leaving a failing tab must not leave its 'Refresh failed' note behind");
  view.dispose();
});

test("R1-F6: the report stays up while any poll in the scope still fails", async (t) => {
  const seen = [];
  const view = createScope({ onError: (e) => seen.push(e ? e.message : null) });
  t.after(view.dispose);                 // a failed assertion must not leave the polls running
  let aDown = true, aOk = 0;
  view.poll(() => { if (aDown) throw new Error("a down"); aOk++; }, 5);
  view.child().poll(() => { throw new Error("b down"); }, 60_000);   // fails once, then waits
  await until(() => seen.includes("b down") && seen.includes("a down"), { what: "both failures" });
  aDown = false;
  await until(() => aOk, { what: "poll a recovers" });
  assert.equal(seen.at(-1), "b down", "R1-F6: one poll recovering cleared the report while another still fails");
  view.dispose();
  assert.equal(seen.at(-1), null, "R1-F6: the report must clear once no poll fails");
});
