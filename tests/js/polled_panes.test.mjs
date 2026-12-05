/* Polled panes (jobs, dashboard, beets pipeline): a failed first load. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, reply } from "./support/browser.mjs";

let b, jobsDown = true;
before(async () => {
  b = await bootApp({ hash: "#/jobs", routes: {
    "/api/jobs": () => (jobsDown ? reply(500, { error: "jobs table locked" }) : { jobs: [] }),
    "/api/pulse": () => reply(500, { error: "pulse unavailable" }),
    "/api/beets/pipeline": () => reply(500, { error: "pipeline unavailable" }),
  } });
});
const pollNote = () => b.$("#view [role=status]");

async function expectRetry(message) {
  const retry = await until(() => b.button("Retry", b.$("#view")), { what: `R1-F6: a Retry for the failed first load (${message})` });
  assert.ok(b.$("#view").textContent.includes(message), `R1-F6: the load error must say why (${message})`);
  assert.equal(pollNote().hidden, true, "R1-F6: a failed first load belongs in the pane, not the 'Refresh failed' banner");
  return retry;
}

test("R1-F6: Jobs that fail their first load show the error with a Retry", async () => {
  const retry = await expectRetry("jobs table locked");
  jobsDown = false;
  retry.click();
  await until(() => /Nothing running/.test(b.$("#view").textContent), { what: "jobs after Retry" });
});

test("R1-F6: a dashboard that fails its first load shows the error with a Retry", async () => {
  await b.navigate("#/dashboard");
  await expectRetry("pulse unavailable");
});

test("R1-F6: a beets pipeline that fails its first load shows the error with a Retry", async () => {
  await b.navigate("#/beets?tab=pipeline");
  await expectRetry("pipeline unavailable");
});
