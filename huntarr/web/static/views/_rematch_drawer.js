/* Interactive Acoustic + MusicBrainz Album Re-Matcher drawer (Picard/SongKong workflow). */
import { api, h, mount, fmt, busy, action, drawer, confirm, cover, can, loadError } from "../app.js";
import { toast } from "../core/toast.js";
import { startLibraryJob, toastJobStart } from "./_primitives.js";
import { openJob } from "./_jobs_drawer.js";

const ALBUM_DIFF_FIELDS = [
  ["albumartist", "Album artist"],
  ["album", "Album"],
  ["year", "Year"],
  ["original_year", "Original year"],
  ["label", "Label"],
  ["catalognum", "Catalog #"],
  ["albumtype", "Type"],
  ["mb_albumid", "MB album ID"],
  ["mb_releasegroupid", "MB release group"],
];

function confBadge(conf) {
  const pct = Math.round((conf || 0) * 100);
  const cls = pct >= 90 ? "ok" : pct >= 70 ? "warn" : "dim";
  return h("span", { class: `badge ${cls}` }, `${pct}% match`);
}

export async function openRematch(albumId, { after } = {}) {
  const d = drawer({
    title: "Match & Fix Album",
    wide: true,
    body: h("div", { class: "skel" }, h("div"), h("div"), h("div")),
  });
  const op = can("operator");
  let data = null;
  let selectedIdx = 0;

  const queryInp = h("input", {
    class: "input sm flex-1",
    placeholder: "Optional MusicBrainz search override (e.g. artist:\"Artist\" AND release:\"Album\")",
  });
  const acoustCb = h("input", { type: "checkbox", checked: true });
  const resultsHost = h("div", { class: "stack gap-md" });

  async function runPreview() {
    mount(resultsHost, h("div", { class: "hint" }, "Fingerprinting & searching MusicBrainz candidates…"), h("div", { class: "skel" }, h("div"), h("div")));
    try {
      data = await api("/api/studio/rematch/preview", {
        album_id: albumId,
        query: queryInp.value.trim(),
        use_acoustid: acoustCb.checked,
      });
      if (!d.scope.alive()) return;
      selectedIdx = 0;
      const cur = data.current || {};
      d.setTitle(`Match & Fix · ${cur.albumartist || ""} — ${cur.album || ""}`);
      paintResults();
    } catch (e) {
      if (d.scope.alive()) mount(resultsHost, loadError(e, runPreview, "Preview failed: "));
    }
  }

  function paintResults() {
    const cands = data?.candidates || [];
    if (!cands.length) {
      mount(resultsHost, h("div", { class: "empty" }, "No MusicBrainz release candidates matched. Try a manual search query above."));
      return;
    }
    const sel = cands[selectedIdx] || cands[0];
    const albDiff = sel.album_diff || { before: {}, after: {}, changed_fields: [] };
    const changedSet = new Set(albDiff.changed_fields || []);

    const candCards = h(
      "div",
      { class: "stack gap-xs" },
      ...cands.map((c, idx) =>
        h(
          "div",
          {
            class: "item click rematch-cand" + (idx === selectedIdx ? " active" : ""),
            onClick: () => {
              selectedIdx = idx;
              paintResults();
            },
          },
          cover(c.art_url || "", { size: "sm" }),
          h(
            "div",
            { class: "main" },
            h("div", { class: "t small b" }, c.title, c.year ? h("span", { class: "muted" }, ` · ${c.year}`) : null),
            h(
              "div",
              { class: "s xs" },
              c.artist,
              c.country ? ` · ${c.country}` : "",
              c.label ? ` · ${c.label}` : "",
              c.catalognum ? ` (${c.catalognum})` : "",
              ` · ${c.matched_tracks}/${c.total_local_tracks} tracks matched (${c.track_count} on release)`
            )
          ),
          h("div", { class: "end" }, confBadge(c.confidence))
        )
      )
    );

    const albumDiffTable = h(
      "div",
      { class: "table-wrap" },
      h(
        "table",
        { class: "table" },
        h("thead", {}, h("tr", {}, h("th", {}, "Field"), h("th", {}, "Current"), h("th", {}, "Proposed"))),
        h(
          "tbody",
          {},
          ...ALBUM_DIFF_FIELDS.map(([key, label]) => {
            const bef = albDiff.before?.[key] ?? "";
            const aft = albDiff.after?.[key] ?? "";
            const ch = changedSet.has(key);
            return h(
              "tr",
              { class: ch ? "diff-row-changed" : "" },
              h("td", { class: "muted small" }, label),
              h("td", { class: ch ? "diff-old mono xs" : "muted mono xs" }, String(bef || "—")),
              h("td", { class: ch ? "diff-new mono xs b" : "muted mono xs" }, String(aft || "—"))
            );
          })
        )
      )
    );

    const trackDiffTable = h(
      "div",
      { class: "table-wrap" },
      h(
        "table",
        { class: "table" },
        h(
          "thead",
          {},
          h("tr", {}, h("th", { class: "num" }, "#"), h("th", {}, "Current track"), h("th", {}, "Proposed track"), h("th", { class: "num" }, "Δ time"), h("th", {}, "Changes"))
        ),
        h(
          "tbody",
          {},
          ...(sel.tracks || []).map((t) => {
            const bef = t.before || {};
            const aft = t.after;
            const ch = t.changed_fields || [];
            return h(
              "tr",
              { class: ch.length ? "diff-row-changed" : "" },
              h("td", { class: "num mono xs muted" }, `${bef.disc || 1}-${bef.track || "?"}`),
              h(
                "td",
                {},
                h("div", { class: ch.includes("title") ? "diff-old small" : "small" }, bef.title || "(blank)"),
                h("div", { class: "muted xs" }, bef.artist || "", bef.length ? ` · ${fmt.mmss(bef.length)}` : "")
              ),
              aft
                ? h(
                    "td",
                    {},
                    h("div", { class: ch.includes("title") ? "diff-new small b" : "small" }, `${aft.disc}-${aft.track} · ${aft.title}`),
                    h("div", { class: "muted xs" }, aft.artist || "", aft.length ? ` · ${fmt.mmss(aft.length)}` : "")
                  )
                : h("td", { class: "muted small" }, "Unmatched (left unchanged)"),
              h("td", { class: "num mono xs muted" }, t.length_delta_s !== null && t.length_delta_s !== undefined ? `${t.length_delta_s}s` : "—"),
              h("td", {}, ch.length ? h("div", { class: "row gap-xs" }, ...ch.map((f) => h("span", { class: "badge info xs" }, f))) : h("span", { class: "badge dim xs" }, t.matched ? "unchanged" : "skip"))
            );
          })
        )
      )
    );

    const applyBar = op
      ? h(
          "div",
          { class: "row between mt" },
          h("span", { class: "hint" }, "Updates album + matched tracks under LIBRARY_ROWS lock, writes tags, moves to canonical folder, and saves a rollback manifest."),
          h(
            "button",
            {
              class: "btn primary",
              onClick: action(null, async (e) => {
                const ok = await confirm({
                  title: `Apply match “${sel.title}”?`,
                  body: `Applies ${sel.matched_tracks}/${sel.total_local_tracks} matched tracks (${Math.round(sel.confidence * 100)}% confidence), writes embedded tags, and organizes paths. Reversible from Studio → History & Undo.`,
                  ok: "Apply match",
                });
                if (!ok) return;
                const r = await busy(
                  e.currentTarget,
                  startLibraryJob("/api/studio/rematch/apply", {
                    album_id: albumId,
                    release_id: sel.release_id,
                  })
                );
                if (r.ok) {
                  toastJobStart(r.job, "Re-match");
                  openJob(r.job.id);
                  if (after) after();
                } else {
                  toast(r.error || "failed", "bad");
                }
              }),
            },
            `Apply match (${Math.round(sel.confidence * 100)}%)`
          )
        )
      : null;

    mount(
      resultsHost,
      h("div", { class: "section-title" }, `Candidates (${cands.length})`),
      candCards,
      h("div", { class: "section-title" }, "Album metadata diff"),
      albumDiffTable,
      h("div", { class: "section-title" }, `Track-by-track diff (${sel.matched_tracks}/${sel.total_local_tracks} matched)`),
      trackDiffTable,
      applyBar
    );
  }

  const controls = h(
    "form",
    {
      class: "row mb",
      onSubmit: (e) => {
        e.preventDefault();
        runPreview();
      },
    },
    queryInp,
    h("label", { class: "row xs muted nowrap" }, acoustCb, " AcoustID"),
    h("button", { class: "btn sm", type: "submit" }, "Search")
  );

  mount(d.body, controls, resultsHost);
  await runPreview();
}
