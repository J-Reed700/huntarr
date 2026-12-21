/* Settings view (views/settings.js): the Spotify tab and the System tab's connections. */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until, reply } from "./support/browser.mjs";

// /api/settings's spotify block: the readiness flags, and whether app credentials were saved in the UI
const NOT_CONNECTED = { sync_ready: false, api_ready: false, creds_saved: false, cookie_auth: false, last_sync: null, proxy: false };
// the rest of /api/settings, as far as the System tab reads it
const SYSTEM = { ytmusic: {}, slskd: {}, navidrome: {}, prowlarr: {}, audiomuse: {}, webhook: false, console: false, paths: {} };
let b, settingsDown = false, spotify = NOT_CONNECTED;
// /api/automation, as far as the Automation tab reads it, with the Gap-fill program as `gapfill` and `paused`
let gapfill = {}, paused = false;
const AUTOMATION = () => ({ apply: false, settings: {}, limits: {}, readonly: {}, programs: {
  gapfill, gapfill_candidates: 5, gapfill_paused: paused, upgrade: {}, upgrade_candidates: 0, upgrade_paused: false,
  release_watch: { followed: 0, check_hours: 24 }, playlist_hunts: 0, spotify_sync: { sync_ready: false, want_sources: [] }, prowlarr: { configured: false }, ytmusic: {} } });
before(async () => {
  b = await bootApp({ hash: "#/settings?tab=spotify", routes: {
    "/api/settings": () => (settingsDown ? reply(500, { error: "settings unavailable" }) : { ...SYSTEM, spotify }),
    "/api/spotify/spdc": () => ({ sync_ready: true, api_ready: true, user: "listener", pass_request: "queued" }),
    "/api/backups": () => ({ state_db_size: 0, beets_db_size: 0, music_scout: [], beets: [] }),
    "/api/automation": () => AUTOMATION(),
  } });
});
const spdcField = () => until(() => b.$$("#view input").find((i) => i.placeholder === "sp_dc cookie value"), { what: "sp_dc field" });

// Opens `tab` afresh against this spotify block and waits for it to paint.
async function openTab(tab, sp, ready) {
  spotify = { ...NOT_CONNECTED, ...sp };
  const n = b.calls("/api/settings").length;
  await b.navigate(`#/settings?tab=${tab}&fresh=${n}`);
  return until(() => b.calls("/api/settings").length > n && ready(), { what: `the ${tab} tab` });
}
// the tab's own status notice, not the view's poll banner
const spotifyNotice = (sp) => openTab("spotify", sp, () => b.$("#view .notice:not([role=status])"));
const view = () => b.$("#view");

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

test("X7: a linked developer app without an sp_dc cookie says sync still needs the cookie", async () => {
  const notice = await spotifyNotice({ api_ready: true, cookie_auth: false });
  assert.equal(notice.textContent, "Developer app linked — sync needs an sp_dc cookie", "X7: api_ready alone must not read as connected or as not connected");
  assert.ok(b.button("Disconnect", view()), "X7: a linked app's token can be removed");
});

test("X7: an sp_dc cookie reads as connected; no credentials at all read as not connected", async () => {
  let notice = await spotifyNotice({ sync_ready: true, api_ready: true, cookie_auth: true, last_sync: { status: "ok", requests: 3 } });
  assert.ok(notice.classList.contains("good"), "X7: sync_ready must read as connected");
  assert.equal(notice.textContent, "Connected · last sync ok (3 requests)", "X7: sync_ready is what makes Spotify connected");
  assert.ok(b.button("Disconnect", view()));
  notice = await spotifyNotice({});
  assert.equal(notice.textContent, "Not connected.");
  assert.equal(b.button("Disconnect", view()), null, "X7: nothing stored, nothing to disconnect");
});

test("X7: saved app credentials can be cleared, after a confirm, and the tab reloads", async () => {
  await spotifyNotice({});
  assert.equal(b.button("Clear saved app credentials", view()), null, "X7: nothing saved, nothing to clear");
  await spotifyNotice({ creds_saved: true });
  const cleared = [];
  b.route("/api/spotify/creds/clear", (_url, body) => { cleared.push(body); return { sync_ready: false, api_ready: false }; });
  const clear = b.button("Clear saved app credentials", view());
  assert.ok(clear, "X7: saved app credentials need a way to clear them");
  clear.click();
  const dialog = await until(() => b.$("#modal-host .modal"), { what: "the confirm" });
  const loads = b.calls("/api/settings").length;
  b.button("Clear", dialog).click();
  await until(() => cleared.length && b.calls("/api/settings").length > loads, { what: "X7: the clear and the reload" });
  assert.equal(b.calls("/api/spotify/creds/clear").at(-1).method, "POST");
});

test("X7: linking the developer app says sync still needs the cookie", async () => {
  await spotifyNotice({});
  b.route("/api/spotify/exchange", () => ({ sync_ready: false, api_ready: true, pass_request: "not_needed" }));
  const paste = b.$$("#view input").find((i) => i.placeholder.startsWith("Paste the 127.0.0.1/callback"));
  b.input(paste, "http://127.0.0.1:8888/callback?code=abc");
  const toasts = () => b.$$("#toasts .toast"), n = toasts().length;
  b.button("Connect", paste.parentNode).click();
  const t = await until(() => toasts().length > n && toasts().at(-1), { what: "the link toast" });
  assert.equal(t.textContent, "Developer app linked — sync needs an sp_dc cookie", "X7: a refresh token alone cannot sync, so the toast must not say connected");
});

test("X7: the System tab's Spotify row is green only when sync is ready", async () => {
  const row = () => b.$$("#view .svc").find((r) => r.querySelector(".nm")?.textContent === "Spotify");
  let r = await openTab("system", { api_ready: true }, row);
  assert.ok(r.querySelector(".dot").classList.contains("bad"), "X7: a developer app alone cannot sync");
  assert.equal(r.querySelector(".st").textContent, "developer app — sync needs sp_dc");
  r = await openTab("system", { sync_ready: true, api_ready: true, cookie_auth: true }, row);
  assert.ok(r.querySelector(".dot").classList.contains("ok"));
  assert.equal(r.querySelector(".st").textContent, "sp_dc cookie");
});

// Opens the Automation tab afresh with the Gap-fill program as given, and returns its card.
async function gapfillCard(counts, isPaused) {
  gapfill = counts; paused = isPaused;
  const n = b.calls("/api/automation").length;
  await b.navigate(`#/settings?tab=automation&x8=${n}`);
  return until(() => b.calls("/api/automation").length > n && b.$$("#view .card").find((c) => c.querySelector("h3")?.textContent === "Gap-fill"), { what: "the Gap-fill card" });
}
const badgeOf = (card) => card.querySelector(".badge")?.textContent;
const toasts = () => b.$$("#toasts .toast");
async function clickForToast(btn) {
  const n = toasts().length;
  btn.click();
  return (await until(() => toasts().length > n && toasts().at(-1), { what: "the toast" })).textContent;
}

test("X8: a paused program offers Resume, not Pause, even with nothing open", async () => {
  const card = await gapfillCard({ done: 3 }, true);
  assert.equal(badgeOf(card), "paused", "X8: paused is the server's flag; pausing leaves no count behind");
  assert.ok(b.button("Resume", card), "X8: a paused program can be resumed whatever its counts");
  assert.ok(!b.button("Pause", card));
  assert.ok(b.button("Clear", card), "R3-5: a paused program with nothing open still has a source to clear");
});

test("R3-5: a paused program keeps its open wants, and offers Resume and Clear, not Pause", async () => {
  const card = await gapfillCard({ wanted: 4 }, true);
  assert.equal(badgeOf(card), "paused");
  assert.ok(!b.button("Pause", card), "R3-5: a paused program with open wants was offered Pause again");
  assert.ok(b.button("Resume", card));
  assert.ok(b.button("Clear", card));
});

test("X8: a program with open wants that is not paused offers Pause, not Resume", async () => {
  const card = await gapfillCard({ wanted: 2, exhausted: 1, skipped: 4 }, false);
  assert.equal(badgeOf(card), "3 open", "X8: open is every status status.open_statuses names");
  assert.ok(b.button("Pause", card));
  assert.ok(!b.button("Resume", card), "X8: skipped wants are not a paused program");
  assert.match(card.textContent, /4 skipped/);
});

test("X8: Pause and Resume say what the server answered in paused and resumed", async () => {
  b.route("/api/automation/program", (url, body) => (body.action === "pause" ? { paused: 2 } : { resumed: 2 }));
  let card = await gapfillCard({ wanted: 2 }, false);
  assert.equal(await clickForToast(b.button("Pause", card)), "Paused gapfill: 2 wants idle");
  card = await gapfillCard({ wanted: 2 }, true);
  assert.equal(await clickForToast(b.button("Resume", card)), "Resumed gapfill: 2 wants back in the queue");
});

test("X8: a program's Clear says the shared Clear text, and a cleared program is no longer paused", async () => {
  const { CLEAR_SOURCE_EFFECT } = await b.import("_shared.js");
  const card = await gapfillCard({ wanted: 1 }, true);
  b.button("Clear", card).click();
  const dialog = await until(() => b.$("#modal-host .modal"), { what: "the Clear confirm" });
  assert.equal(dialog.querySelector("p.hint").textContent, CLEAR_SOURCE_EFFECT, "X8: every Clear says what Clear does in the one shared text");
  b.$$("#modal-host .modal input").forEach((i) => b.input(i, "gapfill"));
  b.route("/api/automation/program", () => { gapfill = { skipped: 1 }; paused = false; return { cleared: 1 }; });
  const loads = b.calls("/api/automation").length;
  assert.equal(await clickForToast(b.button("Clear", dialog)), "1 wants skipped");
  const after = await until(() => b.calls("/api/automation").length > loads
    && b.$$("#view .card").find((c) => c.querySelector("h3")?.textContent === "Gap-fill" && !b.button("Resume", c)), { what: "X8: the card reloaded out of the paused state" });
  assert.ok(badgeOf(after) !== "paused");
});
