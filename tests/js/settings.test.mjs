/* Settings view (views/settings.js): the Spotify sp_dc secret field. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until } from "./support/browser.mjs";

let b;
before(async () => {
  b = await bootApp({ hash: "#/settings?tab=spotify", routes: { "/api/settings": () => ({ spotify: { connected: false, proxy: false } }) } });
});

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
