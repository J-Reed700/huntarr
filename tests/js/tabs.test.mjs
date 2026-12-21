/* Tabbed panes (createTabs over scopedLoader in views/_primitives.js): one live load per tab. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick } from "./support/browser.mjs";
import { createScope } from "../../music_scout/web/static/core/scope.js";

let b, prim;
before(async () => {
  b = await bootApp({ hash: "#/jobs", routes: { "/api/jobs": () => ({ jobs: [] }) } });
  prim = await b.import("_primitives.js");
});

// Two tabs whose loads are recorded as [tab, opts]; ctx[tab] is that tab's latest context.
function twoTabs(t) {
  const scope = createScope();
  t.after(() => scope.dispose());
  const loads = [], ctx = {};
  const tabs = prim.createTabs(scope, [["a", "A"], ["b", "B"]], "a", (tab, c) => { loads.push([tab, c.opts]); ctx[tab] = c; });
  return { tabs, loads, ctx };
}

test("R2-4: a reload from a tab the user has left does not re-run the tab now showing", async (t) => {
  const { tabs, loads, ctx } = twoTabs(t);
  tabs.go();
  await until(() => loads.length === 1, { what: "tab a" });
  const staleReload = ctx.a.reload;
  tabs.switchTo("b");
  await until(() => loads.length === 2, { what: "tab b" });
  staleReload();                       // e.g. an action that finished after the user switched tabs
  await tick(5);
  assert.deepEqual(loads.map(([tab]) => tab), ["a", "b"], "R2-4: the left tab's reload re-ran the tab now showing");
  ctx.b.reload();
  await until(() => loads.length === 3, { what: "tab b's own reload" });
  assert.equal(loads[2][0], "b");
});

test("R2-7: reload(opts) hands its options to that one load, and later loads start clean", async (t) => {
  const { tabs, loads, ctx } = twoTabs(t);
  tabs.go();
  await until(() => loads.length === 1, { what: "tab a" });
  ctx.a.reload({ rescan: true });
  await until(() => loads.length === 2, { what: "tab a's reload" });
  assert.deepEqual(loads[1], ["a", { rescan: true }], "R2-7: reload must forward its options to the load it starts");
  tabs.switchTo("b");
  tabs.switchTo("a");
  await until(() => loads.length === 4, { what: "the tab switches" });
  assert.deepEqual(loads.slice(2), [["b", {}], ["a", {}]], "R2-7: options from one reload must not reach later loads");
});

test("R2-7: Retry after a failed reload(opts) loads again with the same options", async (t) => {
  const scope = createScope();
  t.after(() => scope.dispose());
  const loads = [];
  let fail = false;
  const tabs = prim.createTabs(scope, [["a", "A"]], "a", (tab, c) => {
    loads.push(c.opts);
    if (fail) { fail = false; throw new Error("rescan failed"); }
  });
  tabs.go();
  await until(() => loads.length === 1, { what: "the first load" });
  fail = true;
  tabs.go({ rescan: true });
  const retry = await until(() => b.button("Retry", tabs.out), { what: "the failed load's Retry" });
  retry.click();
  await until(() => loads.length === 3, { what: "the retried load" });
  assert.deepEqual(loads[2], { rescan: true }, "R2-7: Retry must repeat the failed load with its options, not a plain load");
});
