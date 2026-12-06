/* Jobs view (views/jobs.js): a link straight to one job. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, tick } from "./support/browser.mjs";

let b;
before(async () => {
  b = await bootApp({ hash: "#/jobs?id=j1", routes: {
    "/api/jobs": () => ({ jobs: [] }),
    "/api/jobs/tail": (url) => ({ job: { id: url.searchParams.get("id"), title: "job", status: "ok", mode: "apply", kind: "beet", runner: "local", argv: [] }, text: "", progress: {} }),
  } });
});

test("a #/jobs?id= link opens a drawer that closes and stays closed", async () => {
  const open = () => b.$$("#drawer-host .drawer");
  await until(() => open().length === 1, { what: "job drawer" });
  assert.equal(b.location.hash, "#/jobs", "the job id stays in the address after the drawer opened");
  open()[0].querySelector("[aria-label=Close]").click();
  await tick(20);
  assert.equal(open().length, 0, "closing the drawer re-ran the link and opened it again");
  assert.equal(b.location.hash, "#/jobs");
});
