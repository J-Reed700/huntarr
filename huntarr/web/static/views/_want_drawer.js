/* Want detail drawer, want editor, request actions, and MusicBrainz artist drawer. */
import { api, h, mount, fmt, busy, action, drawer, modal, confirm, cover, artUrl, navigate, link, qs, refreshStatusSoon, can } from "../app.js";
import { isOpen, requestable } from "../core/status.js";
import { toast } from "../core/toast.js";
import { passToast } from "../core/pass.js";
import { statusBadge, idleBadge, ownedBadge, field, coverArt, qualityBadge } from "./_primitives.js";
import { pickCandidates, pickYtMusic } from "./_pickers.js";
import { openAlbum } from "./_library_drawers.js";

// A want's status, and whether nothing hunts it: h() children, as h() flattens.
export function wantBadge(w) {
  if (!w) return null;
  const s = w.status;
  return [h("a", { class: "badge " + s, href: "#/queue?q=", title: `want #${w.id}`, onClick: (e) => { e.preventDefault(); e.stopPropagation(); openWant(w.id); } }, s === "wanted" ? "wanted" : s === "grabbed" ? "downloading" : s), idleBadge(w)];
}

export function ownedOrWant(x) {
  return x.want && isOpen(x.want.status) ? wantBadge(x.want) : ownedBadge(x);
}

export async function requestAlbum(btn, x, force = false) {
  const r = await busy(btn, api("/api/request", { rgid: x.rgid, artist: x.artist, album: x.album, year: x.year, force }));
  if (r.added) { passToast(`Requested ${x.artist} — ${x.album}`, r); refreshStatusSoon(); if (btn) { btn.textContent = "Requested"; btn.disabled = true; } return true; }
  if (r.owned) { toast(`Already owned (${r.have}/${r.expected}) — tap again to force`, "warn"); if (btn) { btn.textContent = "Force"; btn.onclick = action(btn, () => requestAlbum(btn, x, true)); } return false; }
  toast("Already in the queue", ""); return false;
}

// What the button on an album with an open want says; it opens the want.
const OPEN_WANT_LABEL = { wanted: "Queued", grabbed: "Downloading", exhausted: "Exhausted" };

export function requestBtn(x, { cls = "btn sm primary" } = {}) {
  if (!can("operator")) return null;
  if (x.owned && !x.want) return h("button", { class: "btn sm ghost", title: "owned — tap to force a re-grab", onClick: action(null, (e) => requestAlbum(e.currentTarget, x, true)) }, "Owned");
  if (x.want && isOpen(x.want.status)) return h("button", { class: "btn sm ghost", onClick: (e) => { e.stopPropagation(); openWant(x.want.id); } }, OPEN_WANT_LABEL[x.want.status] || x.want.status);
  if (!requestable(x.want)) return null;   // open statuses not known yet
  const b = h("button", { class: cls }, x.have ? "Complete" : "Request");
  b.onclick = action(b, () => requestAlbum(b, x));
  return b;
}

export async function openWant(id) {
  const d = drawer({ title: "Want", body: h("div", { class: "skel" }, h("div"), h("div")) });
  const op = can("operator");
  const load = async () => {
    let data;
    try { data = await api(`/api/want?id=${encodeURIComponent(id)}`); } catch (e) { if (d.scope.alive()) mount(d.body, h("div", { class: "notice bad" }, e.message)); return; }
    if (!d.scope.alive()) return;
    const w = data.want;
    d.setTitle(`${w.artist} — ${w.album}`);
    const rg = data.owned?.rgid || w.ident_rgid || (w.spotify_album_id?.startsWith("request:rg:") || w.spotify_album_id?.startsWith("release:rg:") ? w.spotify_album_id.slice(11) : "");
    const ownedMeta = data.owned?.album_id ? [
      data.owned.max_bitrate ? `${Math.round(data.owned.max_bitrate / 1000)} kbps` : "",
      data.owned.genre || "",
      data.owned.label || "",
      data.owned.mb_albumid ? "MusicBrainz tagged" : "",
    ].filter(Boolean) : [];
    mount(d.body,
      h("div", { class: "row mb" }, coverArt({ album_id: data.owned?.album_id, has_art: data.owned?.has_art, rgid: rg }, { size: "lg" }),
        h("div", { class: "stack gap-xs" }, h("div", { class: "row" }, statusBadge(w.status), idleBadge(w), w.source ? h("span", { class: "badge dim" }, w.source) : null, w.year ? h("span", { class: "muted" }, w.year) : null),
          h("div", { class: "muted small" }, `${w.track_count ? w.track_count + " tracks · " : ""}${w.attempts} grab${w.attempts === 1 ? "" : "s"} · ${w.search_misses || 0} search misses · priority ${w.priority ?? 0}`),
          data.owned ? h("div", { class: "row small" }, data.owned.owned ? h("span", { class: "badge ok" }, `owned ${data.owned.have}/${data.owned.expected || "?"}`) : h("span", { class: "badge dim" }, `library: ${data.owned.have}/${data.owned.expected || "?"}`),
            data.owned.formats ? qualityBadge(data.owned) : null,
            data.owned.album_id ? h("a", { class: "btn xs ghost", href: "#", onClick: (e) => { e.preventDefault(); d.close().then(() => openAlbum(data.owned.album_id)); } }, "Open in library") : null) : null,
          ownedMeta.length ? h("div", { class: "muted xs" }, ownedMeta.join(" · ")) : null)),
      h("div", { class: "row mb" },
        op ? h("button", { class: "btn sm primary", onClick: action(null, async () => { passToast("Retrying", await api("/api/retry", { id })); refreshStatusSoon(); load(); }) }, "Retry now") : null,
        op ? h("button", { class: "btn sm", onClick: () => pickCandidates(id, { title: `${w.artist} — ${w.album}`, tracks: w.track_count, onChange: load }) }, "Pick source…") : null,
        op && w.lossless_only === false ? h("button", { class: "btn sm", onClick: () => pickYtMusic(id, { title: `${w.artist} — ${w.album}`, artist: w.artist, album: w.album }) }, "YouTube Music…") : null,
        op ? h("button", { class: "btn sm", onClick: () => editWant(w, load) }, "Edit") : null,
        h("button", { class: "btn sm ghost", onClick: () => navigate(link("discover", { q: `${w.artist} ${w.album}` })) }, "Search MB"),
        h("span", { class: "ml-auto" }),
        op && isOpen(w.status) ? h("button", { class: "btn sm danger", onClick: action(null, async () => { const r = await api("/api/drop", { id }); toast(`${r.dropped} dropped`); refreshStatusSoon(); if (r.dropped) d.close(); else load(); }) }, "Drop") : null),
      w.note ? h("div", { class: "notice info mb" }, h("div", { class: "body" }, w.note)) : null,
      h("dl", { class: "kv card tight mb" },
        h("dt", {}, "key"), h("dd", { class: "mono" }, w.spotify_album_id),
        h("dt", {}, "created"), h("dd", {}, fmt.datetime(w.created_ts)),
        h("dt", {}, "updated"), h("dd", {}, fmt.datetime(w.updated_ts)),
        w.next_attempt_ts ? h("dt", {}, "next attempt") : null, w.next_attempt_ts ? h("dd", {}, w.next_attempt_ts > Date.now() / 1000 ? "in " + fmt.in(w.next_attempt_ts) : "eligible now") : null,
        w.grabbed_username ? h("dt", {}, "peer") : null, w.grabbed_username ? h("dd", { class: "mono" }, w.grabbed_username, " · ", fmt.datetime(w.grabbed_ts)) : null,
        w.grabbed_dir ? h("dt", {}, "remote dir") : null, w.grabbed_dir ? h("dd", { class: "mono xs" }, w.grabbed_dir) : null),
      h("div", { class: "section-title" }, `Attempts (${data.attempts.length})`),
      data.attempts.length ? h("div", { class: "list card" }, ...data.attempts.map(a => h("div", { class: "item" }, h("div", { class: "main" }, h("div", { class: "t mono small" }, a.username), h("div", { class: "s mono xs" }, a.dir)), h("div", { class: "end muted xs" }, a.at || "")))) : h("div", { class: "hint" }, "No grabs yet."),
      h("div", { class: "section-title" }, "History"),
      data.events.length ? h("div", { class: "timeline card tight" }, ...data.events.map(e => h("div", { class: "tl" }, h("span", { class: "ts" }, fmt.datetime(e.ts)), h("span", { class: "badge dim" }, e.kind), h("span", { class: "what" }, e.detail)))) : h("div", { class: "hint" }, "No events."));
  };
  await load();
}

export function editWant(w, after) {
  const artist = h("input", { class: "input", value: w.artist }), album = h("input", { class: "input", value: w.album });
  const tracks = h("input", { class: "input", type: "number", value: w.track_count || "" }), year = h("input", { class: "input", type: "number", value: w.year || "" });
  const prio = h("input", { class: "input", type: "number", value: w.priority ?? 0, min: -100, max: 100 });
  modal({ title: "Edit want", body: h("div", { class: "grid c2" }, field("Artist", artist), field("Album", album), field("Expected tracks", tracks), field("Year", year), field("Priority (-100…100)", prio)),
    actions: [{ label: "Save", cls: "primary", onClick: async () => {
      await api("/api/want/edit", { id: w.id, artist: artist.value, album: album.value, track_count: +tracks.value || 0, year: +year.value || 0 });
      if (+prio.value !== (w.priority ?? 0)) await api("/api/want/priority", { id: w.id, priority: +prio.value });
      toast("Saved", "ok"); after && after();
    } }] });
}

export async function openMbArtist(id, name) {
  const d = drawer({ title: name, wide: true, body: h("div", { class: "skel" }, h("div"), h("div"), h("div")) });
  let albums = [];
  try { albums = (await api(`/api/artist_albums${qs({ id, name })}`)).albums; } catch (e) { mount(d.body, h("div", { class: "notice bad" }, e.message)); return; }
  if (!d.scope.alive()) return;
  const types = ["album", "ep", "single", "live", "compilation", "other"];
  let filt = new Set(["album", "ep"]);
  const list = h("div", { class: "grid covers" });
  const counts = { owned: albums.filter(a => a.owned).length, total: albums.length };
  const render = () => {
    const rows = albums.filter(a => filt.has((a.type || "other").toLowerCase()) || (filt.has("other") && !types.includes((a.type || "").toLowerCase())));
    mount(list, ...rows.map(a => h("div", { class: "cover-card" },
      cover(artUrl(a.rgid), { size: "xxl" }),
      h("div", { class: "t", title: a.album }, a.album), h("div", { class: "s" }, a.year || "", a.type ? " · " + a.type : "", a.secondary ? " · " + a.secondary : ""),
      h("div", { class: "m" }, ownedOrWant(a), requestBtn(a, { cls: "btn xs primary" })))));
    if (!rows.length) mount(list, h("div", { class: "empty" }, "no releases of these types"));
  };
  mount(d.body,
    h("div", { class: "row mb" }, h("span", { class: "muted" }, `${counts.owned}/${counts.total} owned`),
      h("div", { class: "chips" }, ...types.map(t => { const c = h("span", { class: "chip" + (filt.has(t) ? " active" : ""), onClick: () => { filt.has(t) ? filt.delete(t) : filt.add(t); c.classList.toggle("active"); render(); } }, t, h("span", { class: "n" }, albums.filter(a => (a.type || "other").toLowerCase() === t).length)); return c; })),
      h("span", { class: "ml-auto" }),
      can("operator") ? h("button", { class: "btn sm", onClick: action(null, async () => { const r = await api("/api/follow", { id, name }); toast(r.added ? `Following ${name} — new releases auto-want` : "Already following", "ok"); }) }, "Follow") : null,
      can("operator") ? h("button", { class: "btn sm primary", onClick: action(null, async () => { if (!(await confirm({ title: `Request all ${[...filt].join("/")} releases?`, body: "Owned albums are skipped automatically.", ok: "Request" }))) return; const r = await api("/api/request_artist", { id, name, types: [...filt] }); passToast(`${r.added} queued · ${r.skipped_owned} already owned`, r); refreshStatusSoon(); }) }, "Request all") : null),
    list);
  render();
}
