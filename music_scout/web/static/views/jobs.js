import { api, h, mount, fmt, action, setQuery, setTopActions, loadError } from "../app.js";
import { toast } from "../core/toast.js";
import { openJob, statusBadge, modeBadge, isJobActive } from "./_shared.js";

export default {
  async render(root, r, scope) {
    // drop the id from this entry before the drawer pushes its own, so
    // closing it lands on #/jobs instead of re-running the link
    if (r.q.id) { setQuery({ id: "" }); openJob(r.q.id); }
    let kind = r.q.kind || "", status = r.q.status || "", loadGen = 0;
    const list = h("div", {});
    const chips = (items, cur, set) => h("div", { class: "chips" }, ...items.map(([k, l]) => h("span", { class: "chip" + (cur === k ? " active" : ""), onClick: () => set(k) }, l)));
    const bar = h("div", { class: "filterbar" });
    setTopActions(h("a", { class: "btn sm", href: "#/beets?tab=scripts" }, "Scripts"), h("a", { class: "btn sm", href: "#/beets?tab=console" }, "Console"));
    mount(root, h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Jobs"), h("div", { class: "sub" }, "Every process the UI started: beet commands, automation scripts, Music Scout passes. Live logs, exit codes, cancel."))), bar, list);
    const paintBar = () => mount(bar, chips([["", "All kinds"], ["beet", "beet"], ["script", "scripts"], ["library", "library"], ["music_scout", "Music Scout"]], kind, (k) => { kind = k; setQuery({ kind }); paintBar(); refresh(); }), chips([["", "Any status"], ["queued", "Queued"], ["running", "Running"], ["ok", "OK"], ["failed", "Failed"], ["killed", "Killed"], ["lost", "Lost"], ["cancelled", "Cancelled"]], status, (k) => { status = k; setQuery({ status }); paintBar(); refresh(); }),
      h("button", { class: "btn xs ghost ml-auto", onClick: action(null, async () => { const r = await api("/api/jobs/prune_logs", {}); toast(`${r.pruned} old logs removed`); }) }, "Prune logs >14d"));
    paintBar();
    async function load() {
      const myGen = ++loadGen;
      let res;
      try { res = await api(`/api/jobs?kind=${encodeURIComponent(kind)}&status=${encodeURIComponent(status)}&limit=120`); } catch (e) { if (myGen === loadGen) throw e; return; }
      if (myGen !== loadGen || !scope.alive()) return;
      const queued = res.jobs.filter(j => j.status === "queued");
      const running = res.jobs.filter(j => j.status === "running" || j.status === "starting");
      const done = res.jobs.filter(j => !isJobActive(j.status));
      const row = (j) => h("tr", { class: "click", onClick: () => openJob(j.id) },
        h("td", {}, statusBadge(j.status)), h("td", {}, h("div", { class: "b ellip", style: { maxWidth: "520px" } }, j.title),
          j.status === "queued"
            ? h("div", { class: "muted xs ellip", style: { maxWidth: "520px" } }, j.queue_position ? `Position #${j.queue_position} in queue` : "Waiting in queue", j.command ? ` · ${j.command}` : "")
            : j.status === "running" && j.progress ? h("div", { class: "row small muted", style: { gap: "6px" } }, h("div", { class: "progress striped", style: { width: "120px" } }, h("div", { style: { width: (j.progress.pct ?? 100) + "%", opacity: j.progress.pct === null ? ".35" : "1" } })), j.progress.pct !== null ? `${j.progress.pct}%` : "", h("span", { class: "ellip xs", style: { maxWidth: "360px" } }, j.progress.last || "")) : h("div", { class: "muted xs ellip", style: { maxWidth: "520px" } }, j.command)),
        h("td", {}, h("span", { class: "badge dim" }, j.kind)), h("td", {}, modeBadge(j.mode)),
        h("td", { class: "muted small nowrap" }, j.started_ts ? fmt.datetime(j.started_ts) : (j.queued_ts ? `queued ${fmt.ago(j.queued_ts)}` : "")),
        h("td", { class: "num" }, j.started_ts ? fmt.dur(j.duration) : ""), h("td", { class: "num" }, j.exit_code ?? ""),
        h("td", {}, h("div", { class: "actions" }, (j.status === "queued" || j.status === "running") ? h("button", { class: "btn xs danger", onClick: action(null, async (e) => { e.stopPropagation(); const c = await api("/api/jobs/cancel", { id: j.id }); toast(c.signal ? "Cancel sent" : "Cancelled"); refresh(); }) }, "Cancel") : null)));
      const table = (rows) => h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, h("th", {}, "Status"), h("th", {}, "Job"), h("th", {}, "Kind"), h("th", {}, "Mode"), h("th", {}, "Started"), h("th", { class: "num" }, "Duration"), h("th", { class: "num" }, "Exit"), h("th", {}))), h("tbody", {}, ...rows.map(row))));
      mount(list,
        queued.length || status === "queued" ? h("div", { class: "section-title" }, `Queued (${queued.length})`) : null,
        queued.length ? table(queued) : (status === "queued" ? h("div", { class: "hint mb" }, "Nothing queued.") : null),
        h("div", { class: "section-title" }, `Running (${running.length})`), running.length ? table(running) : h("div", { class: "hint mb" }, "Nothing running."),
        h("div", { class: "section-title" }, `History (${done.length})`), done.length ? table(done) : h("div", { class: "empty" }, h("div", { class: "big" }, "▶"), "No jobs yet. Start one from Beets → Scripts, the Console, or any album page."));
    }
    // a filter change that fails shows why in place, with a Retry
    const refresh = () => load().catch((e) => { if (scope.alive()) mount(list, loadError(e, refresh)); });
    // a failed first load is the view's error, with a Retry; later polls report to the banner
    await load();
    scope.poll(load, 4000, { immediate: false });
  },
};
