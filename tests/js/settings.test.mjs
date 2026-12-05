/* Settings view (views/settings.js): the Spotify tab. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, reply } from "./support/browser.mjs";

let b, settingsDown = false;
before(async () => {
  b = await bootApp({ hash: "#/settings?tab=spotify", routes: {
    "/api/settings": () => (settingsDown ? reply(500, { error: "settings unavailable" }) : { spotify: { connected: false, proxy: false } }),
    "/api/spotify/spdc": () => ({ ok: true, user: "listener" }),
  } });
});
const spdcField = () => until(() => b.$$("#view input").find((i) => i.placeholder === "sp_dc cookie value"), { what: "sp_dc field" });

test("UI-14: the sp_dc cookie field is masked and has a reveal toggle", async () => {
  const inp = await until(() => b.$$("#view input").find((i) => i.placeholder === "sp_dc cookie value"), { what: "sp_dc field" });
  assert.equal(inp.type, "password", "UI-14: the sp_dc secret must be a password field");
  const toggle = b.$$("#view button").find((x) => x.getAttribute("aria-controls") === inp.id && inp.id);
  assert.ok(toggle, "UI-14: the sp_dc field needs a reveal toggle");
  assert.equal(toggle.getAttribute("aria-pressed"), "false");
  toggle.click();
  assert.equal(inp.type, "text");
  assert.equal(toggle.getAttribute("aria-pressed"), "true");
  toggle.click();
  assert.equal(inp.type, "password");
});

test("R1-F7: a tab that reloads after an action shows a failed reload in place, with a Retry", async () => {
  const before = await spdcField();
  b.input(before, "AQ-cookie");
  settingsDown = true;
  b.button("Connect", b.$("#view")).click();
  const retry = await until(() => b.button("Retry", b.$("#view")), { what: "R1-F7: the failed reload's Retry" });
  assert.match(b.$("#view").textContent, /settings unavailable/);
  settingsDown = false;
  retry.click();
  await spdcField();
});
