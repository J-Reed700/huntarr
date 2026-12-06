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
const GRAB = { id: "g1", title: "YouTube Music grab · want #5", status: "failed", mode: "run", kind: "huntarr", runner: "local", argv: ["python", "-m", "huntarr.cli", "yt-grab", "5"],
  meta: { exclusive: "ytmusic-grab" }, rerun: true, started_ts: 0, duration: 1, exit_code: 1, command: "huntarr yt-grab 5" };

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
