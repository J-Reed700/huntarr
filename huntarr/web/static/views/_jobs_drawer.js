/* Job log viewer drawer with live tail polling and re-run support. */
import { api, h, mount, fmt, toast, action, drawer, confirm } from "../app.js";
import { statusBadge, modeBadge, setLog, quoteArg, confirmBeetsRun } from "./_primitives.js";

function stripBeetWrapper(argv, cmdName) {
  const list = argv || [];
  if (cmdName) {
    const idx = list.indexOf(cmdName);
    if (idx >= 0) return list.slice(idx);
  }
  const beetIdx = list.findIndex(t => /(^|\/)beet$/.test(t));
  if (beetIdx >= 0) {
    let i = beetIdx + 1;
    while (i < list.length && list[i].startsWith("-")) i += (["-c", "--config", "-l", "--library", "-d", "--directory"].includes(list[i]) ? 2 : 1);
    return list.slice(i);
  }
  return list.slice(1);
}

export async function openJob(id) {
  let follow = true, timer = null, stopped = false, job = null;
  const d = drawer({
    title: "Job",
    wide: true,
    body: h("div", { class: "skel" }, h("div"), h("div")),
    onClose: () => { stopped = true; clearTimeout(timer); },
  });
  const logEl = h("pre", { class: "log tall follow" });
  const head = h("div", {});
  logEl.addEventListener("scroll", () => { follow = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 20; });
  const tick = async () => {
    if (stopped) return;
    let r;
    try { r = await api(`/api/jobs/tail?id=${encodeURIComponent(id)}&lines=600`); }
    catch (e) { if (!stopped) mount(head, h("div", { class: "notice bad" }, e.message)); return; }
    if (stopped) return;
    job = r.job;
    d.setTitle(job.title);
    const p = r.progress || {};
    mount(head,
      h("div", { class: "row mb" }, statusBadge(job.status), modeBadge(job.mode), h("span", { class: "badge dim" }, job.kind), h("span", { class: "badge dim" }, job.runner),
        h("span", { class: "muted small" }, `started ${fmt.datetime(job.started_ts)} · ${fmt.dur(job.duration)}${job.exit_code !== null && job.exit_code !== undefined ? " · exit " + job.exit_code : ""}`),
        h("span", { class: "ml-auto" }),
        job.status === "running" ? h("button", { class: "btn sm danger", onClick: action(null, async () => { const c = await api("/api/jobs/cancel", { id }); toast("Sent SIG" + c.signal); }) }, "Cancel") : null,
        job.status === "running" ? h("button", { class: "btn sm ghost danger", title: "SIGKILL", onClick: action(null, async () => { if (await confirm({ title: "Force kill?", body: "SIGKILL leaves no chance to clean up.", ok: "Kill", danger: true })) { await api("/api/jobs/cancel", { id, force: true }); toast("Killed"); } }) }, "Kill") : null,
        job.status !== "running" && job.mode === "dry-run" && job.kind !== "huntarr" && job.kind !== "library" ? h("button", { class: "btn sm primary", onClick: action(null, () => rerun(job, true)) }, "Run for real") : null,
        job.status !== "running" && job.kind !== "library" ? h("button", { class: "btn sm", onClick: action(null, () => rerun(job, job.mode === "apply")) }, "Re-run") : null),
      h("div", { class: "mono xs muted mb wrap-anywhere" }, job.command),
      job.status === "running" ? h("div", { class: "mb" }, h("div", { class: "progress lg striped" }, h("div", { style: { width: (p.pct ?? 100) + "%", opacity: p.pct === null ? ".35" : "1" } })), h("div", { class: "xs muted mt-xs" }, p.pct !== null ? `${p.pct}%${p.total ? ` · ${p.done}/${p.total}` : ""}` : "running…", p.last ? " · " + p.last : "")) : null,
      job.meta?.query ? h("div", { class: "hint mb" }, "query: ", h("code", { class: "mono" }, job.meta.query)) : null);
    setLog(logEl, r.text || "(no output yet)");
    if (follow) logEl.scrollTop = logEl.scrollHeight;
    if (job.status === "running" && !stopped) timer = setTimeout(tick, 2000);
  };
  const rerun = async (j, apply) => {
    if (j.kind === "script" && j.meta?.script) { const r = await api("/api/beets/scripts/run", { id: j.meta.script, apply, date: j.meta.date, limit: j.meta.limit }); if (r.ok) { d.dismiss(); openJob(r.job.id); } else toast(r.error, "bad"); return; }
    if (j.kind === "beet") {
      const argv = stripBeetWrapper(j.argv, j.meta?.cmd).filter(a => a !== "-y");
      const raw = argv.map(quoteArg).join(" ");
      const r = await confirmBeetsRun({ raw, apply, confirm_count: -1 }, "Re-run");
      if (r?.ok) { d.dismiss(); openJob(r.job.id); } else if (r?.error) toast(r.error, "bad");
      return;
    }
    if (j.kind === "huntarr") {
      const rest = (j.argv || []).slice(4);
      const flags = [], ints = {};
      let verbose = false;
      for (let i = 0; i < rest.length; i++) {
        const a = rest[i];
        if (a === "-v") { verbose = true; continue; }
        if (a.startsWith("--")) {
          const eq = a.indexOf("=");
          if (eq > 0) {
            const k = a.slice(0, eq), v = a.slice(eq + 1);
            if (/^-?\d+$/.test(v)) ints[k] = Number(v);
            else flags.push(a);
          } else if (i + 1 < rest.length && !rest[i + 1].startsWith("-")) {
            const v = rest[++i];
            if (/^-?\d+$/.test(v)) ints[a] = Number(v);
            else flags.push(a, v);
          } else {
            flags.push(a);
          }
        }
      }
      const r = await api("/api/huntarr/run", { command: j.argv[3], flags, ints, verbose });
      if (r.ok) { d.dismiss(); openJob(r.job.id); } else toast(r.error, "bad");
      return;
    }
    toast("cannot re-run this job kind", "warn");
  };
  mount(d.body, head, logEl);
  d.setActions(h("a", { class: "btn sm ghost", href: "#/jobs" }, "All jobs"));
  tick();
}
