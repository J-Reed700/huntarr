/* Jobs view (views/jobs.js): a link straight to one job. */
import { test, before, afterEach } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick } from "./support/browser.mjs";

let b;
before(async () => {
  b = await bootApp({ hash: "#/jobs?id=j1", routes: {
    "/api/jobs": () => ({ jobs: [] }),
    "/api/jobs/tail": (url) => ({ job: { id: url.searchParams.get("id"), title: "job", status: "ok", mode: "apply", kind: "beet", runner: "local", argv: [] }, text: "", progress: {} }),
  } });
});
afterEach(() => b.overlay.closeAllOverlays());   // a failed test must not leave a job drawer polling

test("a #/jobs?id= link opens a drawer that closes and stays closed", async () => {
  const open = () => b.$$("#drawer-host .drawer");
  await until(() => open().length === 1, { what: "job drawer" });
  assert.equal(b.location.hash, "#/jobs", "the job id stays in the address after the drawer opened");
  open()[0].querySelector("[aria-label=Close]").click();
  await tick(20);
  assert.equal(open().length, 0, "closing the drawer re-ran the link and opened it again");
  assert.equal(b.location.hash, "#/jobs");
});

const MERGE_DRY_RUN = { id: "m1", title: "Smart-merge Album", status: "ok", mode: "dry-run", kind: "script", runner: "beets", argv: ["python", "smart_merge_import.py", "/downloads/Album"],
  meta: { script: "smart_merge", dir: "/downloads/Album", source: "downloads", dirname: "Album" }, rerun: true, started_ts: 0, duration: 1, exit_code: 0, command: "smart_merge_import.py /downloads/Album" };
const GRAB = { id: "g1", title: "YouTube Music grab · want #5", status: "failed", mode: "run", kind: "music_scout", runner: "local", argv: ["python", "-m", "music_scout.cli", "yt-grab", "5"],
  meta: { exclusive: "ytmusic-grab" }, rerun: true, started_ts: 0, duration: 1, exit_code: 1, command: "music-scout yt-grab 5" };

for (const [label, job, apply] of [["Run for real", MERGE_DRY_RUN, true], ["Re-run", GRAB, false]]) {
  test(`${label} on a ${job.meta.script || job.argv[3]} job asks the server to run that job again`, async () => {
    b.route("/api/jobs/tail", (url) => {
      const id = url.searchParams.get("id");
      return { job: id === job.id ? job : { id, title: "job", status: "running", argv: [] }, text: "", progress: {} };
    });
    b.route("/api/jobs/rerun", () => ({ ok: true, job: { id: "again1", mode: apply ? "apply" : "run" } }));
    const since = b.requests.length;
    const { openJob } = await b.import("_jobs_drawer.js");
    openJob(job.id);
    (await until(() => b.button(label, b.$("#drawer-host")), { what: "the job drawer" })).click();
    await until(() => b.calls("/api/jobs/tail", since).some((c) => c.url.searchParams.get("id") === "again1"), { what: "the new run's drawer" });
    assert.deepEqual(b.calls("/api/jobs/rerun", since).map((c) => c.body), [{ id: job.id, apply }]);
    b.overlay.closeAllOverlays();
    await tick(5);
  });
}

test("a job the server will not run again offers no Re-run", async () => {
  const REMOVAL = { id: "lib1", title: "Remove Album", status: "ok", mode: "apply", kind: "library", runner: "local", argv: [], meta: {}, rerun: false, started_ts: 0, duration: 1, exit_code: 0, command: "" };
  b.route("/api/jobs/tail", () => ({ job: REMOVAL, text: "", progress: {} }));
  const { openJob } = await b.import("_jobs_drawer.js");
  openJob(REMOVAL.id);
  const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes("library") && b.$("#drawer-host .drawer"), { what: "the job drawer" });
  assert.ok(!b.button("Re-run", drawer), "a removal is one job, not a command; the server refuses to run it again");
  b.overlay.closeAllOverlays();
});

test("queued job drawer shows queue position, hides Kill/Re-run, polls until ok, and supports Cancel", async () => {
  let state = {
    id: "q1",
    title: "Remove Air",
    status: "queued",
    queue_position: 2,
    queued_ts: 1_700_000_000,
    started_ts: 0,
    duration: 0,
    mode: "apply",
    kind: "script",
    runner: "beets",
    argv: ["sh", "prune.sh"],
    rerun: true,
    command: "prune.sh",
  };
  b.route("/api/jobs/tail", () => ({ job: state, text: "", progress: {} }));
  b.route("/api/jobs/cancel", (url, body) => {
    state = { ...state, status: "cancelled", queue_position: null };
    return { ok: true, id: body.id, cancelled: true, signal: null };
  });
  const { openJob } = await b.import("_jobs_drawer.js");
  openJob("q1");
  const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes("position #2") && b.$("#drawer-host .drawer"), { what: "queued job drawer" });
  assert.ok(b.button("Cancel", drawer), "queued job must allow Cancel");
  assert.ok(!b.button("Kill", drawer), "queued job must not offer SIGKILL");
  assert.ok(!b.button("Re-run", drawer), "queued job must not offer Re-run while active");
  b.button("Cancel", drawer).click();
  await until(() => drawer.textContent.includes("cancelled"), { what: "cancelled update in drawer" });
  assert.equal(b.calls("/api/jobs/cancel").at(-1).body.id, "q1");
  b.overlay.closeAllOverlays();
  await tick(5);
});

test("jobs view renders dedicated Queued section with position and Cancel + Queued/Cancelled filters", async () => {
  const QUEUED = { id: "q2", title: "Modify Artist", status: "queued", queue_position: 1, queued_ts: 1_700_000_000, started_ts: 0, duration: 0, kind: "beet", mode: "apply", command: "beet modify -y artist:Air" };
  const RUNNING = { id: "r1", title: "Remove Old", status: "running", queue_position: null, queued_ts: 0, started_ts: 1_700_000_010, duration: 5, kind: "library", mode: "apply", command: "remove" };
  const DONE = { id: "c1", title: "Cancelled Run", status: "cancelled", queue_position: null, queued_ts: 1_700_000_000, started_ts: 0, duration: 0, kind: "library", mode: "apply", command: "remove" };
  let rows = [QUEUED, RUNNING, DONE];
  b.route("/api/jobs", (url) => {
    const st = url.searchParams.get("status");
    return { jobs: st ? rows.filter((j) => j.status === st) : rows, running: 1 };
  });
  b.route("/api/jobs/cancel", () => {
    rows = rows.map((j) => j.id === "q2" ? { ...j, status: "cancelled", queue_position: null } : j);
    return { ok: true, id: "q2", cancelled: true, signal: null };
  });
  await b.navigate("#/jobs?queued_test=1", () => /Queued \(1\)/.test(b.$("#view").textContent));
  const viewText = b.$("#view").textContent;
  assert.ok(viewText.includes("Queued (1)"), "dedicated Queued section missing");
  assert.ok(viewText.includes("Position #1 in queue"), "queue position missing");
  assert.ok(viewText.includes("Running (1)"), "Running section missing");
  assert.ok(b.$$("#view .chip").some((c) => c.textContent === "Queued"), "Queued filter chip missing");
  assert.ok(b.$$("#view .chip").some((c) => c.textContent === "Cancelled"), "Cancelled filter chip missing");
  // Cancel queued job via row button -> refreshes out of Queued section
  const queuedCancel = b.button("Cancel", b.$("#view"));
  assert.ok(queuedCancel);
  queuedCancel.click();
  await until(() => !b.$("#view").textContent.includes("Position #1 in queue"), { what: "queued job cancelled in jobs list" });
});

test("starting job offers neither Cancel nor Kill in jobs view or drawer", async () => {
  const STARTING = { id: "st1", title: "Spawning Job", status: "starting", queue_position: null, queued_ts: 1_700_000_000, started_ts: 1_700_000_010, duration: 0, kind: "beet", mode: "apply", rerun: true, command: "beet ls" };
  b.route("/api/jobs", () => ({ jobs: [STARTING], running: 1 }));
  b.route("/api/jobs/tail", () => ({ job: STARTING, text: "", progress: {} }));
  await b.navigate("#/jobs?starting_test=1", () => /Spawning Job/.test(b.$("#view").textContent));
  assert.ok(!b.button("Cancel", b.$("#view")), "starting job row must not show Cancel");
  const { openJob } = await b.import("_jobs_drawer.js");
  openJob("st1");
  const drawer = await until(() => b.$("#drawer-host .drawer")?.textContent.includes("Spawning Job") && b.$("#drawer-host .drawer"), { what: "starting job drawer" });
  assert.ok(drawer.textContent.includes("starting…"));
  assert.ok(!b.button("Cancel", drawer), "starting job drawer must not show Cancel");
  assert.ok(!b.button("Kill", drawer), "starting job drawer must not show Kill");
  assert.ok(!b.button("Re-run", drawer), "starting job drawer must not show Re-run");
  b.overlay.closeAllOverlays();
  await tick(5);
});
