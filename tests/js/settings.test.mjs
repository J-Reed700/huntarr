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
  const inp = await spdcField();
  assert.equal(inp.type, "password", "UI-14: the sp_dc secret must be a password field");
  assert.equal(inp.getAttribute("autocomplete"), "new-password", "R1-F17: a pasted secret must not be offered saved passwords");
  const toggle = b.$$("#view button").find((x) => x.getAttribute("aria-controls") === inp.id && inp.id);
  assert.ok(toggle, "UI-14: the sp_dc field needs a reveal toggle");
  assert.equal(toggle.textContent, "Show");
  toggle.click();
  assert.equal(inp.type, "text");
  assert.equal(toggle.textContent, "Hide", "R1-F17: the toggle must say what it will do next");
  assert.equal(toggle.hasAttribute("aria-pressed"), false, "R1-F17: a Show/Hide label already carries the state; aria-pressed on top announces it twice");
  toggle.click();
  assert.equal(inp.type, "password");
  assert.equal(toggle.textContent, "Show");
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

test("R1-F17: each mount of the sp_dc field gets its own id", async () => {
  const first = await spdcField();
  await b.navigate("#/settings?tab=spotify&again=1", () => b.$$("#view input").find((i) => i.placeholder === "sp_dc cookie value" && i !== first));
  const second = b.$$("#view input").find((i) => i.placeholder === "sp_dc cookie value");
  assert.notEqual(second.id, first.id, "R1-F17: the sp_dc field reuses a fixed global id");
  assert.equal(b.$$("#view button").filter((x) => x.getAttribute("aria-controls") === second.id).length, 1);
});

test("R1-F18: only an http(s) Spotify approval URL is opened", async () => {
  const opened = [];
  b.window.open = (url) => { opened.push(url); return null; };
  const approve = () => b.button("Open Spotify approval…", b.$("#view"));
  await until(approve, { what: "approval button" });
  b.route("/api/spotify/auth_url", () => ({ url: "javascript:alert(document.cookie)" }));
  approve().click();
  const refused = () => /approval URL/.test(b.$("#toasts").textContent);
  await until(() => opened.length || refused(), { what: "the approval click to settle" });
  assert.deepEqual(opened, [], "R1-F18: a javascript: approval URL was handed to window.open");
  assert.ok(refused(), "R1-F18: the refusal must say why");
  b.route("/api/spotify/auth_url", () => ({ url: "https://accounts.spotify.com/authorize?x=1" }));
  approve().click();
  await until(() => opened.length, { what: "the https approval URL opens" });
  assert.equal(opened[0], "https://accounts.spotify.com/authorize?x=1");
});
