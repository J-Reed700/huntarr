/* MusicBrainz re-match modal — strategy-driven across album, track, and artist. */
import { api, h, mount, fmt, toast, errToast, busy, modal, cover, artUrl } from "../app.js";
import { invalidateFacetCache } from "./_filters.js";
import { logView, setLog, waitForJob } from "./_primitives.js";
import { openJob } from "./_jobs_drawer.js";

const fmtMs = (ms) => (ms ? fmt.mmss(Math.round(ms / 1000)) : "");
const activeStyle = (on) => (on ? "outline:1px solid var(--accent);border-radius:6px" : "");

const STRATEGIES = {
  album: {
    heading: (c) => `Re-match album · ${c.artist} — ${c.album}`,
    initialQuery: (c) => [c.artist, c.album].filter(Boolean).join(" "),
    structuredParams: (c) => ({ artist: c.artist || "", album: c.album || "" }),
    placeholder: "Search artist + album, or paste a MusicBrainz release / release-group URL or UUID…",
    options: [
      { key: "fetch_art", label: "Fetch & embed cover art", default: true },
      { key: "move", label: "Re-path files", default: true },
      { key: "from_scratch", label: "From scratch", default: false, title: "Erase existing broken tags before applying the MusicBrainz release" },
      { key: "allow_unmatched", label: "Allow unmatched extra tracks", default: false, title: "Apply even if the local folder has bonus/extra tracks not on this release" },
    ],
    renderRow(it, { active, onPick, ctx }) {
      const trackMatch = ctx.localTracks && it.tracks === ctx.localTracks;
      return h("div", { class: "item click" + (active ? " active" : ""), style: activeStyle(active), onClick: onPick },
        cover(it.rgid ? artUrl(it.rgid) : "", {}),
        h("div", { class: "main" },
          h("div", { class: "t small" }, it.album, it.disambiguation ? h("span", { class: "muted" }, ` (${it.disambiguation})`) : null),
          h("div", { class: "s" }, [it.artist, it.date || it.year || "", it.country, it.format, it.label].filter(Boolean).join(" · "))),
        h("div", { class: "end row" },
          it.tracks ? h("span", { class: "badge " + (trackMatch ? "ok" : "dim") }, `${it.tracks} tr`) : null,
          it.status && it.status !== "Official" ? h("span", { class: "badge warn" }, it.status) : null,
          active ? h("span", { class: "badge ok" }, "selected") : null));
    },
    async renderPreview(sel, { el, ctx, cache, isCurrent }) {
      if (!el.isConnected) return;
      mount(el, h("div", { class: "card mt" },
        h("div", { class: "row between mb" }, h("div", { class: "b" }, `Selected release: ${sel.artist} — ${sel.album}`), h("span", { class: "mono xs muted" }, sel.id)),
        h("div", { class: "skel" }, h("div"), h("div"))));
      let det = cache.get(sel.id);
      if (!det) {
        try {
          det = await api(`/api/library/rematch/release?id=${encodeURIComponent(sel.id)}`);
          cache.set(sel.id, det);
        } catch (e) {
          if (el.isConnected && isCurrent(sel.id)) {
            mount(el, h("div", { class: "notice warn mt" }, `Tracklist preview unavailable (${e.message}), but you can still dry-run or apply.`));
          }
          return;
        }
      }
      if (!el.isConnected || !isCurrent(det.id)) return;
      const trs = det.tracklist || [];
      mount(el, h("div", { class: "card mt" },
        h("div", { class: "row between mb" },
          h("div", { class: "b" }, `${det.artist} — ${det.album}`, det.year ? ` (${det.year})` : ""),
          h("span", { class: "mono xs muted" }, det.id)),
        h("div", { class: "row mb small muted" },
          det.format ? h("span", { class: "badge dim" }, det.format) : null,
          det.country ? h("span", { class: "badge dim" }, det.country) : null,
          det.label ? h("span", {}, det.label) : null,
          ctx.localTracks
            ? h("span", { class: "badge " + (trs.length === ctx.localTracks ? "ok" : "warn") }, `${trs.length} MB tracks vs ${ctx.localTracks} local`)
            : h("span", { class: "badge dim" }, `${trs.length} tracks`)),
        trs.length
          ? h("div", { class: "table-wrap", style: "max-height:180px;overflow:auto" },
            h("table", { class: "table" },
              h("thead", {}, h("tr", {}, h("th", { class: "num" }, "#"), h("th", {}, "Title"), h("th", {}, "Artist"), h("th", { class: "num" }, "Time"))),
              h("tbody", {}, ...trs.map(t => h("tr", {},
                h("td", { class: "num muted" }, (det.discs > 1 ? `${t.disc}-` : "") + t.number),
                h("td", { class: "b" }, t.title),
                h("td", { class: "muted small" }, t.artist !== det.artist ? t.artist : ""),
                h("td", { class: "num muted small" }, fmtMs(t.length_ms)))))))
          : h("div", { class: "hint small" }, "No tracklist returned by MusicBrainz.")));
    },
    buildPayload: (_sel, ctx, opts) => ({
      album_id: ctx.albumId,
      from_scratch: !!opts.from_scratch,
      allow_unmatched: !!opts.allow_unmatched,
      fetch_art: !!opts.fetch_art,
      move: !!opts.move,
    }),
  },

  track: {
    heading: (c) => `Re-match song · ${c.artist} — ${c.title}`,
    initialQuery: (c) => [c.artist, c.title].filter(Boolean).join(" "),
    structuredParams: (c) => ({ artist: c.artist || "", title: c.title || "" }),
    placeholder: "Search artist + song title, or paste a MusicBrainz recording URL / UUID…",
    options: [
      { key: "move", label: "Re-path file", default: true },
      { key: "update_album", label: "Also update album tags", default: false, title: "Also overwrite this track's album, year, and album MBID" },
    ],
    renderRow(it, { active, onPick, ctx }) {
      const sec = it.length_ms ? Math.round(it.length_ms / 1000) : 0;
      const lenClose = ctx.localLength && sec && Math.abs(sec - Math.round(ctx.localLength)) <= 4;
      return h("div", { class: "item click" + (active ? " active" : ""), style: activeStyle(active), onClick: onPick },
        cover(it.rgid ? artUrl(it.rgid) : "", {}),
        h("div", { class: "main" },
          h("div", { class: "t small" }, it.title, it.disambiguation ? h("span", { class: "muted" }, ` (${it.disambiguation})`) : null),
          h("div", { class: "s" }, [it.artist, it.album, it.year || ""].filter(Boolean).join(" · "))),
        h("div", { class: "end row" },
          sec ? h("span", { class: "badge " + (lenClose ? "ok" : "dim") }, fmt.mmss(sec)) : null,
          active ? h("span", { class: "badge ok" }, "selected") : null));
    },
    renderPreview(sel, { el }) {
      if (!el.isConnected) return;
      mount(el, h("div", { class: "card mt" },
        h("div", { class: "row between" }, h("div", { class: "b" }, `${sel.artist} — ${sel.title}`), h("span", { class: "mono xs muted" }, sel.id)),
        h("div", { class: "muted small mt" },
          sel.album ? `Release: ${sel.album}${sel.year ? ` (${sel.year})` : ""}` : "No release linked",
          sel.length_ms ? ` · ${fmtMs(sel.length_ms)}` : "")));
    },
    buildPayload: (sel, ctx, opts) => ({
      item_id: ctx.itemId,
      title: sel.title,
      track_artist: sel.artist,
      artist_id: sel.artist_id || "",
      album: sel.album || "",
      year: sel.year || 0,
      release_id: sel.release_id || "",
      rgid: sel.rgid || "",
      update_album: !!opts.update_album,
      move: !!opts.move,
    }),
  },

  artist: {
    heading: (c) => `Re-match artist · ${c.artist}`,
    initialQuery: (c) => (c.artist || "").trim(),
    structuredParams: () => ({}),
    placeholder: "Search artist name, or paste a MusicBrainz artist URL / UUID…",
    options: [
      { key: "fetch_art", label: "Fetch missing art", default: true },
      { key: "move", label: "Re-path files", default: true },
    ],
    renderRow(it, { active, onPick }) {
      return h("div", { class: "item click" + (active ? " active" : ""), style: activeStyle(active), onClick: onPick },
        h("div", { class: "main" },
          h("div", { class: "t small" }, it.name),
          h("div", { class: "s" }, [it.sort_name && it.sort_name !== it.name ? `sort: ${it.sort_name}` : "", it.extra].filter(Boolean).join(" · "))),
        h("div", { class: "end row" }, active ? h("span", { class: "badge ok" }, "selected") : null));
    },
    renderPreview(sel, { el, ctx }) {
      if (!el.isConnected) return;
      mount(el, h("div", { class: "card mt" },
        h("div", { class: "row between" }, h("div", { class: "b" }, `${ctx.artist} → ${sel.name}`), h("span", { class: "mono xs muted" }, sel.id)),
        h("div", { class: "muted small mt" }, `Sort name: ${sel.sort_name}`, sel.extra ? ` · ${sel.extra}` : "")));
    },
    buildPayload: (sel, ctx, opts) => ({
      artist: ctx.artist,
      new_name: sel.name,
      sort_name: sel.sort_name || "",
      fetch_art: !!opts.fetch_art,
      move: !!opts.move,
    }),
  },
};

export function rematchDialog(opts = {}) {
  const kind = opts.kind || "album";
  const strat = STRATEGIES[kind];
  if (!strat) throw new Error(`unknown rematch kind: ${kind}`);

  const initialQuery = strat.initialQuery(opts);
  const qInput = h("input", { class: "input flex-1", value: initialQuery, placeholder: strat.placeholder });
  const searchBtn = h("button", { class: "btn sm primary" }, "Search MB");
  const resultsEl = h("div", { class: "stack gap-sm" });
  const previewEl = h("div", {});
  const dryRunEl = h("div", {});
  const statusEl = h("div", { class: "hint small" });

  const checkboxes = Object.fromEntries(
    strat.options.map((o) => [o.key, h("input", { type: "checkbox", checked: o.default })])
  );
  const readOpts = () => Object.fromEntries(
    Object.entries(checkboxes).map(([k, el]) => [k, el.checked])
  );

  let selected = null;
  let items = [];
  let searchGen = 0;
  let dryTimer = null;
  let closed = false;
  const previewCache = new Map();

  let footerButtons = [];
  const syncFooterButtons = () => {
    for (const b of footerButtons) b.disabled = !selected;
  };

  const selectItem = (it) => {
    selected = it;
    if (dryTimer) { clearTimeout(dryTimer); dryTimer = null; }
    mount(dryRunEl);
    syncFooterButtons();
    renderList();
    if (!selected) {
      mount(previewEl);
      return;
    }
    strat.renderPreview(selected, {
      el: previewEl,
      ctx: opts,
      cache: previewCache,
      isCurrent: (id) => !closed && selected?.id === id,
    });
  };

  const renderList = () => {
    if (!items.length) {
      mount(resultsEl, h("div", { class: "empty small" }, "No MusicBrainz matches found. Try a broader query or paste a MusicBrainz URL / UUID."));
      return;
    }
    mount(
      resultsEl,
      h("div", { class: "list card", style: "max-height:240px;overflow:auto" },
        ...items.map((it) => strat.renderRow(it, { active: selected?.id === it.id, onPick: () => selectItem(it), ctx: opts })))
    );
  };

  const doSearch = async () => {
    const q = qInput.value.trim();
    if (!q) return;
    const myGen = ++searchGen;
    selected = null;
    syncFooterButtons();
    mount(previewEl);
    mount(dryRunEl);
    mount(resultsEl, h("div", { class: "skel" }, h("div"), h("div"), h("div")));
    statusEl.textContent = "Searching MusicBrainz…";

    const params = new URLSearchParams({ kind });
    if (q === initialQuery) {
      const sp = strat.structuredParams(opts);
      const hasStruct = Object.values(sp).some(Boolean);
      if (hasStruct) {
        for (const [k, v] of Object.entries(sp)) if (v) params.set(k, v);
      } else {
        params.set("q", q);
      }
    } else {
      params.set("q", q);
    }

    try {
      const r = await busy(searchBtn, api(`/api/library/rematch/search?${params.toString()}`));
      if (closed || myGen !== searchGen || !qInput.isConnected) return;
      items = r.items || [];
      statusEl.textContent = `${items.length} result${items.length === 1 ? "" : "s"} from MusicBrainz`;
      renderList();
      if (items.length === 1) selectItem(items[0]);
    } catch (e) {
      if (closed || myGen !== searchGen || !qInput.isConnected) return;
      statusEl.textContent = "";
      mount(resultsEl, h("div", { class: "notice bad" }, e.message));
    }
  };

  const watchDryRunInline = (jobId) => {
    if (dryTimer) { clearTimeout(dryTimer); dryTimer = null; }
    const logEl = logView();
    logEl.style.maxHeight = "200px";
    const head = h("div", { class: "row between mb small" }, h("span", { class: "b" }, "Dry-run preview"), h("span", { class: "muted" }, "running…"));
    mount(dryRunEl, h("div", { class: "card mt" }, head, logEl));
    const poll = async () => {
      if (closed || !dryRunEl.isConnected) return;
      try {
        const r = await api(`/api/jobs/tail?id=${encodeURIComponent(jobId)}&bytes=32768`);
        if (closed || !dryRunEl.isConnected) return;
        setLog(logEl, r.text || "(waiting for beets output…)");
        logEl.scrollTop = logEl.scrollHeight;
        if (r.job.status === "running") {
          dryTimer = setTimeout(poll, 1000);
        } else {
          head.lastChild.textContent = r.job.status === "ok" ? "ready — review diff below" : `finished (${r.job.status})`;
        }
      } catch (e) {
        if (!closed && dryRunEl.isConnected) head.lastChild.textContent = e.message;
      }
    };
    poll();
  };

  const submit = async (apply, closeModal) => {
    if (!selected) throw new Error("Select a MusicBrainz match first");
    const picked = selected;
    const body = { kind, mbid: picked.id, apply, ...strat.buildPayload(picked, opts, readOpts()) };
    const r = await api("/api/library/rematch", body);
    if (!r.ok) throw new Error(r.error || "re-match failed");

    if (!apply) {
      toast("Dry-run running — streaming preview below", "");
      watchDryRunInline(r.job.id);
      return;
    }

    toast("Re-match started — watch the job log", "ok");
    // Open Job drawer BEFORE closeModal() so history.pushState runs first and
    // closeModal() destroys the modal synchronously without firing an async history.back() popstate!
    openJob(r.job.id);
    closeModal();
    waitForJob(r.job.id).then((res) => {
      const ok = res?.job?.status === "ok" || res?.job?.exit_code === 0;
      invalidateFacetCache();
      if (ok) {
        if (opts.after) opts.after(picked, res);
      } else if (res?.job) {
        toast(`Re-match failed (${res.job.status}) — check the job log`, "bad");
      }
    });
  };

  searchBtn.onclick = doSearch;
  qInput.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); doSearch(); } };

  const m = modal({
    title: strat.heading(opts),
    wide: true,
    onClose: () => {
      closed = true;
      if (dryTimer) { clearTimeout(dryTimer); dryTimer = null; }
    },
    body: h("div", { class: "stack" },
      opts.currentMbid ? h("div", { class: "muted xs mono" }, `Current MBID: ${opts.currentMbid}`) : h("div", { class: "muted xs" }, "Currently has no MusicBrainz ID."),
      h("div", { class: "row nowrap" }, qInput, searchBtn),
      statusEl,
      resultsEl,
      previewEl,
      dryRunEl,
      h("div", { class: "row mt small" }, ...strat.options.map((o) => h("label", { class: "check", title: o.title || "" }, checkboxes[o.key], o.label)))),
    actions: [
      { label: "Dry run", cls: "", keep: true, onClick: (close) => submit(false, close) },
      { label: "Apply re-match", cls: "primary", keep: true, onClick: (close) => submit(true, close) },
    ],
  });

  // Disable Dry run / Apply until a candidate is selected (skip index 0 which is Close)
  footerButtons = [...m.box.querySelectorAll(".modal-foot .btn")].slice(1);
  syncFooterButtons();

  if (initialQuery) doSearch();
  return m;
}
