/* Boots the real SPA (music_scout/web/static/app.js) inside the fake DOM: installs
   window/document/location/history/localStorage/fetch globals, builds the
   index.html shell, and answers API calls from per-test route handlers.
   One app instance per test file (ES modules are cached per process). */
import assert from "node:assert/strict";
import { inspect } from "node:util";
import { FakeDocument, FakeElement, FakeNode, FakeEvent, FakeEventTarget } from "./dom.mjs";

const realSetTimeout = globalThis.setTimeout;
const SHELL_IDS = ["sidebar", "nav", "side-status", "main", "topbar", "crumbs", "search-btn", "top-actions", "top-status", "view", "tabbar", "selbar", "drawer-host", "modal-host", "toasts", "palette"];
export const APP_URL = new URL("../../../music_scout/web/static/app.js", import.meta.url).href;
export const VIEWS_URL = new URL("../../../music_scout/web/static/views/", import.meta.url).href;
const OVERLAY_URL = new URL("../../../music_scout/web/static/core/overlay.js", import.meta.url).href;
const STATUS_URL = new URL("../../../music_scout/web/static/core/status.js", import.meta.url).href;

export const ADMIN = { username: "admin1", display: "Admin", role: "admin", must_change_pw: false };
export const STATUS = { counts: {}, open_statuses: ["wanted", "grabbed", "exhausted"], heartbeat: null, interval: 60, apply: false, jobs_running: 0, jobs: [], console: true, storage: null, spotify: null };

/** A response with an explicit status: `reply(500, { error: "boom" })`. */
export const reply = (status, body = {}) => ({ __reply: true, status, body });

/** A promise the test resolves later, for ordering in-flight requests. */
export function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

export const tick = (ms = 0) => new Promise((r) => realSetTimeout(r, ms));

/** Identity check for fake nodes. assert.equal would diff the whole circular
    document graph on failure (assert ignores custom inspectors), which hangs. */
export function sameNode(actual, expected, message) {
  if (actual !== expected) throw new assert.AssertionError({ message: `${message} (got ${inspect(actual)}, want ${inspect(expected)})` });
}

/** Polls `cond` until truthy (returns its value) or fails after `ms`. */
export async function until(cond, { ms = 1500, what = "condition" } = {}) {
  const t0 = Date.now();
  for (;;) {
    const v = cond();
    if (v) return v;
    if (Date.now() - t0 > ms) throw new Error(`timed out waiting for ${what}`);
    await tick(5);
  }
}

/** Starts a job with `start`, lets it finish, and counts the genre/type facet
    fetches while it runs and after it is done. */
export async function facetFetchesAround(b, start) {
  const result = deferred();
  b.route("/api/library/job_result", () => result.promise);
  b.route("/api/library/genres", () => ({ genres: [], types: [] }));   // a failed fetch is never cached
  const facets = await b.import("_filters.js");
  await facets.genreOptions();
  const fetches = () => b.calls("/api/library/genres").length;
  await start();
  await facets.genreOptions();                   // a view drawn while the job runs
  const during = fetches();
  result.resolve({ job: { status: "done", exit_code: 0 }, result: null });
  await tick(20);
  await facets.genreOptions();
  return { during, after: fetches() };
}

class FakeStorage {
  constructor(init = {}) { this.map = new Map(Object.entries(init)); }
  get length() { return this.map.size; }
  key(i) { return [...this.map.keys()][i] ?? null; }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) { this.map.set(k, String(v)); }
  removeItem(k) { this.map.delete(k); }
  clear() { this.map.clear(); }
}

function defineGlobal(name, value) {
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true, enumerable: true });
}

/**
 * Installs the fake browser and imports app.js.
 * routes: { "/api/path": (url: URL, body, init) => json | reply(...) | Promise }
 */
export async function bootApp({ hash = "#/dashboard", routes = {}, storage = {}, me = ADMIN, status = STATUS } = {}) {
  const document = new FakeDocument();
  const window = new FakeEventTarget();
  document.defaultView = window;
  const app = document.createElement("div"); app.id = "app";
  document.body.appendChild(app);
  for (const id of SHELL_IDS) { const el = document.createElement(id === "search-btn" ? "button" : "div"); el.id = id; app.appendChild(el); }

  // history + location: a same-document session history with hash navigation
  const ORIGIN = "http://music-scout.test";
  const entries = [{ url: ORIGIN + "/" + hash, state: null }];
  let index = 0;
  const hashOf = (url) => { const i = url.indexOf("#"); return i < 0 ? "" : url.slice(i); };
  const fire = (type, init) => realSetTimeout(() => window.dispatchEvent(new FakeEvent(type, init)), 0);
  const location = {
    get href() { return entries[index].url; },
    get hash() { return hashOf(entries[index].url); },
    set hash(v) {
      const h = v.startsWith("#") ? v : "#" + v;
      if (h === this.hash) return;
      entries.splice(index + 1); entries.push({ url: ORIGIN + "/" + h, state: null }); index++;
      fire("hashchange");
    },
    origin: ORIGIN, pathname: "/", search: "",
    reloads: 0,
    reload() { this.reloads++; },
  };
  const history = {
    get state() { return entries[index].state; },
    get length() { return entries.length; },
    get index() { return index; },
    pushState(state, _t, url) { entries.splice(index + 1); entries.push({ url: url ? new URL(url, entries[index].url).href : entries[index].url, state }); index++; },
    replaceState(state, _t, url) { entries[index] = { url: url ? new URL(url, entries[index].url).href : entries[index].url, state }; },
    // one popstate for the whole jump, counted from where history is when
    // the jump lands, as a browser does
    go(n) {
      realSetTimeout(() => {
        const target = Math.max(0, Math.min(entries.length - 1, index + n));
        if (target === index) return;
        const before = hashOf(entries[index].url);
        index = target;
        window.dispatchEvent(new FakeEvent("popstate", { state: entries[index].state }));
        if (hashOf(entries[index].url) !== before) window.dispatchEvent(new FakeEvent("hashchange"));
      }, 0);
    },
    back() { this.go(-1); },
  };

  const localStorage = new FakeStorage(storage);
  const requests = [];
  const table = { ...routes };
  const builtin = {
    "/api/auth/me": () => (me ? { user: me, roles: ["viewer", "operator", "admin"] } : { setup_required: true }),
    "/api/status": () => status,
  };
  async function fetch(path, init = {}) {
    const url = new URL(path, ORIGIN);
    const body = init.body ? JSON.parse(init.body) : undefined;
    requests.push({ method: init.method || "GET", path: url.pathname, url, headers: { ...(init.headers || {}) }, body });
    const handler = table[url.pathname] || builtin[url.pathname];
    let out = handler ? await handler(url, body, init) : reply(404, { error: `no test route for ${url.pathname}` });
    if (!(out && out.__reply)) out = reply(200, out ?? {});
    return { ok: out.status >= 200 && out.status < 300, status: out.status, text: async () => JSON.stringify(out.body) };
  }

  // App timers are unref'd so a finished test file can exit with polls pending.
  const unref = (t) => { t?.unref?.(); return t; };
  const appSetTimeout = (fn, ms, ...a) => unref(realSetTimeout(fn, ms, ...a));
  const realSetInterval = globalThis.setInterval;
  const appSetInterval = (fn, ms, ...a) => unref(realSetInterval(fn, ms, ...a));

  defineGlobal("document", document);
  defineGlobal("window", window);
  defineGlobal("location", location);
  defineGlobal("history", history);
  defineGlobal("localStorage", localStorage);
  defineGlobal("fetch", fetch);
  defineGlobal("Node", FakeNode);
  defineGlobal("Element", FakeElement);
  defineGlobal("MutationObserver", class { observe() {} disconnect() {} });
  defineGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  defineGlobal("setTimeout", appSetTimeout);
  defineGlobal("setInterval", appSetInterval);
  window.scrollTo = () => {};
  window.open = () => null;
  // a browser reports unhandled rejections as an event instead of crashing
  process.on("unhandledRejection", (reason) => window.dispatchEvent(new FakeEvent("unhandledrejection", { reason })));

  const mod = await import(APP_URL);
  const browser = {
    app: mod, overlay: await import(OVERLAY_URL), status: await import(STATUS_URL), document, window, location, history, localStorage, requests,
    route(path, handler) { table[path] = handler; },
    /** Requests to `path`, optionally only those made after index `since`. */
    calls(path, since = 0) { return requests.slice(since).filter((r) => r.path === path); },
    $(sel) { return document.querySelector(sel); },
    $$(sel) { return document.querySelectorAll(sel); },
    text(el = document.body) { return el.textContent; },
    async navigate(h, ready) { location.hash = h; await tick(); if (ready) await until(ready, { what: `view for ${h}` }); },
    key(target, key, extra = {}) { const ev = new FakeEvent("keydown", { bubbles: true, key, ...extra }); target.dispatchEvent(ev); return ev; },
    input(el, value) { el.value = value; el.dispatchEvent(new FakeEvent("input", { bubbles: true })); },
    change(el, value) { el.value = value; el.dispatchEvent(new FakeEvent("change", { bubbles: true })); },
    submit(form) { const ev = new FakeEvent("submit", { bubbles: true }); form.dispatchEvent(ev); return ev; },
    button(label, root = document) { return root.querySelectorAll("button").find((b) => b.textContent.trim() === label) || null; },
    import(view) { return import(new URL(view, VIEWS_URL).href); },
  };
  await until(() => document.querySelector("#view .view-host") || document.querySelector(".gate"), { what: "app boot" });
  return browser;
}
