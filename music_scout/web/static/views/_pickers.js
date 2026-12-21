/* Interactive source pickers: Soulseek candidate picker + YouTube Music picker. */
import { api, h, mount, fmt, busy, action, drawer, confirm, cover, refreshStatusSoon } from "../app.js";
import { toast, errToast } from "../core/toast.js";
import { passToast } from "../core/pass.js";
import { openJob } from "./_jobs_drawer.js";

// `onChange` reloads whatever opened the picker once the want has moved on:
// grabbed here, or found changed when a grab was refused.
export async function pickCandidates(wantId, { title = "", tracks = null, onChange = () => {} } = {}) {
  const d = drawer({ title: "Pick a source · " + title, wide: true, body: h("div", { class: "skel" }, h("div"), h("div"), h("div")) });
  const txt = h("input", { class: "input", placeholder: "custom Soulseek search text (optional)" });
  const list = h("div", {});
  const refusal = h("div", {});
  // A 409 means the want moved on since this list was drawn. The server's
  // words say how; a want found grabbed can be released with Retry here.
  const refused = async (e) => {
    onChange();
    const w = await api(`/api/want?id=${encodeURIComponent(wantId)}`).then((r) => r.want, () => null);
    if (!d.scope.alive()) return;
    const retry = w?.status === "grabbed" ? h("button", { class: "btn sm", onClick: action(null, async () => { passToast("Retrying", await api("/api/retry", { id: wantId })); mount(refusal); refreshStatusSoon(); onChange(); }) }, "Retry") : null;
    mount(refusal, h("div", { class: "notice warn mb" }, h("div", { class: "body" }, e.message), retry));
  };
  const grab = async (btn, c) => {
    mount(refusal);
    try { await busy(btn, api("/api/grab", { id: wantId, username: c.username, dir: c.dir, files: c.files })); }
    catch (e) { if (e.status === 409) return refused(e); throw e; }
    toast("Grabbed — watch Queue → Downloading", "ok"); refreshStatusSoon(); onChange(); d.close();
  };
  let loadGen = 0;
  const run = async () => {
    const myGen = ++loadGen;
    mount(list, h("div", { class: "skel" }, h("div"), h("div"), h("div")), h("div", { class: "hint mt" }, "Searching Soulseek — up to 30 s…"));
    try {
      const r = await api("/api/candidates", { id: wantId, text: txt.value.trim() });
      if (myGen !== loadGen || !d.scope.alive()) return;
      mount(list, h("div", { class: "hint mb" }, `query: “${r.query}” · ${r.candidates.length} candidate dirs (ranked lossless → fit → bitrate → slot)`),
        r.candidates.length ? h("div", { class: "list card" }, ...r.candidates.map(c => candidateRow(c, { tracks, onGrab: (btn) => grab(btn, c) }))) : h("div", { class: "empty" }, h("div", { class: "big" }, "∅"), "Nothing on Soulseek matched. Try a custom search text (e.g. drop the year or a subtitle)."));
    } catch (e) {
      if (myGen === loadGen && d.scope.alive()) mount(list, h("div", { class: "notice bad" }, e.message));
    }
  };
  mount(d.body, h("div", { class: "row mb nowrap" }, txt, h("button", { class: "btn", onClick: run }, "Search")), refusal, list);
  txt.addEventListener("keydown", (e) => { if (e.key === "Enter") run(); });
  run();
}

export async function pickYtMusic(wantId, { title = "", artist = "", album = "" } = {}) {
  const d = drawer({ title: "YouTube Music · " + title, wide: true, body: h("div", { class: "skel" }, h("div"), h("div")) });
  const aInp = h("input", { class: "input", value: artist, placeholder: "artist" });
  const albInp = h("input", { class: "input", value: album, placeholder: "album or single" });
  const list = h("div", {});
  let loadGen = 0;
  const run = async () => {
    const myGen = ++loadGen;
    mount(list, h("div", { class: "skel" }, h("div"), h("div")), h("div", { class: "hint mt" }, "Searching official YouTube Music albums & singles…"));
    try {
      const r = await api("/api/ytmusic/search", { id: wantId, artist: aInp.value.trim(), album: albInp.value.trim() });
      if (myGen !== loadGen || !d.scope.alive()) return;
      const warn = !r.configured
        ? h("div", { class: "notice warn mb" }, h("div", { class: "body" }, h("b", {}, "Drop-off folder not configured. "), "Mount ", h("code", { class: "mono" }, "MUSIC_SCOUT_YTMUSIC_DROP_DIR"), " to enable downloads."))
        : null;
      mount(list, warn, h("div", { class: "hint mb" }, `query: “${r.query}” · ${r.candidates.length} official YouTube Music match${r.candidates.length === 1 ? "" : "es"}`),
        r.candidates.length
          ? h("div", { class: "list card" }, ...r.candidates.map(c => {
            const tracksEl = c.tracks?.length
              ? h("details", { class: "acc acc-sm mt" }, h("summary", {}, `${c.track_count || c.tracks.length} tracks`), h("div", { class: "acc-body mono xs" }, ...c.tracks.map((t, i) => h("div", {}, `${String(i + 1).padStart(2, "0")}. ${t}`))))
              : null;
            return h("div", { class: "item align-start" },
              c.thumbnail ? cover(c.thumbnail, { size: "sm" }) : null,
              h("div", { class: "main" },
                h("div", { class: "t" }, c.title, " ", h("span", { class: "badge dim" }, c.kind || "album"), c.year ? h("span", { class: "muted small" }, ` · ${c.year}`) : null),
                h("div", { class: "s" }, h("span", {}, c.artist), h("span", {}, `${c.track_count || "?"} tracks`), h("span", { class: "badge ok" }, `match ${Math.round(c.score)}%`), h("a", { href: c.url, target: "_blank", rel: "noopener noreferrer", class: "acc xs", onClick: (e) => e.stopPropagation() }, "open ↗")),
                tracksEl),
              h("div", { class: "end" },
                h("button", { class: "btn sm primary", disabled: !r.configured, onClick: action(null, async () => {
                  const g = await api("/api/ytmusic/grab", { id: wantId, playlist_id: c.playlist_id });
                  toast("YouTube Music grab started", "ok");
                  d.close().then(() => { if (g.job?.id) openJob(g.job.id); });
                }) }, "Grab")));
          }))
          : h("div", { class: "empty" }, h("div", { class: "big" }, "∅"), "No official YouTube Music album/single matched. Try simplifying the album title."));
    } catch (e) {
      if (myGen === loadGen && d.scope.alive()) mount(list, h("div", { class: "notice bad" }, e.message));
    }
  };
  mount(d.body, h("div", { class: "row mb nowrap" }, aInp, albInp, h("button", { class: "btn", onClick: run }, "Search")), list);
  aInp.addEventListener("keydown", (e) => { if (e.key === "Enter") run(); });
  albInp.addEventListener("keydown", (e) => { if (e.key === "Enter") run(); });
  run();
}

export function candidateRow(c, { tracks = null, onGrab, label = "Grab" } = {}) {
  const fit = tracks ? ` · want ${tracks}` : "";
  const files = h("details", { class: "acc acc-sm mt" }, h("summary", {}, `${c.files.length} files · ${fmt.bytes(c.size)}`), h("div", { class: "acc-body mono xs" }, ...c.files.map(f => h("div", {}, f.filename.replace(/\\/g, "/").split("/").pop(), h("span", { class: "dim2" }, "  " + fmt.bytes(f.size))))));
  const row = h("div", { class: "item align-start" },
    h("div", { class: "main" },
      h("div", { class: "t" }, c.dir_leaf, c.tried ? h("span", { class: "badge dim ml-xs" }, "tried") : null),
      h("div", { class: "s" }, h("span", { class: "badge " + (c.lossless ? "ok" : "dim") }, c.lossless ? "lossless" : (c.bitrate ? c.bitrate + " kbps" : "lossy")), h("span", {}, `${c.count} audio${fit}`), h("span", {}, c.slot ? "free slot" : `queue ${c.queue}`), h("span", { class: "mono" }, c.username)),
      files),
    h("div", { class: "end" },
      h("button", { class: "btn sm primary", onClick: async (e) => { try { await onGrab(e.currentTarget); } catch (err) { errToast(err); } } }, label),
      h("button", { class: "btn sm ghost danger", title: "ban this peer stack-wide", onClick: action(null, async () => { if (await confirm({ title: `Ban ${c.username}?`, body: "Their results are excluded from every future hunt.", ok: "Ban", danger: true })) { await api("/api/ban", { username: c.username, reason: "via candidate picker" }); toast("Banned " + c.username); row.style.opacity = ".4"; } }) }, "Ban")));
  return row;
}
