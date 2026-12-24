/* Library Studio ("SongKong on Steroids"): Health Score, Fix Pipeline,
   Organize & Naming, Duplicate Editions, Artists & Genres, History & Undo. */
import { api, h, mount, fmt, action, busy, confirm, link, qs, can, navigate, loadError } from "../app.js";
import { toast } from "../core/toast.js";
import { createTabs, coverArt, debouncedInput, openAlbum, openJob, startLibraryJob, toastJobStart } from "./_shared.js";
import { openRematch } from "./_rematch_drawer.js";

function scoreClass(score) {
  if (score >= 90) return "ok";
  if (score >= 75) return "warn";
  return "bad";
}

function pillarBar(label, val) {
  const cls = scoreClass(val);
  return h(
    "div",
    { class: "bar" },
    h("span", { class: "lbl" }, label),
    h("div", { class: `progress ${cls}` }, h("div", { style: { width: `${Math.max(2, val)}%` } })),
    h("span", { class: "n mono" }, `${val}%`)
  );
}

export async function studioView(scope, out) {
  const subDefs = [
    ["overview", "Health"],
    ["pipeline", "Fix Pipeline"],
    ["organize", "Organize & Naming"],
    ["editions", "Editions & Dupes"],
    ["taxonomy", "Artists & Genres"],
    ["history", "History & Undo"],
  ];
  const subCtl = createTabs(scope, subDefs, "overview", (tab, { scope: s, out: target }) => ({
    overview: () => healthTab(s, target),
    pipeline: () => pipelineTab(s, target),
    organize: () => organizeTab(s, target),
    editions: () => editionsTab(s, target),
    taxonomy: () => taxonomyTab(s, target),
    history: () => historyTab(s, target),
  })[tab]());

  mount(out, subCtl.el, subCtl.out);
  await subCtl.go();

  async function launchPipeline(opts, label) {
    if (opts.apply) {
      const ok = await confirm({
        title: `Apply ${label}?`,
        body: "Takes a verified DB backup first, acquires the Beets LIBRARY_ROWS lock, quarantines any duplicates instead of deleting, and records a rollback manifest.",
        ok: "Apply",
      });
      if (!ok) return;
    }
    const r = await startLibraryJob("/api/studio/pipeline", opts);
    if (r.ok) {
      toastJobStart(r.job, label);
      openJob(r.job.id);
    } else {
      toast(r.error || "failed", "bad");
    }
  }

  // ---------------- 1. Health Score & Diagnostic Cards ----------------
  async function healthTab(s, target) {
    mount(target, h("div", { class: "skel" }, h("div"), h("div"), h("div")));
    let hData;
    try {
      hData = await api("/api/studio/health");
    } catch (e) {
      if (s.alive()) mount(target, loadError(e, () => healthTab(s, target)));
      return;
    }
    if (!s.alive()) return;
    if (hData.supported === false) {
      mount(target, h("div", { class: "empty" }, "Library Studio diagnostics require the Beets library backend."));
      return;
    }

    const op = can("operator");
    const id = hData.identity || {};
    const md = hData.metadata || {};
    const dd = hData.dedup || {};
    const tx = hData.taxonomy || {};
    const og = hData.organize || {};
    const en = hData.enrichment || {};
    const tot = hData.totals || {};

    const diagCard = (title, n, blurb, browseHref, fixBtns = []) =>
      h(
        "div",
        { class: "card tight" + (n > 0 ? " warn" : "") },
        h("div", { class: "row between mb-xs" }, h("div", { class: "b" }, title), h("span", { class: `badge ${n > 0 ? "warn" : "ok"}` }, fmt.num(n))),
        h("div", { class: "hint mb" }, blurb),
        h(
          "div",
          { class: "row gap-xs" },
          browseHref ? h("a", { class: "btn xs", href: browseHref }, "Browse") : null,
          ...(op ? fixBtns : [])
        )
      );

    const stageBtn = (stageId, label, apply = false) =>
      h(
        "button",
        {
          class: `btn xs ${apply ? "primary" : ""}`,
          onClick: action(null, () => launchPipeline({ stages: [stageId], apply }, label)),
        },
        label
      );

    const hero = h(
      "div",
      { class: "card studio-hero mb" },
      h(
        "div",
        { class: `score-ring ${scoreClass(hData.score)}` },
        h("div", { class: "score-num" }, String(hData.score)),
        h("div", { class: "score-lbl" }, "HEALTH")
      ),
      h(
        "div",
        { class: "flex-1 stack gap-sm" },
        h(
          "div",
          { class: "row between" },
          h("div", {}, h("h3", { style: { margin: 0 } }, "Library Studio"), h("div", { class: "muted small" }, `${fmt.num(tot.albums)} albums · ${fmt.num(tot.tracks)} tracks · ${fmt.num(tot.artists)} artists`)),
          op
            ? h(
                "div",
                { class: "row gap-xs" },
                h("button", { class: "btn sm", onClick: action(null, () => launchPipeline({ profile: "quick_hygiene", apply: false }, "Quick Hygiene (preview)")) }, "Preview Quick Hygiene"),
                h("button", { class: "btn sm primary", onClick: () => subCtl.switchTo("pipeline") }, "Open Fix Pipeline →")
              )
            : null
        ),
        h(
          "div",
          { class: "bars studio-pillars" },
          pillarBar("Identity & MBIDs", hData.pillars?.identity ?? 0),
          pillarBar("Deduplication", hData.pillars?.dedup ?? 0),
          pillarBar("Taxonomy & Naming", hData.pillars?.taxonomy ?? 0),
          pillarBar("Art & Enrichment", hData.pillars?.enrichment ?? 0)
        )
      )
    );

    mount(
      target,
      hero,
      h("div", { class: "section-title" }, "Identity & Core Metadata"),
      h(
        "div",
        { class: "grid c3 mb" },
        diagCard("Unverified albums (no MBID)", id.missing_mb_album, "Albums missing mb_albumid. Re-match interactively or auto-match >= 90% confidence.", link("library", { tab: "albums", filter: "nombid" }), [stageBtn("rematch_unverified", "Preview auto-match")]),
        diagCard("Tracks missing recording MBID", id.missing_mb_track, "Sync MusicBrainz metadata on MB-linked albums + backfill AcoustID fingerprints.", link("library", { tab: "tracks", filter: "nombid" }), [stageBtn("mbsync_tracks", "Sync MB")]),
        diagCard("Null format / broken tags", (md.null_format || 0) + (md.whitespace_albums || 0) + (md.whitespace_tracks || 0), `${fmt.num(md.null_format)} null-format tracks · ${fmt.num(md.whitespace_tracks)} whitespace titles · ${fmt.num(md.missing_track_num)} missing track #`, link("library", { tab: "tracks", filter: "notrack" }), [stageBtn("core_tags", "Preview repair"), stageBtn("core_tags", "Fix now", true)])
      ),
      h("div", { class: "section-title" }, "Duplicates & Editions"),
      h(
        "div",
        { class: "grid c3 mb" },
        diagCard("Duplicate Release Groups", dd.duplicate_rg_groups, `${fmt.num(dd.duplicate_rg_albums)} albums sharing a MusicBrainz release group. Pick keepers side-by-side.`, null, [h("button", { class: "btn xs primary", onClick: () => subCtl.switchTo("editions") }, "Open Workbench →")]),
        diagCard("Same-album duplicate masters", dd.same_album_track_dups, "Multi-master dupes inside one album folder. Keeps 24-bit > 16-bit > bitrate.", link("library", { tab: "duplicates", scope: "same_album" }), [stageBtn("dedup_masters", "Preview dedup"), stageBtn("dedup_masters", "Collapse", true)]),
        diagCard("Mixed lossless + lossy albums", dd.mixed_quality_albums, "Albums holding both FLAC and MP3/AAC tracks.", link("library", { tab: "albums", filter: "mixed" }), [stageBtn("dedup_masters", "Preview dedup")])
      ),
      h("div", { class: "section-title" }, "Folder Organization, Artists & Genres"),
      h(
        "div",
        { class: "grid c3 mb" },
        diagCard("Folder & filename drift", (og.split_folder_albums || 0) + (og.relocated_files || 0) + (og.zero_year_folders || 0) + (og.blank_title_files || 0), `${fmt.num(og.split_folder_albums)} split folders · ${fmt.num(og.relocated_files)} .relocated · ${fmt.num(og.zero_year_folders)} (0000) dirs · ${fmt.num(og.blank_title_files)} blank-title files`, null, [h("button", { class: "btn xs primary", onClick: () => subCtl.switchTo("organize") }, "Open Organizer →")]),
        diagCard("Genre sprawl & blank tracks", (tx.blank_genre_albums || 0) + (tx.junk_genre_albums || 0), `${fmt.num(tx.distinct_genres)} distinct genres · ${fmt.num(tx.junk_genre_albums)} junk ('Music', etc.) · ${fmt.num(tx.propagatable_genre_tracks)} tracks fillable from album genre`, link("library", { tab: "genres" }), [h("button", { class: "btn xs", onClick: () => subCtl.switchTo("taxonomy") }, "Inspect"), stageBtn("junk_genres", "Clean junk", true)]),
        diagCard("Artist casing & collab ghosts", (tx.artist_case_dupes || 0) + (tx.collab_artists || 0), `${fmt.num(tx.artist_case_dupes)} casing/whitespace dupes · ${fmt.num(tx.collab_artists)} collab strings`, link("library", { tab: "artists" }), [h("button", { class: "btn xs", onClick: () => subCtl.switchTo("taxonomy") }, "Inspect"), stageBtn("collab_artists", "Preview fold")])
      ),
      h("div", { class: "section-title" }, "Cover Art & Audio Enrichment"),
      h(
        "div",
        { class: "grid c3" },
        diagCard("Missing cover art", en.missing_art, "Albums with empty artpath. Fetches & embeds without overwriting existing covers.", link("library", { tab: "albums", filter: "noart" }), [stageBtn("missing_art", "Preview"), stageBtn("missing_art", "Backfill", true)]),
        diagCard("Missing album ReplayGain", en.missing_rg_album, `${fmt.num(en.missing_rg_track)} tracks missing track gain; ${fmt.num(en.missing_rg_album)} albums missing album gain.`, null, [stageBtn("replaygain", "Run ReplayGain", true)]),
        diagCard("Missing BPM / Lyrics", en.missing_bpm, `${fmt.num(en.missing_bpm)} tracks missing BPM · ${fmt.num(en.missing_lyrics)} missing lyrics.`, link("library", { tab: "tracks", filter: "nobpm" }), [stageBtn("audiomuse", "Preview AudioMuse"), stageBtn("lyrics", "Backfill lyrics", true)])
      )
    );
  }

  // ---------------- 2. SongKong-Style Fix Pipeline ----------------
  async function pipelineTab(s, target) {
    mount(target, h("div", { class: "skel" }, h("div"), h("div")));
    let cat;
    try {
      cat = await api("/api/studio/profiles");
    } catch (e) {
      if (s.alive()) mount(target, loadError(e, () => pipelineTab(s, target)));
      return;
    }
    if (!s.alive()) return;
    const op = can("operator");
    const profiles = cat.profiles || [];
    const stages = cat.stages || [];

    let selectedProfile = profiles[0]?.id || "quick_hygiene";
    const checked = new Set(profiles[0]?.stages || []);
    const limitInp = h("input", { class: "input sm w-120 mono", type: "number", min: "0", max: "100000", value: "0", placeholder: "0 = all" });
    const confInp = h("input", { type: "range", min: "70", max: "99", value: "90" });
    const confVal = h("span", { class: "mono small b" }, "90%");
    confInp.oninput = () => { confVal.textContent = `${confInp.value}%`; };

    const profHost = h("div", { class: "grid c3 mb" });
    const stageHost = h("div", { class: "stage-grid mb" });

    function paintProfiles() {
      mount(
        profHost,
        ...profiles.map((p) =>
          h(
            "div",
            {
              class: "card tight click profile-card" + (selectedProfile === p.id ? " active" : ""),
              onClick: () => {
                selectedProfile = p.id;
                checked.clear();
                p.stages.forEach((id) => checked.add(id));
                paintProfiles();
                paintStages();
              },
            },
            h("div", { class: "row between mb-xs" }, h("div", { class: "b" }, p.title), h("span", { class: "badge dim" }, `${p.stages.length} stages`)),
            h("div", { class: "hint" }, p.blurb)
          )
        )
      );
    }

    function paintStages() {
      mount(
        stageHost,
        ...stages.map((st) => {
          const cb = h("input", {
            type: "checkbox",
            checked: checked.has(st.id),
            onChange: () => {
              cb.checked ? checked.add(st.id) : checked.delete(st.id);
              selectedProfile = "custom";
              paintProfiles();
            },
          });
          return h(
            "label",
            { class: "opt-row" },
            cb,
            h(
              "div",
              { class: "flex-1" },
              h("div", { class: "row gap-xs" }, h("span", { class: "lbl" }, st.title), h("span", { class: "badge dim xs" }, st.group), !st.supports_dry_run ? h("span", { class: "badge warn xs" }, "apply-only") : null),
              h("div", { class: "sub" }, st.blurb)
            )
          );
        })
      );
    }

    paintProfiles();
    paintStages();

    const controls = h(
      "div",
      { class: "card row wrap gap-md align-center" },
      h("label", { class: "row xs" }, h("span", { class: "muted small" }, "Per-stage limit (0 = unlimited):"), limitInp),
      h("label", { class: "row xs" }, h("span", { class: "muted small" }, "Auto-match confidence:"), confInp, confVal),
      h("span", { class: "ml-auto" }),
      op
        ? h(
            "div",
            { class: "row gap-xs" },
            h(
              "button",
              {
                class: "btn",
                onClick: action(null, () => {
                  if (!checked.size) return toast("Select at least one stage", "warn");
                  return launchPipeline(
                    {
                      profile: selectedProfile,
                      stages: [...checked],
                      apply: false,
                      limit: Number(limitInp.value) || 0,
                      min_confidence: Number(confInp.value) / 100,
                    },
                    `${selectedProfile} (preview)`
                  );
                }),
              },
              "Preview (Dry-Run)"
            ),
            h(
              "button",
              {
                class: "btn primary",
                onClick: action(null, () => {
                  if (!checked.size) return toast("Select at least one stage", "warn");
                  return launchPipeline(
                    {
                      profile: selectedProfile,
                      stages: [...checked],
                      apply: true,
                      limit: Number(limitInp.value) || 0,
                      min_confidence: Number(confInp.value) / 100,
                    },
                    selectedProfile
                  );
                }),
              },
              "Apply Selected Stages"
            )
          )
        : h("span", { class: "muted small" }, "Operator role required to run jobs.")
    );

    mount(
      target,
      h("div", { class: "hint mb" }, "Pick a preset profile or toggle individual stages. Every Apply run takes a verified SQLite backup first, holds the Beets lock, and writes a rollback manifest."),
      h("div", { class: "section-title" }, "Presets"),
      profHost,
      h("div", { class: "section-title" }, "Pipeline Stages (executed in safe dependency order)"),
      stageHost,
      controls
    );
  }

  // ---------------- 3. Organize & Naming Workbench ----------------
  async function organizeTab(s, target) {
    const op = can("operator");
    const qInp = h("input", { class: "input sm flex-1 mono", placeholder: "Optional beets query scope (empty = whole library)" });
    const mbsyncCb = h("input", { type: "checkbox", checked: false });
    const moveCb = h("input", { type: "checkbox", checked: true });
    const writeCb = h("input", { type: "checkbox", checked: true });
    const sweepCb = h("input", { type: "checkbox", checked: true });
    const outBox = h("div", { class: "stack gap-md" });

    async function loadPreview(includeMove = true) {
      mount(outBox, h("div", { class: "hint" }, includeMove ? "Scanning path drift (beet move -p) and naming anomalies…" : "Scanning naming anomalies…"), h("div", { class: "skel" }, h("div"), h("div")));
      try {
        const res = await api(`/api/studio/organize/preview${qs({ q: qInp.value.trim(), limit: 120, move_preview: includeMove ? 1 : 0 })}`);
        if (!s.alive()) return;
        const pd = res.path_drift || {};
        const an = res.anomalies || {};
        mount(
          outBox,
          h(
            "div",
            { class: "stats" },
            h("div", { class: "stat" }, h("div", { class: "k" }, "Path moves pending"), h("div", { class: "v" }, fmt.num(pd.total_moves || 0))),
            h("div", { class: "stat" }, h("div", { class: "k" }, "Split-folder albums"), h("div", { class: "v" }, fmt.num(an.split_folder_count || 0))),
            h("div", { class: "stat" }, h("div", { class: "k" }, ".relocated files"), h("div", { class: "v" }, fmt.num(an.relocated_count || 0))),
            h("div", { class: "stat" }, h("div", { class: "k" }, "(0000) year dirs"), h("div", { class: "v" }, fmt.num(an.zero_year_count || 0))),
            h("div", { class: "stat" }, h("div", { class: "k" }, "Blank-title files"), h("div", { class: "v" }, fmt.num(an.blank_title_count || 0)))
          ),
          pd.error ? h("div", { class: "notice warn" }, pd.error) : null,
          pd.moves?.length
            ? h(
                "div",
                { class: "card" },
                h("h3", {}, `Folder & Filename Drift (${fmt.num(pd.total_moves)} total, showing ${pd.moves.length})`),
                h(
                  "div",
                  { class: "table-wrap" },
                  h(
                    "table",
                    { class: "table" },
                    h("thead", {}, h("tr", {}, h("th", {}, "Current path"), h("th", {}, "Canonical path"))),
                    h(
                      "tbody",
                      {},
                      ...pd.moves.map((m) =>
                        h("tr", {}, h("td", { class: "diff-old mono xs wrap-anywhere" }, m.old), h("td", { class: "diff-new mono xs wrap-anywhere" }, m.new))
                      )
                    )
                  )
                )
              )
            : h("div", { class: "hint" }, includeMove ? "No folder/filename path drift detected." : "Click 'Preview Path Moves' to compute exact Old → New path diffs."),
          an.blank_titles?.length
            ? h(
                "div",
                { class: "card" },
                h("h3", {}, `Blank-Title Tracks (${an.blank_title_count})`),
                h(
                  "div",
                  { class: "list" },
                  ...an.blank_titles.slice(0, 40).map((b) =>
                    h(
                      "div",
                      { class: "item" },
                      h("div", { class: "main" }, h("div", { class: "t small" }, `${b.artist || "?"} — ${b.album || "?"}`), h("div", { class: "s mono xs" }, b.path)),
                      h(
                        "div",
                        { class: "end row gap-xs" },
                        b.album_id ? h("button", { class: "btn xs", onClick: () => openAlbum(b.album_id) }, "Album") : null,
                        op && b.album_id ? h("button", { class: "btn xs primary", onClick: () => openRematch(b.album_id) }, "Match & Fix…") : null
                      )
                    )
                  )
                )
              )
            : null,
          an.zero_year_albums?.length
            ? h(
                "div",
                { class: "card" },
                h("h3", {}, `(0000) Missing-Year Folders (${an.zero_year_count})`),
                h(
                  "div",
                  { class: "list" },
                  ...an.zero_year_albums.slice(0, 40).map((z) =>
                    h(
                      "div",
                      { class: "item" },
                      h("div", { class: "main" }, h("div", { class: "t small" }, `${z.artist} — ${z.album}`), h("div", { class: "s mono xs" }, z.dir)),
                      h(
                        "div",
                        { class: "end row gap-xs" },
                        h("button", { class: "btn xs", onClick: () => openAlbum(z.album_id) }, "Album"),
                        op ? h("button", { class: "btn xs primary", onClick: () => openRematch(z.album_id) }, "Match & Fix…") : null
                      )
                    )
                  )
                )
              )
            : null
        );
      } catch (e) {
        if (s.alive()) mount(outBox, loadError(e, () => loadPreview(includeMove)));
      }
    }

    const bar = h(
      "div",
      { class: "card stack gap-sm mb" },
      h("div", { class: "row wrap gap-sm" }, qInp, h("button", { class: "btn sm", onClick: action(null, () => loadPreview(true)) }, "Preview Path Moves")),
      op
        ? h(
            "div",
            { class: "row wrap gap-md" },
            h("label", { class: "row xs small" }, mbsyncCb, " Sync MB metadata first (mbsync)"),
            h("label", { class: "row xs small" }, moveCb, " Re-organize folders/files (beet move)"),
            h("label", { class: "row xs small" }, writeCb, " Flush embedded file tags (beet write)"),
            h("label", { class: "row xs small" }, sweepCb, " Sweep empty folders"),
            h("span", { class: "ml-auto" }),
            h(
              "button",
              {
                class: "btn sm primary",
                onClick: action(null, async () => {
                  const ok = await confirm({
                    title: "Organize disk paths & write tags?",
                    body: "Renames folders/files to match Beets' canonical path template, writes metadata tags into files, and removes empty leftover folders.",
                    ok: "Organize now",
                  });
                  if (!ok) return;
                  const r = await startLibraryJob("/api/studio/organize/apply", {
                    query: qInp.value.trim(),
                    mbsync: mbsyncCb.checked,
                    move: moveCb.checked,
                    write: writeCb.checked,
                    sweep_empty: sweepCb.checked,
                  });
                  if (r.ok) {
                    toastJobStart(r.job, "Organize");
                    openJob(r.job.id);
                  } else toast(r.error || "failed", "bad");
                }),
              },
              "Organize & Write Now"
            )
          )
        : null
    );

    mount(target, bar, outBox);
    if (op) await loadPreview(false);
    else mount(outBox, h("div", { class: "hint" }, "Operator role required for disk organize preview."));
  }

  // ---------------- 4. Duplicate Editions Workbench ----------------
  async function editionsTab(s, target) {
    const op = can("operator");
    let q = "";
    let offset = 0;
    let groups = [];
    let total = 0;
    const chosenKeep = new Map();
    const listHost = h("div", { class: "stack gap-md" });
    const ctxRow = h("div", { class: "row between mb" });
    const searchInp = debouncedInput(s, {
      placeholder: "Filter duplicate release groups by artist or album…",
      delay: 300,
      onInput: (v) => { q = v; load(false); },
    });

    async function load(more = false) {
      const nextOff = more ? offset + 30 : 0;
      if (!more) mount(listHost, h("div", { class: "skel" }, h("div"), h("div")));
      try {
        const res = await api(`/api/studio/editions${qs({ q, offset: nextOff, limit: 30 })}`);
        if (!s.alive()) return;
        offset = nextOff;
        groups = more ? groups.concat(res.groups) : res.groups;
        total = res.total;
        for (const g of groups) if (!chosenKeep.has(g.rgid)) chosenKeep.set(g.rgid, g.suggest_keep);
        paint();
      } catch (e) {
        if (s.alive()) mount(listHost, loadError(e, () => load(more)));
      }
    }

    function paint() {
      mount(
        ctxRow,
        h("span", { class: "muted small" }, `${fmt.num(groups.length)} of ${fmt.num(total)} duplicate release groups`),
        op && total
          ? h(
              "div",
              { class: "row gap-xs" },
              h("button", { class: "btn xs", onClick: action(null, () => launchPipeline({ stages: ["consolidate_rgs"], apply: false }, "Consolidate all RGs (preview)")) }, "Preview All"),
              h("button", { class: "btn xs primary", onClick: action(null, () => launchPipeline({ stages: ["consolidate_rgs"], apply: true }, "Consolidate all RGs")) }, "Consolidate All")
            )
          : null
      );
      if (!groups.length) {
        mount(listHost, h("div", { class: "empty" }, h("div", { class: "big" }, "✓"), "No duplicate release groups found."));
        return;
      }
      mount(
        listHost,
        ...groups.map((g) => {
          const runRg = async (apply) => {
            const keepId = chosenKeep.get(g.rgid);
            if (apply) {
              const ok = await confirm({
                title: `Consolidate “${g.artist} — ${g.album}”?`,
                body: `Keeps album #${keepId}, merges unique tracks from the other ${g.count - 1} edition(s), and moves redundant copies to Studio rollback quarantine.`,
                ok: "Consolidate",
              });
              if (!ok) return;
            }
            const r = await startLibraryJob("/api/studio/consolidate_rg", { rgid: g.rgid, keep_album_id: keepId, apply });
            if (r.ok) {
              toastJobStart(r.job, apply ? "Consolidate" : "Preview merge");
              openJob(r.job.id);
            } else toast(r.error || "failed", "bad");
          };
          return h(
            "div",
            { class: "card tight dup-group" },
            h(
              "div",
              { class: "row between mb-xs" },
              h("div", { class: "b" }, `${g.artist} — ${g.album}`, h("span", { class: "badge acc ml-xs" }, `${g.count} editions`)),
              op
                ? h(
                    "div",
                    { class: "row gap-xs" },
                    h("button", { class: "btn xs", onClick: action(null, () => runRg(false)) }, "Preview merge"),
                    h("button", { class: "btn xs primary", onClick: action(null, () => runRg(true)) }, "Consolidate")
                  )
                : null
            ),
            h(
              "div",
              { class: "list" },
              ...g.editions.map((ed) => {
                const isKeep = chosenKeep.get(g.rgid) === ed.id;
                return h(
                  "div",
                  {
                    class: "item dup-row" + (isKeep ? " keep" : ""),
                    onClick: () => { chosenKeep.set(g.rgid, ed.id); paint(); },
                  },
                  h("span", { class: "radio" + (isKeep ? " on" : ""), title: "Keep this edition" }),
                  coverArt(ed, { size: "sm" }),
                  h(
                    "div",
                    { class: "main" },
                    h(
                      "div",
                      { class: "t small" },
                      h("a", { href: "#", onClick: (e) => { e.preventDefault(); e.stopPropagation(); openAlbum(ed.id); } }, ed.album),
                      ed.year ? h("span", { class: "muted" }, ` · ${ed.year}`) : null,
                      ed.label ? h("span", { class: "muted xs" }, ` · ${ed.label}`) : null,
                      isKeep ? h("span", { class: "badge ok xs ml-xs" }, "keeper") : null
                    ),
                    h("div", { class: "s mono xs" }, ed.dir || `album #${ed.id}`)
                  ),
                  h(
                    "div",
                    { class: "end row gap-xs" },
                    h("span", { class: "badge dim" }, `${ed.tracks}${ed.tracktotal ? "/" + ed.tracktotal : ""} trk`),
                    h("span", { class: `badge ${ed.lossless_share >= 1 ? "ok" : ed.lossless_share > 0 ? "warn" : "dim"}` }, `${(ed.formats || "?").toLowerCase()}${ed.max_bitdepth > 16 ? ` ${ed.max_bitdepth}b` : ""}`)
                  )
                );
              })
            )
          );
        }),
        groups.length < total ? h("button", { class: "btn", onClick: (e) => busy(e.currentTarget, load(true)) }, `Load more (${fmt.num(total - groups.length)} left)`) : null
      );
    }

    mount(target, h("div", { class: "filterbar" }, searchInp), ctxRow, listHost);
    await load(false);
  }

  // ---------------- 5. Artists & Genres Cleaner ----------------
  async function taxonomyTab(s, target) {
    mount(target, h("div", { class: "skel" }, h("div"), h("div")));
    let ar, gr;
    try {
      [ar, gr] = await Promise.all([api("/api/studio/artists?limit=80"), api("/api/studio/genres?limit=80")]);
    } catch (e) {
      if (s.alive()) mount(target, loadError(e, () => taxonomyTab(s, target)));
      return;
    }
    if (!s.alive()) return;
    const op = can("operator");

    mount(
      target,
      h(
        "div",
        { class: "grid c2 mb" },
        h(
          "div",
          { class: "card" },
          h(
            "div",
            { class: "row between mb" },
            h("h3", { style: { margin: 0 } }, `Artist Casing & Whitespace (${ar.case_dupes_total})`),
            op && ar.case_dupes_total ? h("button", { class: "btn xs primary", onClick: action(null, () => launchPipeline({ stages: ["core_tags"], apply: true }, "Fix artist casing & whitespace")) }, "Fix all") : null
          ),
          ar.case_dupes.length
            ? h(
                "table",
                { class: "mini-tbl" },
                ...ar.case_dupes.map((g) =>
                  h("tr", {}, h("td", { class: "b" }, g.canonical), h("td", { class: "mono xs muted" }, g.variants.map((v) => `${JSON.stringify(v.name)} (${v.tracks})`).join(" · ")))
                )
              )
            : h("div", { class: "hint" }, "No artist casing/whitespace duplicates.")
        ),
        h(
          "div",
          { class: "card" },
          h(
            "div",
            { class: "row between mb" },
            h("h3", { style: { margin: 0 } }, `Collab Ghost Artists (${ar.collab_ghosts_total})`),
            op && ar.collab_ghosts_total
              ? h(
                  "div",
                  { class: "row gap-xs" },
                  h("button", { class: "btn xs", onClick: action(null, () => launchPipeline({ stages: ["collab_artists"], apply: false }, "Fold collab ghosts (preview)")) }, "Preview"),
                  h("button", { class: "btn xs primary", onClick: action(null, () => launchPipeline({ stages: ["collab_artists"], apply: true }, "Fold collab ghosts")) }, "Fold ghosts")
                )
              : null
          ),
          ar.collab_ghosts.length
            ? h(
                "table",
                { class: "mini-tbl" },
                ...ar.collab_ghosts.slice(0, 25).map((g) =>
                  h("tr", {}, h("td", { class: "diff-old xs" }, g.ghost), h("td", { class: "diff-new xs b" }, `→ ${g.target} (${g.tracks} trk)`))
                )
              )
            : h("div", { class: "hint" }, "No one-off collab ghost artists detected.")
        )
      ),
      h(
        "div",
        { class: "grid c2" },
        h(
          "div",
          { class: "card" },
          h(
            "div",
            { class: "row between mb" },
            h("h3", { style: { margin: 0 } }, `Junk Genres (${gr.junk_total})`),
            op && gr.junk_total
              ? h(
                  "div",
                  { class: "row gap-xs" },
                  h("button", { class: "btn xs", onClick: action(null, () => launchPipeline({ stages: ["junk_genres"], apply: false }, "Strip junk genres (preview)")) }, "Preview"),
                  h("button", { class: "btn xs primary", onClick: action(null, () => launchPipeline({ stages: ["junk_genres"], apply: true }, "Strip junk genres")) }, "Strip junk")
                )
              : null
          ),
          gr.junk.length
            ? h("table", { class: "mini-tbl" }, ...gr.junk.slice(0, 25).map((j) => h("tr", {}, h("td", { class: "diff-old" }, j.genre), h("td", { class: "muted xs" }, `${fmt.num(j.albums)} albums · ${fmt.num(j.tracks)} tracks`))))
            : h("div", { class: "hint" }, "No junk genre tags found.")
        ),
        h(
          "div",
          { class: "card" },
          h(
            "div",
            { class: "row between mb" },
            h("h3", { style: { margin: 0 } }, `Genre Normalization & Sync (${gr.case_dupes_total} case dupes)`),
            op
              ? h(
                  "div",
                  { class: "row gap-xs" },
                  h("button", { class: "btn xs", onClick: action(null, () => launchPipeline({ stages: ["normalize_genres", "core_tags"], apply: false }, "Normalize + sync genres (preview)")) }, "Preview"),
                  h("button", { class: "btn xs primary", onClick: action(null, () => launchPipeline({ stages: ["normalize_genres", "core_tags"], apply: true }, "Normalize + sync genres")) }, "Normalize & Sync")
                )
              : null
          ),
          h("div", { class: "hint mb" }, `${fmt.num(gr.distinct_genres)} distinct genres · ${fmt.num(gr.blank_albums)} blank albums · ${fmt.num(gr.blank_tracks)} blank tracks (${fmt.num(gr.propagatable_tracks)} can be filled directly from their album genre).`),
          gr.case_dupes.length
            ? h("table", { class: "mini-tbl" }, ...gr.case_dupes.slice(0, 25).map((g) => h("tr", {}, h("td", { class: "b" }, g.canonical), h("td", { class: "muted xs" }, g.variants.map((v) => `${v.genre} (${v.tracks})`).join(" · ")))))
            : h("div", { class: "hint" }, "No genre casing duplicates.")
        )
      )
    );
  }

  // ---------------- 6. History & Rollback ----------------
  async function historyTab(s, target) {
    if (!can("operator")) {
      mount(target, h("div", { class: "empty" }, "Operator role required to view Studio run history."));
      return;
    }
    mount(target, h("div", { class: "skel" }, h("div"), h("div")));
    let data;
    try {
      data = await api("/api/studio/runs?limit=50");
    } catch (e) {
      if (s.alive()) mount(target, loadError(e, () => historyTab(s, target)));
      return;
    }
    if (!s.alive()) return;
    const runs = data.runs || [];
    if (!runs.length) {
      mount(target, h("div", { class: "empty" }, "No Studio runs recorded yet. Applied runs store a reversible manifest here."));
      return;
    }

    const doRollback = async (runId, apply) => {
      if (apply) {
        const ok = await confirm({
          title: `Undo Studio run ${runId}?`,
          body: "Reverses recorded tag changes via beet modify and restores any quarantined duplicate files back to their original paths.",
          ok: "Undo run",
        });
        if (!ok) return;
      }
      const r = await startLibraryJob("/api/studio/runs/rollback", { run_id: runId, apply });
      if (r.ok) {
        toastJobStart(r.job, apply ? "Undo" : "Dry-run undo");
        openJob(r.job.id);
      } else toast(r.error || "failed", "bad");
    };

    mount(
      target,
      h("div", { class: "hint mb" }, "Every applied Studio run records its prior tag values and quarantined files in a manifest under quarantine/recovery/studio_runs/."),
      h(
        "div",
        { class: "table-wrap" },
        h(
          "table",
          { class: "table" },
          h("thead", {}, h("tr", {}, h("th", {}, "Run ID"), h("th", {}, "Profile"), h("th", {}, "Stages"), h("th", { class: "num" }, "Tag edits"), h("th", { class: "num" }, "Files moved"), h("th", {}, "State"), h("th", {}))),
          h(
            "tbody",
            {},
            ...runs.map((r) =>
              h(
                "tr",
                {},
                h("td", { class: "mono xs" }, r.run_id),
                h("td", { class: "b small" }, r.broken ? "(broken)" : r.profile),
                h("td", { class: "muted xs" }, (r.stages || []).join(", ")),
                h("td", { class: "num" }, fmt.num(r.tag_changes_count || 0)),
                h("td", { class: "num" }, fmt.num(r.moved_files_count || 0)),
                h("td", {}, r.broken ? h("span", { class: "badge bad" }, "broken") : r.undone_at ? h("span", { class: "badge ok" }, "undone") : h("span", { class: "badge dim" }, "applied")),
                h(
                  "td",
                  {},
                  !r.broken && !r.undone_at
                    ? h(
                        "div",
                        { class: "actions" },
                        h("button", { class: "btn xs", onClick: action(null, () => doRollback(r.run_id, false)) }, "Preview undo"),
                        h("button", { class: "btn xs danger", onClick: action(null, () => doRollback(r.run_id, true)) }, "Undo")
                      )
                    : null
                )
              )
            )
          )
        )
      )
    );
  }
}
