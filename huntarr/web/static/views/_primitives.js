/* Shared UI primitives, badges, tabs, inputs, and job-waiter helper. */
import { api, h, clear, mount, fmt, confirm, cover, artUrl, libArtUrl, sel, setQuery, loadError, sessionScope } from "../app.js";
import { isOpen } from "../core/status.js";
import { toast } from "../core/toast.js";
import { invalidateFacetCache } from "./_filters.js";

export const quoteArg = (a) => (a === "" || /[\s"'\\]/.test(a)) ? JSON.stringify(a) : a;
export const coverArtUrl = (a) => {
  const id = a?.album_id || a?.id;
  if (a?.has_art && id) return libArtUrl(id);
  if (a?.rgid) return artUrl(a.rgid);
  return id ? libArtUrl(id) : "";
};
export function coverArt(a, opts = {}) {
  const id = a?.album_id || a?.id;
  const rg = a?.rgid || "";
  if (id) return cover(libArtUrl(id), { ...opts, fallbackSrc: rg ? artUrl(rg) : "" });
  return cover(rg ? artUrl(rg) : "", opts);
}

export function statCard(k, v, d, hrefOrClick, cls = "") {
  const attrs = typeof hrefOrClick === "function" ? { class: "stat " + cls, onClick: hrefOrClick } : { class: "stat " + cls, href: hrefOrClick };
  return h(typeof hrefOrClick === "function" ? "div" : "a", attrs, h("div", { class: "k" }, k), h("div", { class: "v" }, v), d ? h("div", { class: "d" }, d) : null);
}

export function debouncedInput(scope, { placeholder = "", value = "", delay = 300, cls = "input", type = "search", onInput, style, ...rest } = {}) {
  let timer = null;
  scope.onCleanup(() => clearTimeout(timer));
  const inp = h("input", { class: cls, type, placeholder, value, enterkeyhint: "search", style, ...rest });
  inp.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => onInput(inp.value.trim()), delay); });
  return inp;
}

// Returns run(opts): each call disposes the previous run's child of `parent`
// and runs load(child, reload, opts) in a fresh one, so only the latest load
// can paint or poll. reload(opts) runs it again, unless that load's child is
// already gone; opts reach that one load only. A load that throws leaves the
// error in `out` with a Retry that runs again with the same opts.
export function scopedLoader(parent, out, load) {
  let current = null;
  const run = async (opts = {}) => {
    current?.dispose();
    const s = current = parent.child();
    const reload = (next) => { if (s.alive()) run(next); };
    try { await load(s, reload, opts); }
    catch (e) { if (s.alive()) mount(out, loadError(e, () => run(opts))); }
  };
  return run;
}

// defs: [key, label, ownedQueryKeys?]. Each tab owns the query keys it reads,
// and switching tabs drops every owned key, so one tab's filters never leak
// into another. onSwitch(tab, { out, scope, reload, opts }) runs in a child
// scope that dies when the tab is left or the view goes; reload(opts) loads
// that tab afresh, handing it opts.
export function createTabs(scope, defs, initialTab, onSwitch) {
  let tab = defs.some(([k]) => k === initialTab) ? initialTab : defs[0][0];
  let lastCounts = null;
  const owned = Object.fromEntries(defs.flatMap(([, , keys = []]) => keys.map(k => [k, ""])));
  const el = h("div", { class: "tabs" });
  const out = h("div", {});
  const buttons = new Map();
  const badges = new Map();
  for (const [k, l] of defs) {
    const badge = h("span", { class: "n" });
    badge.hidden = true;
    const btn = h("button", { class: k === tab ? "active" : "", onClick: () => switchTo(k) }, l, badge);
    buttons.set(k, btn);
    badges.set(k, badge);
    el.appendChild(btn);
  }
  const paint = (counts) => {
    if (counts !== undefined) lastCounts = counts;
    for (const [k] of defs) {
      buttons.get(k).classList.toggle("active", k === tab);
      const n = lastCounts && lastCounts[k] !== undefined && lastCounts[k] !== null ? lastCounts[k] : null;
      const badge = badges.get(k);
      if (n !== null) { badge.textContent = fmt.num(n); badge.hidden = false; }
      else { badge.textContent = ""; badge.hidden = true; }
    }
  };
  const go = scopedLoader(scope, out, (s, reload, opts) => { sel.clear(); return onSwitch(tab, { out, scope: s, reload, opts }); });
  const switchTo = (k, extraQuery = {}) => {
    if (!defs.some(([id]) => id === k)) return;
    tab = k;
    setQuery({ ...owned, tab, ...extraQuery });
    paint();
    go();
  };
  paint();
  return { el, out, get tab() { return tab; }, paint, go, switchTo };
}

// A job that changes what the library holds (an applied beets run, a
// removal, its undo) leaves the genre/type facets stale, so once it is done
// they are refetched, whether or not the sheet that started it is still
// open. Resolves like waitForJob, for as long as the session lasts.
export const libraryJobDone = (id) => waitForJob(sessionScope(), id).then((res) => { if (res) invalidateFacetCache(); return res; });

// The server says whether a run it started applies (job.mode), whatever the
// request asked; one that does refreshes the facets once it is done.
function followLibraryJob(res) {
  if (res?.ok && res.job?.mode === "apply") libraryJobDone(res.job.id);
  return res;
}

// Starts a job that can change the library: a beets action, an import,
// maintenance, a script, an undo.
export async function startLibraryJob(route, body) {
  return followLibraryJob(await api(route, body));
}

// Every raw beets run the UI starts goes through here.
export async function confirmBeetsRun(body, label = "Run") {
  let res;
  try {
    res = await api("/api/beets/run", body);
  } catch (e) {
    if (e.status === 409 && e.data?.needs_confirm) {
      const n = e.data.count;
      if (!(await confirm({ title: `${label}: ${fmt.num(n)} rows?`, body: `This will touch ${fmt.num(n)} rows in beets. Confirm to run.`, ok: "Run", danger: true, typed: n > 50 ? String(n) : "" }))) return null;
      res = await api("/api/beets/run", { ...body, confirm_count: n });
    } else throw e;
  }
  return followLibraryJob(res);
}

export async function queueDownload({ title, item_ids = [], album_ids = [], artists = [] }) {
  const est = await api("/api/downloads/estimate", { item_ids, album_ids, artists });
  if (!est.count) { toast("Nothing on disk to download", "warn"); return null; }
  if (est.bytes > est.max_bundle_bytes) { toast(`${fmt.bytes(est.bytes)} exceeds the ${fmt.bytes(est.max_bundle_bytes)} bundle cap — split the selection`, "bad", 6000); return null; }
  const r = await api("/api/downloads", { title, item_ids, album_ids, artists });
  if (!r.ok) { toast(r.error, "bad"); return null; }
  toast(h("span", {}, `Bundling ${fmt.num(est.count)} files · ${fmt.bytes(est.bytes)} — `, h("a", { href: "#/downloads", class: "acc" }, "open Downloads")), "ok", 6000);
  return r.bundle;
}

export const statusBadge = (s) => h("span", { class: "badge " + s }, s);
export const isJobActive = (s) => s === "queued" || s === "starting" || s === "running";
export const jobStartLabel = (job, fallback = "started") => (
  job?.status === "queued" ? `queued${job.queue_position ? ` (#${job.queue_position})` : ""}` : fallback
);
export const toastJobStart = (job, label, fallback = "started") => toast(
  `${label} ${jobStartLabel(job, fallback)}`,
  job?.status === "queued" ? "info" : "ok"
);
export const jobWhenText = (job) => {
  if (job?.started_ts) {
    return `started ${fmt.datetime(job.started_ts)} · ${fmt.dur(job.duration)}${job.exit_code !== null && job.exit_code !== undefined ? " · exit " + job.exit_code : ""}`;
  }
  if (job?.queued_ts) return `queued ${fmt.datetime(job.queued_ts)}${job.status === "cancelled" ? " · cancelled" : ""}`;
  return job?.status || "";
};
export const jobAgoText = (job) => (
  job?.started_ts ? `${fmt.ago(job.started_ts)} · ${fmt.dur(job.duration)}` : (job?.queued_ts ? `queued ${fmt.ago(job.queued_ts)}` : (job?.status || ""))
);
// An open want that no source wanting it is hunting right now: each is
// paused, hunt-off or gone. The server says so in `active`; nothing here
// works it out from the status.
export const idleBadge = (w) => (w.active === false && isOpen(w.status)
  ? h("span", { class: "badge warn", title: "every source that wants this album is paused or not hunting" }, "idle — no hunting source") : null);

// What clearing a source does, said the same by every Clear: a program's, and
// the queue's for any other source (a playlist, an artist, requests).
export const CLEAR_SOURCE_EFFECT = "Clearing unlinks this source from all its wants: done albums stay done, and open wants no other source wants are skipped.";

export const modeBadge = (m) => h("span", { class: "badge " + (m === "apply" ? "warn" : m === "dry-run" ? "info" : "dim") }, m);

export function covBar(have, expected, { cls = "" } = {}) {
  if (!expected) return h("span", { class: "cov muted" }, `${have} tracks`);
  const p = Math.min(1, have / expected);
  return h("span", { class: "cov " + cls }, h("span", { class: "progress " + (p >= 1 ? "good" : p >= .5 ? "warn" : "bad") }, h("div", { style: { width: (p * 100) + "%" } })), `${have}/${expected}`);
}

export function qualityBadge(a) {
  const share = a.lossless_share ?? (a.tracks ? (a.lossless || 0) / a.tracks : 0);
  const cls = share >= 1 ? "ok" : share > 0 ? "warn" : "dim";
  const label = share >= 1 ? "lossless" : share > 0 ? `${Math.round(share * 100)}% lossless` : (a.formats || "lossy").toLowerCase();
  const extra = a.max_bitdepth && a.max_bitdepth > 16 ? ` · ${a.max_bitdepth}-bit` : "";
  return h("span", { class: "badge " + cls }, label + extra);
}

export function ownedBadge(x) {
  if (x.owned) return h("span", { class: "badge ok", title: "in your beets library" }, "Owned", x.have ? ` · ${x.have}` : "");
  if (x.have) return h("span", { class: "badge warn", title: "partial — request completes the gap" }, `${x.have}/${x.expected || "?"}`);
  return null;
}

export const field = (label, input, hint) => h("div", { class: "field" }, h("label", {}, label), input, hint ? h("div", { class: "hint" }, hint) : null);

export function logView(text, { tall = false } = {}) {
  const el = h("pre", { class: "log" + (tall ? " tall" : "") });
  setLog(el, text);
  return el;
}

export function setLog(el, text) {
  clear(el);
  for (const line of (text || "").split("\n")) {
    let cls = "";
    if (/\b(ERROR|CRITICAL|Traceback|exit=[1-9])/.test(line)) cls = "err";
    else if (/\bWARN/i.test(line)) cls = "warn";
    else if (/\b(imported successfully|exit=0|done|✓)/.test(line)) cls = "ok";
    else if (line.startsWith("#")) cls = "meta";
    el.appendChild(h("div", { class: cls }, line));
  }
}

// Resolves with the job's result once it stops running, or null if `scope`
// goes away first.
export function waitForJob(scope, id, { every = 2000, maxMs = 3_600_000 } = {}) {
  const t0 = Date.now();
  let stopped = false, timer = null, errs = 0;
  return new Promise((resolve) => {
    const cancel = () => { stopped = true; clearTimeout(timer); resolve(null); };
    const unregister = scope.onCleanup(cancel);
    const finish = (res) => { stopped = true; unregister(); resolve(res); };
    const tick = async () => {
      if (stopped) return;
      let r = null;
      try {
        r = await api(`/api/library/job_result?id=${encodeURIComponent(id)}`);
        errs = 0;
      } catch (e) {
        if (e.status === 401 || e.status === 403 || e.status === 404 || ++errs >= 3) {
          return finish({ job: {}, result: null });
        }
      }
      if (stopped) return;
      if (r && r.job && !isJobActive(r.job.status)) return finish(r);
      if (Date.now() - t0 > maxMs) return finish(r || { job: {}, result: null });
      timer = setTimeout(tick, document.hidden ? every * 3 : every);
    };
    tick();
  });
}
