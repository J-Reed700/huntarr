/* Library drawers & guarded dialogs: album, track, modify tags, remove, block, removal manifest. */
import { api, h, mount, fmt, busy, action, drawer, modal, confirm, cover, artUrl, libArtUrl, navigate, link, refreshStatusSoon, can, loadError } from "../app.js";
import { store, requestable } from "../core/status.js";
import { toast } from "../core/toast.js";
import { passToast } from "../core/pass.js";
import { statusBadge, covBar, qualityBadge, queueDownload, libraryJobDone, startLibraryJob, coverArt, jobStartLabel, toastJobStart, jobWhenText } from "./_primitives.js";
import { openJob } from "./_jobs_drawer.js";
import { openRematch } from "./_rematch_drawer.js";
import { wantBadge } from "./_want_drawer.js";

const COMMON_FIELDS = ["albumartist", "album", "artist", "title", "year", "genre", "albumtype", "track", "disc", "bpm", "comp", "label", "mb_albumid", "mb_releasegroupid", "comments", "grouping"];

export async function openAlbum(albumId) {
  const d = drawer({ title: "Album", wide: true, body: h("div", { class: "skel" }, h("div"), h("div"), h("div")) });
  let a;
  const load = async () => { a = await api(`/api/library/album?id=${encodeURIComponent(albumId)}`); if (d.scope.alive()) render(); };
  const beet = async (btn, act, extra = {}) => { const r = await busy(btn, startLibraryJob("/api/library/beet", { action: act, album_id: albumId, ...extra })); if (r.ok) { toast(`${act} ${jobStartLabel(r.job)}`, r.job?.status === "queued" ? "info" : "ok"); openJob(r.job.id); } else toast(r.error, "bad"); };
  const op = can("operator");
  const render = () => {
    d.setTitle(`${a.artist} — ${a.album}`);
    const missing = a.tracktotal ? Math.max(0, a.tracktotal - a.tracks) : 0;
    const w = a.wants || {};
    mount(d.body,
      h("div", { class: "row mb align-start" },
        coverArt(a, { size: "xl" }),
        h("div", { class: "stack flex-1 gap-sm" },
          h("div", { class: "row" }, h("a", { class: "b", href: link("library", {}, "artist", a.artist) }, a.artist), a.year ? h("span", { class: "muted" }, a.year) : null, a.albumtype ? h("span", { class: "badge dim" }, a.albumtype) : null, a.genre ? h("span", { class: "badge dim" }, a.genre) : null),
          h("div", { class: "row" }, qualityBadge(a), covBar(a.tracks, a.tracktotal), h("span", { class: "muted small" }, fmt.mmss(a.length), " · ", (a.formats || "").toLowerCase(), a.max_samplerate ? ` · ${(a.max_samplerate / 1000).toFixed(1)} kHz` : "", a.max_bitdepth ? ` / ${a.max_bitdepth}-bit` : ""),
            a.missing_files ? h("span", { class: "badge bad" }, `${a.missing_files} file${a.missing_files > 1 ? "s" : ""} missing on disk`) : null,
            !a.has_art ? h("span", { class: "badge warn" }, "no art") : null,
            !a.mb_albumid ? h("span", { class: "badge warn", title: "no MusicBrainz id — mbsync/gap-fill can't verify" }, "no MBID") : null),
          h("div", { class: "row" }, w.gapfill ? h("span", {}, "gap-fill: ", wantBadge(w.gapfill)) : null, w.upgrade ? h("span", {}, "upgrade: ", wantBadge(w.upgrade)) : null, w.request ? h("span", {}, "request: ", wantBadge(w.request)) : null),
          h("div", { class: "mono xs muted ellip", title: a.dirs.join("\n") }, a.dirs[0] || ""))),
      h("div", { class: "section-title" }, "Acquire"),
      h("div", { class: "row mb" },
        op && missing && requestable(w.gapfill) ? h("button", { class: "btn sm primary", onClick: action(null, async () => { const r = await api("/api/library/want", { album_id: albumId, kind: "gapfill" }); passToast(r.added ? `Hunting ${missing} missing track${missing > 1 ? "s" : ""}` : (r.detail || "already queued"), r, r.added ? "ok" : ""); refreshStatusSoon(); load(); }) }, `Complete album (${missing} missing)`) : null,
        op && a.lossless_share < 1 && requestable(w.upgrade) ? h("button", { class: "btn sm", onClick: action(null, async () => { const r = await api("/api/library/want", { album_id: albumId, kind: "upgrade" }); passToast(r.added ? "Upgrade want queued (lossless only)" : "already queued", r, r.added ? "ok" : ""); refreshStatusSoon(); load(); }) }, "Upgrade to lossless") : null,
        a.rgid ? h("button", { class: "btn sm ghost", onClick: () => navigate(link("discover", { q: `${a.artist} ${a.album}` })) }, "Search MB") : null,
        op ? h("button", { class: "btn sm ghost", onClick: () => navigate(link("discover", { q: `${a.artist} ${a.album}`, tab: "soulseek" })) }, "Browse Soulseek") : null),
      h("div", { class: "section-title" }, "Files"),
      h("div", { class: "row mb" }, h("button", { class: "btn sm", onClick: action(null, async () => { await queueDownload({ title: `${a.artist} — ${a.album}`, album_ids: [albumId] }); }) }, "Download album (zip)"), h("span", { class: "muted small" }, `${a.items.length} files · ${fmt.mmss(a.length)}`)),
      op ? h("div", { class: "section-title" }, "beets") : null,
      op ? h("div", { class: "row mb" },
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "fetchart", { force: a.has_art }) }, a.has_art ? "Re-fetch art" : "Fetch art"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "embedart") }, "Embed art"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "write") }, "Write tags"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "mbsync") }, "MB sync"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "move") }, "Re-path"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "update") }, "Update from files"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "replaygain") }, "ReplayGain"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "lyrics") }, "Lyrics"),
        h("button", { class: "btn sm", onClick: (e) => beet(e.currentTarget, "lastgenre") }, "Genre"),
        h("button", { class: "btn sm primary", onClick: () => openRematch(albumId, { after: show }) }, "Match & Fix…"),
        h("button", { class: "btn sm", onClick: () => modifyDialog({ scope: d.scope, albumId, album: true, current: { albumartist: a.artist, album: a.album, year: a.year, genre: a.genre, albumtype: a.albumtype }, after: show }) }, "Edit tags…"),
        h("button", { class: "btn sm ghost", onClick: () => navigate(link("beets", { tab: "console", cmd: "list", query: `album_id:${albumId}` })) }, "Console"),
        h("span", { class: "ml-auto" }),
        h("button", { class: "btn sm danger", onClick: () => removeDialog({ scope: d.scope, albumIds: [albumId], title: `${a.artist} — ${a.album}`, after: () => d.close() }) }, "Remove album…")) : null,
      a.jobs?.length ? h("div", { class: "list card mb" }, ...a.jobs.map(j => h("div", { class: op ? "item click" : "item", onClick: op ? () => openJob(j.id) : null }, h("div", { class: "main" }, h("div", { class: "t small" }, j.title), h("div", { class: "s" }, jobWhenText(j))), h("div", { class: "end" }, statusBadge(j.status))))) : null,
      h("div", { class: "section-title" }, `Tracks (${a.items.length}${a.tracktotal ? " of " + a.tracktotal : ""})`, a.missing_tracks?.length ? h("span", { class: "right warn" }, "missing #", a.missing_tracks.join(", ")) : null),
      h("div", { class: "table-wrap" }, h("table", { class: "table" },
        h("thead", {}, h("tr", {}, h("th", { class: "num" }, "#"), h("th", {}, "Title"), h("th", {}, "Artist"), h("th", {}, "Format"), h("th", { class: "num" }, "kbps"), h("th", { class: "num" }, "Time"), h("th", { class: "num" }, "BPM"), h("th", {}, ""))),
        h("tbody", {}, ...a.items.map(it => h("tr", { class: "click", onClick: () => openTrack(it.id) },
          h("td", { class: "num muted" }, (a.disctotal > 1 ? it.disc + "-" : "") + (it.track || "")),
          h("td", {}, h("div", { class: "b" }, it.title || it.file), !it.exists ? h("span", { class: "badge bad xs" }, "missing file") : null, !it.mb_trackid ? h("span", { class: "badge dim xs", title: "no MusicBrainz track id" }, "no MBID") : null),
          h("td", { class: "muted" }, it.artist !== a.artist ? it.artist : ""),
          h("td", {}, h("span", { class: "badge " + (it.lossless ? "ok" : "dim") }, (it.format || "?").toLowerCase(), it.bitdepth && it.bitdepth > 16 ? ` ${it.bitdepth}b` : "")),
          h("td", { class: "num" }, it.kbps || ""), h("td", { class: "num" }, fmt.mmss(it.length)), h("td", { class: "num" }, it.bpm || ""),
          h("td", {}, h("div", { class: "actions" }, op && store.status?.navidrome && store.status?.audiomuse ? h("button", { class: "btn xs ghost", title: "Sonic radio (AudioMuse → Navidrome)", onClick: action(null, async (e) => { e.stopPropagation(); const r = await api("/api/radio", { title: it.title, artist: it.artist }); toast(`Playlist “${r.name}” · ${r.tracks} tracks`, "ok"); }) }, "◉ radio") : null))))))));
  };
  const show = () => load().catch((e) => { if (d.scope.alive()) mount(d.body, loadError(e, show)); });
  await show();
}

// The drawer opens at once with a skeleton; the track paints into it only if
// the drawer is still open when the fetch lands.
export function openTrack(itemId) {
  const op = can("operator");
  const keys = ["title", "artist", "album", "albumartist", "track", "tracktotal", "disc", "year", "genre", "bpm", "initial_key", "format", "bitrate", "samplerate", "bitdepth", "length", "mb_trackid", "mb_albumid", "mb_artistid", "acoustid_id", "isrc", "label", "comments", "composer", "lyricist", "added", "mtime", "path"];
  const d = drawer({ title: "Track", narrow: true, body: h("div", { class: "skel" }, h("div"), h("div"), h("div")) });
  const load = async () => {
    let t;
    try { t = await api(`/api/library/track?id=${encodeURIComponent(itemId)}`); }
    catch (e) { if (d.scope.alive()) mount(d.body, loadError(e, load)); return; }
    if (!d.scope.alive()) return;
    d.setTitle(`${t.artist} — ${t.title}`);
    mount(d.body,
      h("div", { class: "row mb" },
        op ? h("button", { class: "btn sm primary", onClick: () => modifyDialog({ scope: d.scope, itemIds: [itemId], current: { title: t.title, artist: t.artist, genre: t.genre, track: t.track, bpm: t.bpm }, after: load }) }, "Edit tags…") : null,
        op ? h("button", { class: "btn sm", onClick: action(null, async () => { const r = await startLibraryJob("/api/library/beet", { action: "write", item_id: itemId }); if (r.ok) openJob(r.job.id); else toast(r.error, "bad"); }) }, "Write") : null,
        op ? h("button", { class: "btn sm", onClick: action(null, async () => { const r = await startLibraryJob("/api/library/beet", { action: "fingerprint", item_id: itemId }); if (r.ok) openJob(r.job.id); else toast(r.error, "bad"); }) }, "Fingerprint") : null,
        h("a", { class: "btn sm", href: `/api/dl/track?id=${encodeURIComponent(itemId)}`, download: "" }, "Download"),
        h("button", { class: "btn sm ghost", onClick: () => d.close().then(() => openAlbum(t.album_id)) }, "Album"),
        op ? h("button", { class: "btn sm danger ml-auto", onClick: () => removeDialog({ scope: d.scope, itemIds: [itemId], title: `${t.artist} — ${t.title}`, after: () => d.close() }) }, "Remove…") : null),
      !t.exists ? h("div", { class: "notice bad mb" }, h("div", { class: "body" }, "File not found on disk at this path.")) : null,
      h("table", { class: "mini-tbl" }, ...keys.filter(k => t[k] !== undefined && t[k] !== "" && t[k] !== null).map(k => h("tr", {}, h("td", {}, k), h("td", { class: "wrap-anywhere" }, k === "length" ? fmt.mmss(t[k]) : k === "added" || k === "mtime" ? fmt.datetime(t[k]) : k === "bitrate" ? Math.round(t[k] / 1000) + " kbps" : String(t[k]))))),
      t.lyrics ? h("details", { class: "acc mt" }, h("summary", {}, "Lyrics"), h("div", { class: "acc-body pre-wrap" }, t.lyrics)) : null);
  };
  load();
}

export function modifyDialog({ scope, albumId = null, itemIds = null, query = "", album = false, current = {}, after } = {}) {
  const rows = h("div", { class: "stack" });
  const addRow = (k = "", v = "") => {
    const key = h("input", { class: "input sm mono w-180", placeholder: "field", value: k, list: "beet-fields" });
    const val = h("input", { class: "input sm", placeholder: "value (empty = clear the field)", value: v ?? "" });
    const r = h("div", { class: "row nowrap" }, key, val, h("button", { class: "btn xs ghost", onClick: () => r.remove() }, "✕"));
    rows.appendChild(r);
  };
  Object.entries(current).filter(([, v]) => v !== undefined).slice(0, 4).forEach(([k, v]) => addRow(k, v));
  if (!rows.children.length) addRow();
  const dl = h("datalist", { id: "beet-fields" }, ...COMMON_FIELDS.map(f => h("option", { value: f })));
  const noMove = h("input", { type: "checkbox" }), noWrite = h("input", { type: "checkbox" });
  const target = albumId ? `album_id:${albumId}${album ? " (album row + its tracks)" : ""}` : itemIds ? `${itemIds.length} track${itemIds.length > 1 ? "s" : ""}` : query;
  const collect = () => { const mods = {}; for (const r of rows.children) { const k = r.children[0].value.trim(); if (k) mods[k] = r.children[1].value; } return mods; };
  // Starts the job and resolves its id, or null when the user backed out.
  const run = async (apply) => {
    const mods = collect(); if (!Object.keys(mods).length) throw new Error("no fields");
    const body = { album_id: albumId, item_ids: itemIds, query, album, mods, no_move: noMove.checked, no_write: noWrite.checked, apply };
    let r;
    try {
      r = await api("/api/library/modify", body);
    } catch (e) {
      if (e.status === 409 && e.data?.needs_confirm) {
        const n = e.data.count;
        if (!(await confirm({ title: `Modify ${fmt.num(n)} rows?`, body: `This will update ${fmt.num(n)} matching rows (${Object.keys(mods).join(", ")}).`, ok: "Apply", danger: true, typed: n > 50 ? String(n) : "" }))) return null;
        r = await api("/api/library/modify", { ...body, confirm_count: n });
      } else throw e;
    }
    if (!r.ok) throw new Error(r.error);
    toast(r.job?.status === "queued" ? `modify ${jobStartLabel(r.job)} — check the job log` : (apply ? "modify running — check the job log" : "dry-run started — review the log, then Run for real"), r.job?.status === "queued" ? "info" : (apply ? "ok" : ""));
    // the outcome outlives this modal and the sheet it came from; only `after` belongs to the caller
    if (apply) libraryJobDone(r.job.id).then((res) => { if (res && after && scope.alive()) after(r, res); });
    return r.job.id;
  };
  // The job drawer opens once this modal is gone, so it lands on top with its own history entry.
  const start = async (apply, close) => { const id = await run(apply); if (id) { await close(); openJob(id); } };
  modal({ title: "Modify tags", wide: true, body: h("div", { class: "stack" },
    h("div", { class: "hint" }, "Scope: ", h("code", { class: "mono" }, target), ". Runs ", h("code", { class: "mono" }, "beet modify"), " in the beets container. ", h("b", {}, "Dry-run"), " prints the plan without ", h("code", {}, "-y"), " (nothing changes); ", h("b", {}, "Apply"), " writes tags and re-paths files unless told not to."),
    dl, rows, h("button", { class: "btn xs ghost", onClick: () => addRow() }, "+ field"),
    h("div", { class: "row" }, h("label", { class: "row small" }, noMove, " don't move files (-M)"), h("label", { class: "row small" }, noWrite, " don't write tags (-W)"))),
    actions: [{ label: "Dry-run", cls: "", keep: true, onClick: (close) => start(false, close) }, { label: "Apply", cls: "primary", keep: true, onClick: async (close) => { if (await confirm({ title: "Apply modify?", body: `Fields ${Object.keys(collect()).join(", ")} on ${target}.`, ok: "Apply" })) await start(true, close); } }] });
}

export function removeDialog({ scope, artists = [], albumIds = [], itemIds = [], title = "", after } = {}) {
  const body = h("div", { class: "stack" }, h("div", { class: "skel" }, h("div"), h("div"), h("div")));
  let plan = null;
  const block = h("input", { type: "checkbox" }), park = h("input", { type: "checkbox", checked: true }), unfollow = h("input", { type: "checkbox", checked: true }), huge = h("input", { type: "checkbox" });
  const reason = h("input", { class: "input sm", placeholder: "reason (optional, lands in the manifest + audit trail)", maxlength: 200 });
  const typed = h("input", { class: "input mono", placeholder: "" });
  const optRow = (inp, lbl, sub, on = true) => h("label", { class: "opt-row" + (on ? "" : " off") }, inp, h("div", {}, h("div", { class: "lbl" }, lbl), h("div", { class: "sub" }, sub)));
  const m = modal({ title: "Remove from library", wide: true, body, actions: [
    { label: "Remove", cls: "danger", keep: true, onClick: async (close) => {
      if (!plan || plan.empty) throw new Error("nothing to remove");
      if (plan.preflight && !plan.preflight.ok) throw new Error("storage is not ready in the beets container — " + plan.preflight.error);
      if (plan.typed_confirm) { const want = plan.artists.length === 1 ? plan.artists[0] : "REMOVE"; if (typed.value.trim() !== want) { toast(`type ${want} to confirm`, "warn"); typed.focus(); return; } }
      let r;
      try {
        r = await api("/api/library/remove", { artists, album_ids: albumIds, item_ids: itemIds, confirm: { fingerprint: plan.fingerprint, tracks: plan.tracks }, block: block.checked, drop_wants: park.checked, unfollow: unfollow.checked, reason: reason.value.trim(), allow_huge: huge.checked });
      } catch (e) { if (e.status === 409 && e.data.plan) { toast("The library changed — review the updated plan", "warn"); await load(); return; } throw e; }
      if (!r.ok) throw new Error(r.error);
      await close();   // the job drawer must open after this modal's history entry is gone
      const side = r.side || {};
      const queued = r.job?.status === "queued";
      toast(`Removal ${jobStartLabel(r.job)}${side.wants_parked ? ` · ${side.wants_parked} wants parked until it finishes` : ""}`, queued ? "info" : "ok");
      refreshStatusSoon(); openJob(r.job.id);
      // the outcome outlives this modal and the sheet it came from; only `after` belongs to the caller
      libraryJobDone(r.job.id).then((res) => {
        if (!res) return;
        const j = res.job || {}, out = res.result || {};
        if (j.status === "cancelled") {
          toast("Removal cancelled", "warn", 5000);
        } else {
          const good = out.ok === true || j.exit_code === 0 || j.status === "ok" || j.status === "done";
          toast(good ? `Removal finished · ${fmt.num(out.moved ?? 0)} files → quarantine · ${fmt.num(out.albums_removed ?? 0)} albums${out.errors ? ` · ${out.errors} errors` : ""}` : `Removal ended: ${j.status || "unknown"} — check the job log`, good && !out.errors ? "ok" : "warn", 7000);
        }
        refreshStatusSoon();
        if (after && scope.alive()) after(r, res);
      });
    } }] });
  async function load() {
    try { plan = await api("/api/library/remove/plan", { artists, album_ids: albumIds, item_ids: itemIds }); }
    catch (e) { mount(body, h("div", { class: "notice bad" }, e.message)); return; }
    if (!m.scope.alive()) return;
    if (plan.empty) { mount(body, h("div", { class: "empty" }, h("div", { class: "big" }, "∅"), "Nothing matched — the library may have changed.")); return; }
    const artistLevel = artists.length > 0;
    block.checked = artistLevel && !plan.blocked.length;
    const singleArtist = plan.artists.length === 1;
    typed.placeholder = `type ${singleArtist ? plan.artists[0] : "REMOVE"} to confirm`;
    const stat = (k, v, d) => h("div", { class: "stat" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v), d ? h("div", { class: "d" }, d) : null);
    mount(body,
      title ? h("div", { class: "b" }, title) : null,
      h("div", { class: "hint" }, "Files ", h("b", {}, "move"), " to ", store.status?.quarantine_dir ? h("code", { class: "mono" }, store.status.quarantine_dir + "/library_prune/<run>/") : "the quarantine library_prune directory", " and their beets rows are dropped through the Library API. Every file, row and attribute is journaled, so the removal can be ", h("b", {}, "undone"), " from Library → Removed. Nothing is deleted."),
      h("div", { class: "plan-stats" },
        stat("Tracks", fmt.num(plan.tracks), plan.lossless ? `${fmt.num(plan.lossless)} lossless` : ""),
        stat("Albums", fmt.num(plan.album_rows), plan.partial_albums ? `+${plan.partial_albums} partial` : "whole rows"),
        stat("Size", "~" + fmt.bytes(plan.est_bytes), "estimated"),
        stat("Artists", fmt.num(plan.artists.length), plan.artists.slice(0, 2).join(", ") + (plan.artists.length > 2 ? "…" : ""))),
      h("div", { class: "plan-list list" }, ...plan.albums.map(a => h("div", { class: "item" }, cover(a.has_art && a.album_id ? libArtUrl(a.album_id) : (a.rgid ? artUrl(a.rgid) : ""), {}), h("div", { class: "main" }, h("div", { class: "t" }, a.album || "(no album)"), h("div", { class: "s" }, a.artist, a.year ? ` · ${a.year}` : "")), h("div", { class: "end" }, h("span", { class: "badge " + (a.full ? "bad" : "warn") }, a.full ? `${a.tracks} tracks · whole album` : `${a.tracks} of ${a.total} tracks`)))),
        plan.albums_total > plan.albums.length ? h("div", { class: "item muted small" }, `… ${plan.albums_total - plan.albums.length} more albums`) : null),
      plan.too_many ? h("div", { class: "notice warn" }, h("div", { class: "body" }, h("b", {}, `${fmt.num(plan.tracks)} tracks. `), "That is above the safety cap — tick the override below if this is really intended.")) : null,
      !plan.console ? h("div", { class: "notice bad" }, h("div", { class: "body" }, "The beets console is offline (docker socket not mounted) — removal jobs cannot start.")) : null,
      plan.preflight && !plan.preflight.ok ? h("div", { class: "notice bad" }, h("div", { class: "body" }, h("b", {}, "Storage is not ready in the beets container. "), plan.preflight.error, " — the job would refuse. Check your volume mount in the beets container and retry.")) : null,
      plan.blocked.length ? h("div", { class: "notice info" }, h("div", { class: "body" }, "Already on the import blocklist: ", plan.blocked.join(", "))) : null,
      h("div", { class: "stack gap-sm" },
        optRow(block, `Block ${singleArtist ? plan.artists[0] : "these artists"} from future imports`, "Adds the exact albumartist name(s) to artist_blocklist.txt. The watcher routes future downloads to the quarantine directory and huntarr stops wanting them.", true),
        plan.open_wants ? optRow(park, `Park ${plan.open_wants} open want${plan.open_wants > 1 ? "s" : ""}`, "Skips huntarr wants for these artists/albums so nothing is re-downloaded while the files sit in quarantine.") : null,
        plan.followed?.length ? optRow(unfollow, `Unfollow ${plan.followed.join(", ")}`, "Stops the release watch for them.") : null,
        plan.too_many ? optRow(huge, "Override the size cap", `Allow more than ${fmt.num(5000)} tracks in one removal.`) : null),
      reason,
      plan.typed_confirm ? h("div", { class: "stack gap-xs" }, h("div", { class: "hint" }, "This is a large or artist-wide removal."), typed) : null);
    if (plan.typed_confirm) typed.focus();
  }
  load();
  return m;
}

export function blockButton(name, blocked, { cls = "btn sm", after } = {}) {
  if (!can("operator")) return blocked ? h("span", { class: "badge bad", title: "on the import blocklist" }, "blocked") : null;
  const b = h("button", { class: cls + (blocked ? " good" : " danger") }, blocked ? "Unblock" : "Block");
  b.onclick = action(b, async (e) => {
    e?.stopPropagation?.();
    if (!blocked) {
      if (!(await confirm({ title: `Block ${name}?`, body: "Future downloads tagged with this albumartist go to the quarantine directory instead of the library, and any open huntarr wants for the artist are parked. Existing files stay.", ok: "Block", danger: true }))) return;
      const r = await api("/api/library/blocklist", { add: [name] });
      toast(r.added?.length ? `Blocked ${name}${r.wants_parked ? ` · ${r.wants_parked} wants parked` : ""}` : `${name} was already blocked`, "ok");
    } else {
      const r = await api("/api/library/blocklist", { remove: [name] });
      toast(r.removed?.length ? `Unblocked ${name}` : `${name} was not on the list`, "ok");
    }
    after && after(!blocked);
  });
  return b;
}

// Undo puts a removal's files and beets rows back. It never touches the import
// blocklist, so an artist blocked alongside the removal stays blocked.
export function confirmUndoRemoval(tracks) {
  return confirm({ title: "Undo this removal?", body: `Moves ${fmt.num(tracks)} files back to their original paths (never overwriting) and re-inserts the exact beets rows. The import blocklist is not changed: if you blocked the artist, unblock it on the Blocklist page.`, ok: "Undo" });
}

// Starts undoing a removal and resolves its job id.
export async function undoRemoval(id) {
  const j = await startLibraryJob("/api/library/removal/undo", { id }); if (!j.ok) throw new Error(j.error);
  toastJobStart(j.job, "Undo");
  return j.job.id;
}

export async function openRemoval(id) {
  const d = drawer({ title: "Removal", wide: true, body: h("div", { class: "skel" }, h("div"), h("div")) });
  let r;
  try { r = await api(`/api/library/removal?id=${encodeURIComponent(id)}`); } catch (e) { mount(d.body, h("div", { class: "notice bad" }, e.message)); return; }
  if (!d.scope.alive()) return;
  d.setTitle(`Removal · ${r.artists.join(", ") || r.id}`);
  const op = can("operator");
  const undoBtn = r.undone_ts || !op ? null : h("button", { class: "btn sm primary", onClick: action(null, async () => {
    if (!(await confirmUndoRemoval(r.tracks))) return;
    const job = await undoRemoval(r.id);
    d.close().then(() => openJob(job));
  }) }, "Undo removal");
  mount(d.body,
    h("div", { class: "row mb" }, r.undone_ts ? h("span", { class: "badge ok" }, `undone ${fmt.datetime(r.undone_ts)}`) : h("span", { class: "badge bad" }, "in quarantine"), r.errors ? h("span", { class: "badge warn" }, `${r.errors} errors`) : null, h("span", { class: "muted small" }, `${fmt.datetime(r.ts)} · by ${r.requested_by || "?"}${r.reason ? ` · ${r.reason}` : ""}`), h("span", { class: "ml-auto" }), undoBtn),
    h("div", { class: "plan-stats mb" }, h("div", { class: "stat" }, h("div", { class: "k" }, "Files"), h("div", { class: "v" }, fmt.num(r.tracks))), h("div", { class: "stat" }, h("div", { class: "k" }, "Album rows"), h("div", { class: "v" }, fmt.num(r.albums))), h("div", { class: "stat" }, h("div", { class: "k" }, "Size"), h("div", { class: "v" }, fmt.bytes(r.bytes))), h("div", { class: "stat" }, h("div", { class: "k" }, "Extras"), h("div", { class: "v" }, fmt.num(r.extras)))),
    h("div", { class: "mono xs muted mb wrap-anywhere" }, r.run_dir),
    r.errors_detail?.length ? h("div", { class: "notice bad mb" }, h("div", { class: "body" }, ...r.errors_detail.slice(0, 5).map(e => h("div", {}, e.error || JSON.stringify(e))))) : null,
    r.jobs?.length ? h("div", { class: "list card mb" }, ...r.jobs.map(j => h("div", { class: op ? "item click" : "item", onClick: op ? () => openJob(j.id) : null }, h("div", { class: "main" }, h("div", { class: "t small" }, j.title), h("div", { class: "s" }, jobWhenText(j))), h("div", { class: "end" }, statusBadge(j.status))))) : null,
    r.album_rows.length ? h("div", { class: "section-title" }, `Albums (${r.album_rows.length})`) : null,
    r.album_rows.length ? h("div", { class: "list card mb" }, ...r.album_rows.map(a => h("div", { class: "item" }, h("div", { class: "main" }, h("div", { class: "t small" }, `${a.artist} — ${a.album}`), h("div", { class: "s" }, a.year || "", a.art ? " · art moved" : ""))))) : null,
    h("div", { class: "section-title" }, `Files (${r.items.length})`),
    h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, h("th", {}, "Title"), h("th", {}, "Artist"), h("th", {}, "Album"), h("th", {}, "State"), h("th", {}, "Original path"))),
      h("tbody", {}, ...r.items.slice(0, 500).map(e => h("tr", {}, h("td", { class: "b" }, e.title || ""), h("td", { class: "muted" }, e.artist || ""), h("td", { class: "muted" }, e.album || ""), h("td", {}, e.error ? h("span", { class: "badge bad" }, "error") : e.moved ? h("span", { class: "badge ok" }, "moved") : h("span", { class: "badge dim" }, "row only")), h("td", { class: "mono xs muted wrap-anywhere" }, e.src)))))));
}
