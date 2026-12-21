/* Job log viewer drawer with live tail polling and re-run support. */
import { api, h, mount, fmt, action, drawer, confirm } from "../app.js";
import { toast } from "../core/toast.js";
import { statusBadge, modeBadge, setLog, quoteArg, confirmBeetsRun, startLibraryJob, isJobActive, jobWhenText } from "./_primitives.js";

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
  let follow = true, timer = null, job = null;
  const d = drawer({
    title: "Job",
    wide: true,
    body: h("div", { class: "skel" }, h("div"), h("div")),
  });
  d.scope.onCleanup(() => clearTimeout(timer));
  const logEl = h("pre", { class: "log tall follow" });
  const head = h("div", {});
  logEl.addEventListener("scroll", () => { follow = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 20; });
  const tick = async () => {
    let r;
    try { r = await api(`/api/jobs/tail?id=${encodeURIComponent(id)}&lines=600`); }
    catch (e) { if (d.scope.alive()) mount(head, h("div", { class: "notice bad" }, e.message)); return; }
    if (!d.scope.alive()) return;
    job = r.job;
    d.setTitle(job.title);
    const p = r.progress || {};
    const active = isJobActive(job.status);
    const queued = job.status === "queued";
    const running = job.status === "running";
    mount(head,
      h("div", { class: "row mb" }, statusBadge(job.status),
        queued && job.queue_position ? h("span", { class: "badge info mono" }, `#${job.queue_position}`) : null,
        modeBadge(job.mode), h("span", { class: "badge dim" }, job.kind), h("span", { class: "badge dim" }, job.runner),
        h("span", { class: "muted small" }, jobWhenText(job)),
        h("span", { class: "ml-auto" }),
        (queued || running) ? h("button", { class: "btn sm danger", onClick: action(null, async () => { const c = await api("/api/jobs/cancel", { id }); toast(c.signal ? "Sent SIG" + c.signal : "Cancelled"); tick(); }) }, "Cancel") : null,
        running ? h("button", { class: "btn sm ghost danger", title: "SIGKILL", onClick: action(null, async () => { if (await confirm({ title: "Force kill?", body: "SIGKILL leaves no chance to clean up.", ok: "Kill", danger: true })) { await api("/api/jobs/cancel", { id, force: true }); toast("Killed"); tick(); } }) }, "Kill") : null,
        job.rerun && !active && job.mode === "dry-run" && job.kind !== "music_scout" ? h("button", { class: "btn sm primary", onClick: action(null, () => rerun(job, true)) }, "Run for real") : null,
        job.rerun && !active ? h("button", { class: "btn sm", onClick: action(null, () => rerun(job, job.mode === "apply")) }, "Re-run") : null),
      h("div", { class: "mono xs muted mb wrap-anywhere" }, job.command),
      queued ? h("div", { class: "notice info mb" }, h("div", { class: "body" }, job.queue_position ? `Waiting in queue (position #${job.queue_position}) — starts automatically when its slot opens.` : "Waiting in queue — starts automatically when its slot opens.")) : null,
      job.status === "starting" ? h("div", { class: "mb" }, h("div", { class: "progress lg striped" }, h("div", { style: { width: "100%", opacity: ".35" } })), h("div", { class: "xs muted mt-xs" }, "starting…")) : null,
      running ? h("div", { class: "mb" }, h("div", { class: "progress lg striped" }, h("div", { style: { width: (p.pct ?? 100) + "%", opacity: p.pct === null ? ".35" : "1" } })), h("div", { class: "xs muted mt-xs" }, p.pct !== null ? `${p.pct}%${p.total ? ` · ${p.done}/${p.total}` : ""}` : "running…", p.last ? " · " + p.last : "")) : null,
      job.meta?.query ? h("div", { class: "hint mb" }, "query: ", h("code", { class: "mono" }, job.meta.query)) : null);
    setLog(logEl, r.text || (queued ? "(waiting in queue — no output yet)" : "(no output yet)"));
    if (follow) logEl.scrollTop = logEl.scrollHeight;
    if (active) timer = setTimeout(tick, 2000);
  };
  // A beet command goes back through the console, which confirms what it
  // touches; the server runs every other job again from what it recorded.
  const rerun = async (j, apply) => {
    const r = j.kind === "beet"
      ? await confirmBeetsRun({ raw: stripBeetWrapper(j.argv, j.meta?.cmd).filter(a => a !== "-y").map(quoteArg).join(" "), apply, confirm_count: -1 }, "Re-run")
      : await startLibraryJob("/api/jobs/rerun", { id: j.id, apply });
    if (r?.ok) d.close().then(() => openJob(r.job.id)); else if (r?.error) toast(r.error, "bad");
  };
  mount(d.body, head, logEl);
  d.setActions(h("a", { class: "btn sm ghost", href: "#/jobs" }, "All jobs"));
  tick();
}
