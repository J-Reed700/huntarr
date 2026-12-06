/* Beets console command history (views/beets.js) is private to the signed-in user. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until } from "./support/browser.mjs";
import { COMMANDS } from "./support/fixtures.mjs";

let b;
before(async () => {
  b = await bootApp({
    hash: "#/beets?tab=console",
    storage: { beet_hist: JSON.stringify([{ cmd: "beet ls other-users-secret", ts: 1 }]) },
    routes: { "/api/beets/commands": () => COMMANDS },
  });
  await until(() => b.$("#view select[aria-label='beet command']"), { what: "console" });
});
const holding = (text) => [...b.localStorage.map.keys()].filter((k) => (b.localStorage.getItem(k) || "").includes(text));

test("UI-11: the console does not show history left by another account", () => {
  assert.doesNotMatch(b.$("#view").textContent, /other-users-secret/, "UI-11: beet history is shared across accounts on one browser");
  assert.deepEqual(holding("other-users-secret"), [], "UI-11: the unscoped legacy beet_hist must be dropped");
});

test("UI-11: command history is stored per user", async () => {
  b.route("/api/beets/run", () => ({ ok: true, quick: true, argv: ["ls", "moon"], output: "", exit_code: 0 }));
  b.input(b.$$("#view input").find((i) => /query/i.test(i.placeholder)), "moon");
  b.button("Run (inline)").click();
  await until(() => /beet ls moon/.test(b.$("#view").textContent), { what: "history entry" });
  const keys = holding("beet ls moon");
  assert.equal(keys.length, 1);
  assert.match(keys[0], /admin1/, "UI-11: beet history must be keyed by the signed-in user");
});

test("UI-11: signing out clears this user's command history", async () => {
  b.route("/api/auth/logout", () => ({ ok: true }));
  await b.app.logout();
  assert.deepEqual(holding("beet ls moon"), [], "UI-11: beet history must be cleared on sign-out");
  assert.equal(b.location.reloads, 1);
});
