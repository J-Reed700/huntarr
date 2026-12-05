/* Beets view (views/beets.js): tab load errors and the log viewer. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, deferred, reply } from "./support/browser.mjs";
import { COMMANDS } from "./support/fixtures.mjs";

let b, commandsFail = true;
before(async () => {
  b = await bootApp({
    hash: "#/beets?tab=console",
    routes: { "/api/beets/commands": () => (commandsFail ? reply(500, { error: "docker socket missing" }) : COMMANDS) },
  });
});

test("UI-4: a failed tab load shows an inline error with a Retry button", async () => {
  await until(() => b.calls("/api/beets/commands").length, { what: "commands load" });
  const retry = await until(() => b.button("Retry", b.$("#view")), { what: "Retry button" }).catch(() => null);
  assert.ok(retry, "UI-4: the failed console tab left a blank pane instead of an inline error with Retry");
  assert.match(b.$("#view").textContent, /docker socket missing/);
  commandsFail = false;
  retry.click();
  await until(() => b.$("#view select[aria-label='beet command']"), { what: "console after retry" });
});

test("UI-9: switching logs while a fetch is in flight never paints the old log", async () => {
  const fetches = [];
  b.route("/api/beets/logs", (url) => {
    if (!url.searchParams.get("name")) return { sources: ["beets-watcher", "beets-maintenance"] };
    const d = deferred(); fetches.push({ name: url.searchParams.get("name"), d }); return d.promise;
  });
  await b.navigate("#/beets?tab=logs");
  await until(() => fetches.length === 1, { what: "first log fetch" });
  const pick = b.$$("#view select").find((s) => s.querySelector("option[value=beets-maintenance]"));
  b.change(pick, "beets-maintenance");
  await until(() => fetches.length === 2, { what: "second log fetch" });
  assert.equal(fetches[1].name, "beets-maintenance");
  fetches[1].d.resolve({ text: "maintenance line" });
  await tick(5);
  fetches[0].d.resolve({ text: "watcher line" });
  await tick(5);
  const log = b.$("#view pre.log").textContent;
  assert.doesNotMatch(log, /watcher line/, "UI-9: the old log's late response was painted into the new log");
  assert.match(log, /maintenance line/);
});

test("R1-F7: the quarantine \u21bb rescans once, through the tab's own reload", async () => {
  b.route("/api/beets/quarantine", () => ({ ok: true, total: 1, buckets: [{ name: "2026-12-01", total: 1, reasons: [{ name: "unverified", count: 1 }] }] }));
  const scans = () => b.calls("/api/beets/quarantine").map((c) => c.url.searchParams.get("refresh"));
  const tabs = await until(() => b.$("#view .tabs"), { what: "the beets tabs" });
  b.button("Quarantine", tabs).click();
  const rescan = await until(() => b.button("\u21bb", b.$("#view")), { what: "the rescan button" });
  rescan.click();
  await until(() => scans().length === 2 && b.button("\u21bb", b.$("#view")) !== rescan && b.button("\u21bb", b.$("#view")), { what: "the rescan to paint" });
  b.button("Logs", tabs).click();
  b.button("Quarantine", tabs).click();
  await until(() => scans().length === 3, { what: "the next visit" });
  assert.deepEqual(scans(), ["0", "1", "0"], "R1-F7: \u21bb must rescan once; the next load must not");
});
