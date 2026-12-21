/* Beets view (views/beets.js): tab load errors and the log viewer. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick, deferred, reply, facetFetchesAround } from "./support/browser.mjs";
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

const PIPELINE = { watcher: null, maintenance: {}, quarantine: {}, reports: [], schedule: [], jobs: [],
  sources: [{ name: "slskd", mode: "album", ok: true, total: 1, path: "/downloads", dirs: [{ name: "Moon Safari", mtime: 0 }] }] };
const SCRIPT = { id: "prune_orphan_rows", title: "Prune orphan rows", tier: "maint", blurb: "", dry_run: true, accepts_date: false, accepts_limit: false, last: null };
const jobTail = (url) => ({ job: { id: url.searchParams.get("id"), title: "job", status: "done", mode: "apply", kind: "script", argv: [] }, text: "", progress: {} });
const confirmed = async (label) => b.button(label, await until(() => b.$("#modal-host .modal"), { what: "the confirm" })).click();

test("R2-5: importing a download dir refreshes the facets once the import is done", async () => {
  b.route("/api/beets/pipeline", () => PIPELINE);
  b.route("/api/jobs/tail", jobTail);
  b.route("/api/beets/import", () => ({ ok: true, job: { id: "imp1", mode: "apply" } }));
  await b.navigate("#/beets?tab=pipeline&r25=import", () => b.button("Import", b.$("#view")));
  const n = await facetFetchesAround(b, async () => {
    b.button("Import", b.$("#view")).click();
    await until(() => b.calls("/api/beets/import").length, { what: "the import" });
  });
  b.overlay.closeAllOverlays();
  assert.equal(n.after, n.during + 1, "R2-5: albums an import adds must count in the genre/type facets once it is done");
});

test("R2-5: running maintenance refreshes the facets once it is done", async () => {
  b.route("/api/beets/pipeline", () => PIPELINE);
  b.route("/api/jobs/tail", jobTail);
  b.route("/api/beets/maintenance", () => ({ ok: true, job: { id: "mt1", mode: "apply" } }));
  await b.navigate("#/beets?tab=pipeline&r25=maintenance", () => b.button("Run now", b.$("#view")));
  const n = await facetFetchesAround(b, async () => {
    b.button("Run now", b.$("#view")).click();
    await confirmed("Run");
    await until(() => b.calls("/api/beets/maintenance").length, { what: "the maintenance run" });
  });
  b.overlay.closeAllOverlays();
  assert.equal(n.after, n.during + 1, "R2-5: albums maintenance prunes must leave the genre/type facets once it is done");
});

test("R2-5: applying a beets script refreshes the facets once it is done, and its dry-run does not", async () => {
  b.route("/api/beets/scripts", () => ({ scripts: [SCRIPT] }));
  b.route("/api/music-scout/commands", () => ({ commands: [] }));
  b.route("/api/jobs/tail", jobTail);
  b.route("/api/beets/scripts/run", (url, body) => ({ ok: true, job: { id: body.apply ? "real1" : "dry1", mode: body.apply ? "apply" : "dry-run" } }));
  await b.navigate("#/beets?tab=scripts&r25=script", () => b.button("Apply", b.$("#view")));
  const real = await facetFetchesAround(b, async () => {
    b.button("Apply", b.$("#view")).click();
    await confirmed("Run");
    await until(() => b.calls("/api/beets/scripts/run").length === 1, { what: "the applied run" });
  });
  b.overlay.closeAllOverlays();
  const dry = await facetFetchesAround(b, async () => {
    b.button("Dry-run", b.$("#view")).click();
    await until(() => b.calls("/api/beets/scripts/run").length === 2, { what: "the dry-run" });
  });
  b.overlay.closeAllOverlays();
  assert.equal(real.after, real.during + 1, "R2-5: rows an applied script removes must leave the genre/type facets once it is done");
  assert.equal(dry.after, dry.during, "R2-5: a dry-run changes nothing, so the facets must stay cached");
});

test("a Music Scout command leaves out an optional number left blank", async () => {
  const SEED = { name: "seed-gaps", title: "music-scout seed-gaps", blurb: "", flags: ["--dry-run"], ints: { "--seed-limit": [0, 5000], "--min-missing": [1, 50] } };
  b.route("/api/beets/scripts", () => ({ scripts: [] }));
  b.route("/api/music-scout/commands", () => ({ commands: [SEED] }));
  b.route("/api/jobs/tail", jobTail);
  b.route("/api/music-scout/run", () => ({ ok: true, job: { id: "h1", mode: "run" } }));
  await b.navigate("#/beets?tab=scripts&cli=1", () => /music-scout seed-gaps/.test(b.$("#view").textContent));
  const field = (name) => b.$$("#view input").find((el) => (el.getAttribute("placeholder") || "").startsWith(name));
  b.input(field("seed-limit"), "10");
  b.button("Run", b.$("#view")).click();
  await until(() => b.calls("/api/music-scout/run").length, { what: "the Music Scout run" });
  b.overlay.closeAllOverlays();
  assert.deepEqual(b.calls("/api/music-scout/run")[0].body.ints, { "--seed-limit": 10 }, "a blank --min-missing went out as 0, which the server refuses");
});

test("R3-8: a beets run refreshes the facets when the server says it applies, not when it was asked to", async () => {
  const { confirmBeetsRun } = await b.import("_primitives.js");
  for (const [mode, refreshed] of [["run", false], ["apply", true]]) {
    b.route("/api/beets/run", () => ({ ok: true, job: { id: `r8-${mode}`, mode } }));
    const n = await facetFetchesAround(b, () => confirmBeetsRun({ raw: "ls", apply: true }));
    assert.equal(n.after, n.during + (refreshed ? 1 : 0), `R3-8: a ${mode} job ${refreshed ? "must" : "must not"} refresh the facets`);
  }
});

test("beets pipeline/scripts fall back to queued_ts and toast queued status on Merge/Maintenance", async () => {
  const recentQueued = { id: "rq1", title: "Queued Maintenance", status: "queued", mode: "apply", started_ts: 0, queued_ts: Math.floor(Date.now() / 1000) - 30, duration: 0 };
  b.route("/api/beets/pipeline", () => ({ ...PIPELINE, jobs: [recentQueued] }));
  b.route("/api/jobs/tail", (url) => ({ job: { id: url.searchParams.get("id"), title: "job", status: "queued", queue_position: 2, queued_ts: 1_700_000_000, argv: [] }, text: "", progress: {} }));
  b.route("/api/beets/smart_merge", () => ({ ok: true, queued: true, job: { id: "smq1", status: "queued", queue_position: 2, mode: "dry-run" } }));
  b.route("/api/beets/maintenance", () => ({ ok: true, queued: true, job: { id: "mtq1", status: "queued", queue_position: 3, mode: "apply" } }));

  await b.navigate("#/beets?tab=pipeline&q3b=1", () => /Queued Maintenance/.test(b.$("#view").textContent));
  assert.ok(!b.$("#view").textContent.includes("never · 0s"), "Recent jobs must not render 'never · 0s' for queued jobs");

  b.button("Merge…", b.$("#view")).click();
  await until(() => /Merge dry-run queued \(#2\)/.test(b.$("#toasts").textContent), { what: "queued merge toast" });
  b.overlay.closeAllOverlays();
  await tick(5);

  b.button("Run now", b.$("#view")).click();
  await confirmed("Run");
  await until(() => /Maintenance queued \(#3\)/.test(b.$("#toasts").textContent), { what: "queued maintenance toast" });
  b.overlay.closeAllOverlays();
  await tick(5);

  const scriptQueued = { ...SCRIPT, last: { id: "sq1", status: "cancelled", started_ts: 0, queued_ts: Math.floor(Date.now() / 1000) - 10 } };
  b.route("/api/beets/scripts", () => ({ scripts: [scriptQueued] }));
  b.route("/api/music-scout/commands", () => ({ commands: [] }));
  await b.navigate("#/beets?tab=scripts&q3b=2", () => /Prune orphan rows/.test(b.$("#view").textContent));
  assert.ok(!b.$("#view").textContent.includes("never"), "Scripts last run must fall back to queued_ts when started_ts is 0");
});

test("Quarantine reason pane shows inline error with Retry when entries fetch fails", async () => {
  let failEntries = true;
  b.route("/api/beets/quarantine", () => ({ ok: true, total: 2, buckets: [{ name: "2026-12-10", total: 2, reasons: [{ name: "unverified", count: 2 }] }] }));
  b.route("/api/beets/quarantine/entries", () => (failEntries ? reply(504, { error: "quarantine timed out" }) : { total: 1, container_path: "/merged/quarantine/2026-12-10/unverified", entries: [{ name: "Album A", is_dir: true, audio: 10, mtime: 1700000000, reason_txt: "no match" }] }));

  await b.navigate("#/beets?tab=quarantine&qerr=1", () => /unverified/.test(b.$("#view").textContent));
  const reasonNode = b.$$("#view .tree .kids .node").find((n) => n.textContent.includes("unverified"));
  reasonNode.click();

  await until(() => b.$("#view .notice.bad"), { what: "quarantine entries error notice" });
  assert.match(b.$("#view .notice.bad").textContent, /quarantine timed out/);
  assert.equal(b.$$("#view .spread .skel").length, 0, "error must clear the loading skeleton");

  failEntries = false;
  b.button("Retry", b.$("#view .notice.bad")).click();
  await until(() => /Album A/.test(b.$("#view").textContent), { what: "quarantine entries after retry" });
});
