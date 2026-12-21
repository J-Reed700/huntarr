import { api, h, mount, fmt, action, busy, sel, setQuery, navigate, link, refreshStatusSoon, setTopActions, modal, promptText, can, route } from "../app.js";
import { isOpen, requestable } from "../core/status.js";
import { toast } from "../core/toast.js";
import { passToast } from "../core/pass.js";
import { openWant, wantBadge, openAlbum, createTabs, statCard, debouncedInput } from "./_shared.js";

const syncChecks = (container, key, on) => {
  container.querySelectorAll(".check[data-sel-key]").forEach((c) => {
    if (c.dataset.selKey === key) c.classList.toggle("on", on);
  });
};

export default {
  async render(root, r, scope) {
    const op = can("operator");
    const defs = [["playlists", "Playlists", ["id"]], ["albums", "Saved albums"], ["liked", "Liked songs"], ["artists", "Followed artists"]];
    const head = h("div", {});
    const tabCtl = createTabs(scope, defs, r.q.tab || "playlists", (tab, { scope, out, reload }) => ({
      playlists: () => playlists(scope, out, reload),
      albums: () => albums(scope, out),
      liked: () => liked(scope, out),
      artists: () => artists(scope, out),
    })[tab]());
    mount(root, h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Spotify"), h("div", { class: "sub" }, "Every playlist, saved album, liked song and followed artist — read from Music Scout's local cache, annotated against beets. Pick what to hunt; the pass does the rest."))), head, tabCtl.el, tabCtl.out);

    let lastHeadSig = "", lastJob = null, prevJobStatus = null, lastSyncKey = "", syncRequested = false, syncBaselineKey = "";
    async function triggerSync(body, { started = "Sync started", already = "Sync already running", reset } = {}) {
      const baseline = lastSyncKey;
      const wantReset = reset !== undefined ? reset : lastJob?.status !== "running";
      const req = { ...body, reset: wantReset };
      let r;
      try {
        r = await api("/api/spotify/sync", req);
      } catch (e) {
        if (e.status === 409) { toast(already, "warn"); return; }
        throw e;
      }
      if (r.status === "started") {
        syncRequested = true;
        syncBaselineKey = baseline;
        toast(started, "ok");
        paintHead();
      } else if (r.status === "cooldown") {
        toast(`Cooling down ${fmt.dur(r.cooldown_s)}`, "warn");
      } else {
        toast(already, "warn");
      }
    }
    if (op) setTopActions(h("button", { class: "btn sm", onClick: action(null, () => triggerSync({ scope: "all" })) }, "⟳ Sync all"));

    async function paintHead() {
      let ov; try { ov = await api("/api/spotify/overview"); } catch { return; }
      if (!scope.alive()) return;
      tabCtl.paint({
        playlists: ov?.counts?.playlists,
        albums: ov?.counts?.saved_albums,
        liked: ov?.counts?.liked,
        artists: ov?.counts?.artists,
      });
      const job = ov.job;
      const st = job?.status;
      const curSyncKey = job ? `${st || ""}:${job.gen || ""}:${job.updated_ts || ""}` : "";
      const syncFinished = (prevJobStatus === "running" && st && st !== "running")
        || (syncRequested && st && st !== "running" && curSyncKey !== syncBaselineKey);
      lastJob = job || null;
      prevJobStatus = st || null;
      lastSyncKey = curSyncKey;

      const w = ov.wants_from_spotify || {};
      const donePls = job?.cursor?.done_ids?.length || 0;
      const headSig = JSON.stringify([ov.sync_ready, st, job?.scope, job?.plan?.[0], donePls, job?.requests, job?.new_wants, job?.detail, ov.cooldown_s > 0 ? Math.floor(ov.cooldown_s / 10) : 0, ov.stale, ov.playlists?.total, ov.playlists?.hunting, ov.playlists?.mirroring, w.wanted, w.grabbed, w.done]);
      if (headSig !== lastHeadSig) {
        lastHeadSig = headSig;
        let bar = null;
        if (!ov.sync_ready) bar = h("div", { class: "notice warn" }, h("div", { class: "body" }, h("b", {}, "Spotify sync needs an sp_dc cookie. "), op ? h("span", {}, "Paste it in ", h("a", { href: "#/settings?tab=spotify" }, "Settings → Spotify"), " — the whole library syncs in ~2 minutes.") : "Ask an operator to connect Spotify."));
        else if (st === "running") bar = h("div", { class: "notice info" }, h("span", { class: "dot ok pulse" }), h("div", { class: "body" }, h("b", {}, "Syncing "), `${job.scope} · stage ${job.plan?.[0] || "…"} · ${job.requests} requests · ${job.new_wants} new wants`, job.detail ? ` · ${job.detail}` : ""));
        else if (st === "partial") {
          const totalPls = ov.playlists?.total;
          const progress = job?.plan?.[0] === "playlist_tracks" && totalPls ? `${donePls}/${totalPls} playlists cached · ` : (job?.plan?.[0] ? `paused at ${job.plan[0]} · ` : "");
          bar = h("div", { class: "notice warn" }, h("div", { class: "body" }, h("b", {}, "Sync paused (budget reached). "), `${progress}${job.requests || 0} requests · ${job.new_wants || 0} new wants. `, op ? h("button", { class: "btn xs primary", onClick: action(null, () => triggerSync({ scope: "all" }, { reset: false, started: "Continuing sync" })) }, "Continue") : null));
        }
        else if (st === "error") bar = h("div", { class: "notice bad" }, h("div", { class: "body" }, h("b", {}, "Last sync failed: "), job.detail, " ", op ? h("button", { class: "btn xs", onClick: action(null, () => triggerSync({ scope: "all", ignore_cooldown: true }, { reset: true, started: "Retrying sync" })) }, "Retry") : null));
        else if (ov.cooldown_s > 0) bar = h("div", { class: "notice warn" }, h("div", { class: "body" }, h("b", {}, "Rate-limited. "), `Spotify asked us to wait ${fmt.dur(ov.cooldown_s)}. The cache below keeps working.`));
        else if (ov.stale) bar = h("div", { class: "notice info" }, h("div", { class: "body" }, "Cache is older than 24h — a pass will re-crawl", op ? h("span", {}, ", or ", h("button", { class: "btn xs", onClick: action(null, () => triggerSync({ scope: "all" })) }, "sync now")) : "."));
        mount(head, bar, h("div", { class: "row mb small muted" }, `${ov.playlists.total} playlists · ${ov.playlists.hunting} hunting · ${ov.playlists.mirroring} mirroring · wants from Spotify: ${w.wanted || 0} wanted, ${w.grabbed || 0} downloading, ${w.done || 0} done`));
      }
      if (syncFinished) {
        syncRequested = false;
        syncBaselineKey = "";
        if (st === "done") toast(`Sync complete${job.new_wants ? ` · ${fmt.num(job.new_wants)} new wants` : ""}`, "ok");
        else if (st === "partial") toast("Sync paused (budget reached) — cache updated", "info");
        tabCtl.go();
      }
    }
    scope.poll(paintHead, 6000);

    // ---------------- playlists ----------------
    async function playlists(scope, out, reload) {
      const curId = route().q.id;
      if (curId) return playlistDetail(scope, out, curId, reload);
      mount(out, h("div", { class: "skel" }, h("div"), h("div"), h("div")));
      const res = await api("/api/spotify/playlists");
      if (!scope.alive()) return;
      const q = h("input", { class: "input", placeholder: "filter playlists", style: { maxWidth: "280px" } });
      const list = h("div", {});
      const paint = () => {
        const rows = res.playlists.filter(p => p.name.toLowerCase().includes(q.value.toLowerCase()));
        mount(list, h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, h("th", {}, "Playlist"), h("th", { class: "num" }, "Tracks"), h("th", {}, "Cache"), h("th", {}, "Hunt"), h("th", {}, "Mirror"), h("th", {}, "Wants"), h("th", {}))),
          h("tbody", {}, ...rows.map(p => {
            const w = p.wants || {};
            return h("tr", { class: "click", onClick: () => { setQuery({ id: p.spotify_id }); reload(); } },
              h("td", {}, h("div", { class: "b" }, p.name), h("div", { class: "muted xs" }, p.owner || "")),
              h("td", { class: "num" }, p.track_count),
              h("td", {}, h("span", { class: "badge " + (p.tracks_state === "ok" ? "ok" : p.tracks_state ? "warn" : "dim") }, p.tracks_state || "not crawled"), p.tracks_synced_ts ? h("div", { class: "muted xs" }, fmt.ago(p.tracks_synced_ts)) : null),
              h("td", {}, toggle(p, "hunt", "warn")), h("td", {}, toggle(p, "mirror", "good")),
              h("td", { class: "small" }, w.wanted ? h("span", { class: "badge wanted" }, `${w.wanted} wanted`) : null, " ", w.grabbed ? h("span", { class: "badge grabbed" }, `${w.grabbed} dl`) : null, " ", w.done ? h("span", { class: "badge done" }, `${w.done} done`) : null),
              h("td", {}, op ? h("div", { class: "actions" }, h("button", { class: "btn xs", title: "re-crawl this playlist", onClick: action(null, (e) => { e.stopPropagation(); return triggerSync({ scope: "playlist", id: p.spotify_id }, { started: "Refreshing" }); }) }, "⟳")) : null));
          })))));
      };
      q.addEventListener("input", paint);
      mount(out, h("div", { class: "hint mb" }, h("b", {}, "Hunt"), " feeds the playlist's albums into the want queue (default off — connecting Spotify can never mass-download). ", h("b", {}, "Mirror"), " recreates it in Navidrome from owned tracks. Open a playlist for track-level control."),
        h("div", { class: "filterbar" }, q, op ? h("button", { class: "btn sm ghost ml-auto", onClick: () => pasteUrl(reload) }, "+ Add playlist by URL") : null), list);
      paint();
    }
    function toggle(p, field, cls) {
      return h("button", { class: `toggle ${cls}` + (p[field] ? " on" : ""), disabled: !op, onClick: op ? action(null, async (e) => { e.stopPropagation(); const btn = e.currentTarget; /* null after the await — capture first */ const on = !btn.classList.contains("on"); const baseline = lastSyncKey; const r = await api("/api/playlist_toggle", { id: p.spotify_id, field, value: on }); p[field] = on ? 1 : 0; btn.classList.toggle("on", on); passToast(field !== "hunt" ? (r.sync_started ? "Crawling playlist tracks…" : on && r.mirror_started ? "Mirroring to Navidrome…" : "") : on ? `Hunt on: ${r.added} new wants, ${r.moved} back in the queue` : `Hunt off: ${r.moved} wants idle`, r, on ? "ok" : ""); if (r.sync_started) { syncRequested = true; syncBaselineKey = baseline; paintHead(); } refreshStatusSoon(); }) : (e) => e.stopPropagation() });
    }
    function pasteUrl(reload) {
      const inp = h("input", { class: "input", placeholder: "https://open.spotify.com/playlist/…" });
      modal({ title: "Register a playlist", body: h("div", { class: "stack" }, h("p", { class: "hint" }, "Any playlist — yours or public. It appears in the roster with Hunt/Mirror off."), inp), actions: [{ label: "Add", cls: "primary", onClick: async () => { const baseline = lastSyncKey; const r = await api("/api/resolve_url", { url: inp.value.trim() }); passToast(r.detail || "added", r); if (r.sync_started) { syncRequested = true; syncBaselineKey = baseline; paintHead(); } reload(); } }] });
    }

    async function playlistDetail(scope, out, pid, reload) {
      mount(out, h("div", { class: "skel" }, h("div"), h("div"), h("div")));
      const d = await api(`/api/spotify/playlist_tracks?id=${encodeURIComponent(pid)}`);
      if (!scope.alive()) return;
      let mode = "tracks", filt = "all", segHost;   // segHost: built by segEl() while the page is assembled
      const s = d.summary;
      const body = h("div", {});
      const albumKey = (t) => t.want_key || t.album_id || `manual:${t.artist}:${t.album}`;
      sel.configure("albums", [
        { label: "Hunt selected", role: "operator", onClick: async (items) => { const r = await api("/api/spotify/request", { items, source: `playlist:${d.name}` }); passToast(`${r.added} queued · ${r.skipped_owned} already owned`, r); sel.clear(); refreshStatusSoon(); reload(); } },
        { label: "Un-want", cls: "danger", role: "operator", onClick: async (items) => { const r = await api("/api/spotify/drop", { keys: items.map(i => i.want_key || i.album_id || i.key) }); toast(`${r.dropped} dropped`); sel.clear(); refreshStatusSoon(); reload(); } },
        { label: "→ Navidrome playlist", cls: "", role: "operator", onClick: async (items) => { const name = await promptText({ title: "Navidrome playlist name", value: d.name + " (picks)" }); if (!name) return; const tracks = d.tracks.filter(t => items.some(i => i.key === albumKey(t))).map(t => ({ title: t.title, artist: t.artist })); const r = await api("/api/make_playlist", { name, tracks }); toast(`${r.matched}/${r.total} matched → “${r.name || name}”`, "ok"); } },
      ]);
      const paint = () => {
        const rows = (mode === "tracks" ? d.tracks : d.albums).filter(x => filt === "all" || (filt === "owned" ? x.owned : filt === "missing" ? (!x.owned && requestable(x.want)) : filt === "wanted" ? isOpen(x.want?.status) : filt === "partial" ? (!x.owned && x.have) : true));
        const table = h("table", { class: "table" }, h("thead", {}, h("tr", {}, op ? h("th", {}) : null, mode === "tracks" ? h("th", {}, "Track") : null, h("th", {}, "Album"), h("th", {}, "Artist"), h("th", { class: "num" }, mode === "tracks" ? "Time" : "In playlist"), h("th", {}, "Library"), h("th", {}))),
          h("tbody", {}, ...rows.map(x => {
            const key = mode === "tracks" ? albumKey(x) : (x.want_key || x.key);
            const item = { key, want_key: x.want_key || key, album_id: x.album_id, artist: x.artist, album: x.album, year: x.year, album_total: x.album_total };
            const chk = op ? h("span", { class: "check" + (sel.has(key) ? " on" : ""), dataset: { selKey: key }, onClick: (e) => { e.stopPropagation(); syncChecks(body, key, sel.toggle(key, item)); } }, "✓") : null;
            return h("tr", { class: "click", onClick: () => { if (x.beets_album_id) openAlbum(x.beets_album_id); else if (isOpen(x.want?.status)) openWant(x.want.id); } },
              op ? h("td", {}, chk) : null, mode === "tracks" ? h("td", { class: "b" }, x.title, x.liked ? h("span", { class: "acc", title: "liked" }, " ♥") : null) : null,
              h("td", {}, x.album, x.year ? h("span", { class: "muted xs" }, ` ${x.year}`) : null), h("td", { class: "muted" }, x.artist),
              h("td", { class: "num" }, mode === "tracks" ? fmt.mmss(x.duration_s) : `${x.tracks}/${x.album_total || "?"}`),
              h("td", {}, libBadge(x)),
              h("td", {}, op ? h("div", { class: "actions" }, !x.owned && requestable(x.want) ? h("button", { class: "btn xs primary", onClick: action(null, async (e) => { e.stopPropagation(); const r = await api("/api/spotify/request", { items: [item], source: `playlist:${d.name}` }); passToast(r.added ? "Hunting the album" : "already owned / queued", r, r.added ? "ok" : "warn"); refreshStatusSoon(); reload(); }) }, x.have ? "Complete" : "Hunt album") : null) : null));
          })));
        mount(body, rows.length ? h("div", { class: "table-wrap" }, table) : h("div", { class: "empty" }, "nothing matches"));
      };
      mount(out,
        h("div", { class: "row mb" }, h("a", { class: "btn sm ghost", href: "#", onClick: (e) => { e.preventDefault(); setQuery({ id: "" }); reload(); } }, "← Playlists"), h("h2", { style: { fontSize: "18px" } }, d.name), h("span", { class: "muted small" }, `${d.track_count} tracks · cache ${d.state || "?"} · ${d.synced_ts ? fmt.ago(d.synced_ts) : "never"}`),
          h("span", { class: "ml-auto" }), h("label", { class: "toggle-row small" }, "Hunt ", toggle({ spotify_id: pid, hunt: d.hunt }, "hunt", "warn")), h("label", { class: "toggle-row small" }, "Mirror ", toggle({ spotify_id: pid, mirror: d.mirror }, "mirror", "good")),
          op ? h("button", { class: "btn sm", onClick: action(null, () => triggerSync({ scope: "playlist", id: pid }, { started: "Refreshing" })) }, "⟳ Refresh") : null),
        h("div", { class: "stats mb" },
          statCard("Tracks", fmt.num(s.tracks), `${s.owned} owned`, () => { filt = "all"; paint(); }), statCard("Albums", fmt.num(s.albums), `${s.albums_owned} owned`, () => { mode = "albums"; filt = "all"; paintSeg(); paint(); }),
          statCard("Missing albums", fmt.num(s.albums - s.albums_owned - s.albums_wanted), "not owned, not queued", () => { mode = "albums"; filt = "missing"; paintSeg(); paint(); }, "warn"), statCard("Queued", fmt.num(s.albums_wanted), "in the queue", () => { mode = "albums"; filt = "wanted"; paintSeg(); paint(); })),
        h("div", { class: "filterbar" }, segEl(), h("div", { class: "chips" }, ...[["all", "All"], ["missing", "Missing"], ["partial", "Partial"], ["wanted", "Queued"], ["owned", "Owned"]].map(([k, l]) => h("span", { class: "chip" + (filt === k ? " active" : ""), onClick: (e) => { filt = k; [...e.currentTarget.parentNode.children].forEach(c => c.classList.remove("active")); e.currentTarget.classList.add("active"); paint(); } }, l))),
          op ? h("button", { class: "btn sm ml-auto", onClick: () => { for (const a of d.albums) if (!a.owned && requestable(a.want)) { const k = a.want_key || a.key; sel.set(k, { key: k, want_key: a.want_key || k, album_id: a.album_id, artist: a.artist, album: a.album, year: a.year, album_total: a.album_total }, true); } paint(); toast(`${sel.values().length} albums selected`); } }, "Select all missing") : null),
        body);
      function segEl() { segHost = h("div", { class: "seg sm" }); paintSeg(); return segHost; }
      function paintSeg() { mount(segHost, ...[["tracks", "Tracks"], ["albums", "Albums"]].map(([k, l]) => h("button", { class: mode === k ? "active" : "", onClick: () => { mode = k; paintSeg(); paint(); } }, l))); }
      paint();
    }

    // ---------------- saved albums ----------------
    async function albums(scope, out) {
      let q = "", sort = "name", filt = "", offset = 0, rows = [], total = 0, loadGen = 0;
      const input = debouncedInput(scope, { placeholder: "filter", style: { maxWidth: "260px" }, onInput: (v) => { q = v; load(); } });
      const list = h("div", {});
      sel.configure("albums", [
        { label: "Hunt selected", role: "operator", onClick: async (items) => { const r = await api("/api/spotify/request", { items, source: "saved_albums" }); passToast(`${r.added} queued · ${r.skipped_owned} owned`, r); sel.clear(); refreshStatusSoon(); load(); } },
        { label: "Un-want", cls: "danger", role: "operator", onClick: async (items) => { const r = await api("/api/spotify/drop", { keys: items.map(i => i.want_key || i.album_id) }); toast(`${r.dropped} dropped`); sel.clear(); load(); } },
      ]);
      mount(out, h("div", { class: "filterbar" }, input,
        h("select", { class: "select sm", onChange: (e) => { sort = e.target.value; load(); } }, ...[["name", "Album"], ["artist", "Artist"], ["year", "Year"], ["added", "Recently saved"]].map(([v, l]) => h("option", { value: v }, l))),
        h("div", { class: "chips" }, ...[["", "All"], ["missing", "Missing"], ["partial", "Partial"], ["wanted", "Queued"], ["owned", "Owned"]].map(([k, l]) => h("span", { class: "chip" + (filt === k ? " active" : ""), onClick: (e) => { filt = k; [...e.currentTarget.parentNode.children].forEach(c => c.classList.remove("active")); e.currentTarget.classList.add("active"); load(); } }, l))),
        op ? h("button", { class: "btn sm ml-auto", onClick: () => { for (const a of rows) if (!a.owned && requestable(a.want)) sel.set(a.want_key || a.album_id, item(a), true); toast(`${sel.values().length} selected`); paint(); } }, "Select all missing on page") : null), list);
      const item = (a) => ({ want_key: a.want_key, album_id: a.album_id, artist: a.artist, album: a.name, year: a.year, album_total: a.total_tracks });
      async function load(more = false) {
        const myGen = ++loadGen;
        const nextOffset = more ? offset + 100 : 0;
        let r;
        try { r = await api(`/api/spotify/saved_albums?q=${encodeURIComponent(q)}&sort=${encodeURIComponent(sort)}&filter=${encodeURIComponent(filt)}&offset=${encodeURIComponent(nextOffset)}`); } catch (e) { if (myGen === loadGen && scope.alive()) mount(list, h("div", { class: "notice bad" }, e.message)); return; }
        if (myGen !== loadGen || !scope.alive()) return;
        offset = nextOffset;
        rows = more ? rows.concat(r.albums) : r.albums; total = r.total; paint();
      }
      function paint() {
        mount(list, h("div", { class: "muted small mb" }, `${fmt.num(rows.length)} of ${fmt.num(total)}`), h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, op ? h("th", {}) : null, h("th", {}, "Album"), h("th", {}, "Artist"), h("th", { class: "num" }, "Year"), h("th", { class: "num" }, "Tracks"), h("th", {}, "Library"), h("th", {}))),
          h("tbody", {}, ...rows.map(a => { const k = a.want_key || a.album_id; const chk = op ? h("span", { class: "check" + (sel.has(k) ? " on" : ""), onClick: (e) => { e.stopPropagation(); chk.classList.toggle("on", sel.toggle(k, item(a))); } }, "✓") : null;
            return h("tr", { class: "click", onClick: () => { if (a.beets_album_id) openAlbum(a.beets_album_id); else if (isOpen(a.want?.status)) openWant(a.want.id); } }, op ? h("td", {}, chk) : null, h("td", { class: "b" }, a.name), h("td", { class: "muted" }, a.artist), h("td", { class: "num" }, a.year || ""), h("td", { class: "num" }, a.total_tracks || ""), h("td", {}, libBadge(a)),
              h("td", {}, op ? h("div", { class: "actions" }, !a.owned && requestable(a.want) ? h("button", { class: "btn xs primary", onClick: action(null, async (e) => { e.stopPropagation(); const r = await api("/api/spotify/request", { items: [item(a)], source: "saved_albums" }); passToast(r.added ? "Hunting" : "owned / queued", r, r.added ? "ok" : "warn"); refreshStatusSoon(); load(); }) }, a.have ? "Complete" : "Hunt") : null) : null)); })))),
          rows.length < total ? h("button", { class: "btn mt", onClick: (e) => busy(e.currentTarget, load(true)) }, "Load more") : null);
      }
      await load();
    }

    // ---------------- liked ----------------
    async function liked(scope, out) {
      let q = "", filt = "", offset = 0, rows = [], total = 0, loadGen = 0;
      const input = debouncedInput(scope, { placeholder: "filter", style: { maxWidth: "260px" }, onInput: (v) => { q = v; load(); } });
      const list = h("div", {});
      const key = (t) => t.want_key || t.album_id || `manual:${t.artist}:${t.album}`;
      const item = (t) => ({ want_key: t.want_key, album_id: t.album_id, artist: t.artist, album: t.album, year: t.year, album_total: t.album_total });
      sel.configure("albums", [
        { label: "Hunt selected albums", role: "operator", onClick: async (items) => { const r = await api("/api/spotify/request", { items, source: "liked" }); passToast(`${r.added} queued · ${r.skipped_owned} owned`, r); sel.clear(); refreshStatusSoon(); load(); } },
        { label: "Un-want", cls: "danger", role: "operator", onClick: async (items) => { const r = await api("/api/spotify/drop", { keys: items.map(i => i.want_key || i.album_id || `manual:${i.artist}:${i.album}`) }); toast(`${r.dropped} dropped`); sel.clear(); load(); } },
        { label: "→ Navidrome playlist", role: "operator", onClick: async (items) => { const name = await promptText({ title: "Navidrome playlist name", value: "Liked picks" }); if (!name) return; const tracks = rows.filter(t => items.some(i => (i.want_key || i.album_id || `manual:${i.artist}:${i.album}`) === key(t))).map(t => ({ title: t.title, artist: t.artist })); const r = await api("/api/make_playlist", { name, tracks }); toast(`${r.matched}/${r.total} matched → “${r.name || name}”`, "ok"); } },
      ]);
      mount(out, h("div", { class: "hint mb" }, "A liked song is hunted as its whole album (the no-singletons rule)."), h("div", { class: "filterbar" }, input,
        h("div", { class: "chips" }, ...[["", "All"], ["missing", "Missing"], ["partial", "Partial"], ["wanted", "Queued"], ["owned", "Owned"]].map(([k, l]) => h("span", { class: "chip" + (filt === k ? " active" : ""), onClick: (e) => { filt = k; [...e.currentTarget.parentNode.children].forEach(c => c.classList.remove("active")); e.currentTarget.classList.add("active"); load(); } }, l)))), list);
      async function load(more = false) {
        const myGen = ++loadGen;
        const nextOffset = more ? offset + 100 : 0;
        let r;
        try { r = await api(`/api/spotify/liked?q=${encodeURIComponent(q)}&filter=${encodeURIComponent(filt)}&offset=${encodeURIComponent(nextOffset)}`); } catch (e) { if (myGen === loadGen && scope.alive()) mount(list, h("div", { class: "notice bad" }, e.message)); return; }
        if (myGen !== loadGen || !scope.alive()) return;
        offset = nextOffset;
        rows = more ? rows.concat(r.tracks) : r.tracks; total = r.total;
        mount(list, h("div", { class: "muted small mb" }, `${fmt.num(rows.length)} of ${fmt.num(total)}`), h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, op ? h("th", {}) : null, h("th", {}, "Track"), h("th", {}, "Album"), h("th", {}, "Artist"), h("th", { class: "num" }, "Time"), h("th", {}, "Library"), h("th", {}))),
          h("tbody", {}, ...rows.map(t => { const k = key(t); const chk = op ? h("span", { class: "check" + (sel.has(k) ? " on" : ""), dataset: { selKey: k }, onClick: (e) => { e.stopPropagation(); syncChecks(list, k, sel.toggle(k, item(t))); } }, "✓") : null;
            return h("tr", { class: "click", onClick: () => { if (t.beets_album_id) openAlbum(t.beets_album_id); else if (isOpen(t.want?.status)) openWant(t.want.id); } }, op ? h("td", {}, chk) : null, h("td", { class: "b" }, t.title), h("td", {}, t.album), h("td", { class: "muted" }, t.artist), h("td", { class: "num" }, fmt.mmss(t.duration_s)), h("td", {}, libBadge(t)),
              h("td", {}, op ? h("div", { class: "actions" }, !t.owned && requestable(t.want) ? h("button", { class: "btn xs primary", onClick: action(null, async (e) => { e.stopPropagation(); const r = await api("/api/spotify/request", { items: [item(t)], source: "liked" }); passToast(r.added ? "Hunting the album" : "owned / queued", r, r.added ? "ok" : "warn"); refreshStatusSoon(); load(); }) }, "Hunt album") : null) : null)); })))),
          rows.length < total ? h("button", { class: "btn mt", onClick: (e) => busy(e.currentTarget, load(true)) }, "Load more") : null);
      }
      await load();
    }

    // ---------------- artists ----------------
    async function artists(scope, out) {
      let q = "", loadGen = 0;
      const input = debouncedInput(scope, { placeholder: "filter", style: { maxWidth: "260px" }, onInput: (v) => { q = v; load(); } });
      const list = h("div", {});
      mount(out, h("div", { class: "hint mb" }, "Artists you follow on Spotify. “Follow in Music Scout” resolves the name on MusicBrainz and turns on release watching."), h("div", { class: "filterbar" }, input), list);
      async function load() {
        const myGen = ++loadGen;
        let r;
        try { r = await api(`/api/spotify/artists?q=${encodeURIComponent(q)}`); } catch (e) { if (myGen === loadGen && scope.alive()) mount(list, h("div", { class: "notice bad" }, e.message)); return; }
        if (myGen !== loadGen || !scope.alive()) return;
        const total = r.total ?? r.artists.length;
        mount(list,
          total > r.artists.length ? h("div", { class: "muted small mb" }, `Showing ${fmt.num(r.artists.length)} of ${fmt.num(total)}`) : null,
          h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, h("th", {}, "Artist"), h("th", {}, "Genres"), h("th", { class: "num" }, "Library albums"), h("th", {}, "Music Scout"), h("th", {}))),
          h("tbody", {}, ...r.artists.map(a => h("tr", {}, h("td", { class: "b" }, a.name), h("td", { class: "muted small" }, (a.genres || "").split(",").slice(0, 3).join(", ")), h("td", { class: "num" }, a.library_albums ?? ""), h("td", {}, a.music_scout_followed ? h("span", { class: "badge ok" }, "following") : h("span", { class: "badge dim" }, "—")),
            h("td", {}, h("div", { class: "actions" }, op && !a.music_scout_followed ? h("button", { class: "btn xs primary", onClick: action(null, async () => { const r = await api("/api/follow_by_name", { name: a.name }); toast(r.added ? `Following ${r.name}` : "Already following", "ok"); load(); }) }, "Follow in Music Scout") : null,
              h("button", { class: "btn xs", onClick: () => navigate(link("discover", { q: a.name, kind: "artist" })) }, "Discography"),
              a.library_albums ? h("button", { class: "btn xs", onClick: () => navigate(link("library", {}, "artist", a.name)) }, "Shelf") : null))))))));
      }
      await load();
    }
    tabCtl.go();
  },
};
function libBadge(x) {
  if (isOpen(x.want?.status)) return wantBadge(x.want);
  if (x.owned) return h("span", { class: "badge ok" }, `owned${x.have ? " · " + x.have : ""}`);
  if (x.have) return h("span", { class: "badge warn" }, `${x.have}/${x.expected || "?"}`);
  if (x.want) return h("span", { class: "badge " + x.want.status }, x.want.status);
  return h("span", { class: "badge dim" }, "missing");
}
