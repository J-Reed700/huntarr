import { api, h, mount, fmt, action, confirm, refreshStatusSoon, session, can, isAdmin, logout, modal, uid, isSafeHref } from "../app.js";
import { openCount } from "../core/status.js";
import { toast } from "../core/toast.js";
import { passToast } from "../core/pass.js";
import { field, blockButton, createTabs, debouncedInput, CLEAR_SOURCE_EFFECT } from "./_shared.js";

// Spotify sync runs only on the sp_dc cookie (sync_ready); a developer app's
// refresh token reaches the Web API alone (api_ready).
const APP_ONLY = "Developer app linked — sync needs an sp_dc cookie";

export default {
  async render(root, r, scope) {
    const op = can("operator");
    const defs = [
      ...(op ? [["automation", "Automation"], ["spotify", "Spotify"], ["ytmusic", "YouTube Music"], ["peers", "Peers"], ["blocklist", "Blocklist"]] : []),
      ["account", "Account"],
      ...(isAdmin() ? [["users", "Users"]] : []),
      ...(op ? [["system", "System"]] : []),
    ];
    const tabCtl = createTabs(scope, defs, r.q.tab || (op ? "automation" : "account"), (tab, { scope, out, reload }) => ({
      automation, spotify, ytmusic, peers, blocklist, account, users, system,
    })[tab](scope, out, reload));
    mount(root, h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Settings"), h("div", { class: "sub" }, "Programs, tunables, connections, the import blocklist, your account and (admins) everyone else's."))), tabCtl.el, tabCtl.out);

    async function automation(scope, out, reload) {
      mount(out, h("div", { class: "skel" }, h("div"), h("div"), h("div")));
      const a = await api("/api/automation?count=1");
      if (!scope.alive()) return;
      const p = a.programs, s = a.settings, lim = a.limits;
      const prog = (title, blurb, body) => h("div", { class: "card" }, h("h3", {}, title), h("div", { class: "hint mb" }, blurb), body);
      // A program's card. Paused is the server's flag: pausing idles a program's
      // wants without changing their status, so no count can say it.
      const progCtl = (name, st, cand, paused) => {
        const open = openCount(st), total = Object.values(st).reduce((n, v) => n + v, 0);
        const [cls, label] = paused ? ["warn", "paused"] : open ? ["ok", `${open} open`] : open === 0 ? ["dim", total ? "nothing open" : "not started"] : [];
        // runs one program action and says what came of it
        const program = async (act, said, kind = "") => { const r = await api("/api/automation/program", { program: name, action: act }); toast(said(r), kind); reload(); refreshStatusSoon(); };
        const seed = async () => { if (await confirm({ title: `Seed ${name}?`, body: `Creates a want for every candidate album (${cand ?? "?"}). Re-running picks up new ones; existing wants are untouched.`, ok: "Seed" })) await program("seed", (r) => `${r.seeded} new wants`, "ok"); };
        const clear = async () => { if (await confirm({ title: `Clear program “${name}”?`, body: CLEAR_SOURCE_EFFECT, ok: "Clear", danger: true, typed: name })) await program("clear", (r) => `${r.cleared} wants skipped`); };
        return h("div", { class: "stack" },
          h("div", { class: "row" }, label ? h("span", { class: "badge " + cls }, label) : null, h("span", { class: "muted small" }, `${st.done || 0} done · ${st.skipped || 0} skipped · ${st.exhausted || 0} exhausted`, cand !== null && cand !== undefined ? ` · ${cand} candidates in beets` : "")),
          h("div", { class: "row" },
            h("button", { class: "btn sm primary", onClick: action(null, seed) }, "Seed / rescan"),
            open && !paused ? h("button", { class: "btn sm", onClick: action(null, () => program("pause", (r) => `Paused ${name}: ${r.paused} wants idle`)) }, "Pause") : null,
            paused ? h("button", { class: "btn sm", onClick: action(null, () => program("resume", (r) => `Resumed ${name}: ${r.resumed} wants back in the queue`, "ok")) }, "Resume") : null,
            open || paused ? h("button", { class: "btn sm danger", onClick: action(null, clear) }, "Clear") : null));
      };
      const knob = (key, label, hint) => { const spec = lim[key]; const inp = h("input", { class: "input sm", type: "number", value: s[key], min: spec?.[0], max: spec?.[1], style: { maxWidth: "120px" } }); inp.addEventListener("change", action(null, async () => { const r = await api("/api/automation/settings", { [key]: +inp.value }); toast(`${label} → ${r.applied[key]}`, "ok"); })); return field(label, inp, hint + (spec ? ` (${spec[0]}–${spec[1]})` : "")); };
      const boolKnob = (key, label, hint) => { const t = h("button", { class: "toggle" + (s[key] ? " on" : ""), onClick: action(null, async (e) => { const btn = e.currentTarget; const on = !btn.classList.contains("on"); await api("/api/automation/settings", { [key]: on }); btn.classList.toggle("on", on); toast(`${label} ${on ? "on" : "off"}`, "ok"); }) }); return h("div", { class: "toggle-row" }, t, h("div", {}, h("div", { class: "lbl" }, label), h("div", { class: "sub" }, hint))); };
      mount(out,
        h("div", { class: "notice " + (a.apply ? "good" : "warn") + " mb" }, h("div", { class: "body" }, h("b", {}, a.apply ? "LIVE. " : "SHADOW. "), a.apply ? "Passes enqueue downloads and write playlists." : "Passes search and log but enqueue nothing. Flip the pill in the top bar to go live.")),
        h("div", { class: "grid c2 mb" },
          prog("Gap-fill", "Partial albums in beets (below coverage) become wants carrying the expected track count; a landed download that raises coverage retires them. Requests from album pages ride the same lifecycle at higher priority.", progCtl("gapfill", p.gapfill, p.gapfill_candidates, p.gapfill_paused)),
          prog("Lossless upgrades", "Lossy-only albums become lowest-priority wants that only accept lossless candidates. Retire when the same beets album row holds lossless files; nightly dedup keeps the best master.", progCtl("upgrade", p.upgrade, p.upgrade_candidates, p.upgrade_paused)),
          prog("Release watch", `${p.release_watch.followed} followed artists checked every ${p.release_watch.check_hours}h on MusicBrainz; new releases matching each artist's type profile auto-want.`, h("a", { class: "btn sm", href: "#/artists" }, "Manage artists")),
          prog("Spotify hunts", `${p.playlist_hunts} playlists hunting. Saved albums ${p.spotify_sync.want_sources.includes("saved_albums") ? "auto-want" : "do not auto-want"} (MUSIC_SCOUT_WANT_SOURCES).`, h("a", { class: "btn sm", href: "#/spotify" }, "Spotify tab")),
          prog("Prowlarr fallback", `After ${s.prowlarr_after_misses} straight Soulseek misses, search Prowlarr's audio indexers (torrent + usenet); the grab lands in your configured downloads directory for the watcher. ${p.prowlarr.configured ? "" : "PROWLARR_API_KEY not set."}`, h("div", { class: "stack" }, boolKnob("prowlarr_fallback", "Enabled", "Soulseek is always tried first"), knob("prowlarr_after_misses", "After misses", "consecutive Soulseek misses before asking Prowlarr"))),
          prog("YouTube Music fallback", `Last-resort official album/single download via yt-dlp after ${s.ytmusic_after_misses} misses (never runs on lossless upgrades). ${p.ytmusic?.configured ? `Drops into ${p.ytmusic.drop_dir}.` : "Mount MUSIC_SCOUT_YTMUSIC_DROP_DIR to enable."}`, h("div", { class: "stack" }, boolKnob("ytmusic_fallback", "Enabled", "Only after Soulseek + Prowlarr miss"), knob("ytmusic_after_misses", "After misses", "misses before trying YouTube Music"), knob("ytmusic_max_per_pass", "Max grabs / pass", "polite per-pass YouTube cap"), h("a", { class: "btn sm", href: "#/settings?tab=ytmusic" }, "YouTube account & Premium →"))),
          prog("Housekeeping", `Weekly in-pass reseed keeps gapfill/upgrade fresh once started (last ${p.last_reseed_age_days ?? "—"} d ago). music_scout.db is snapshotted daily to /state/backups.`, h("a", { class: "btn sm", href: "#/settings?tab=system" }, "Backups"))),
        h("div", { class: "section-title" }, "Tuning"),
        h("div", { class: "card" }, h("div", { class: "grid c3" },
          knob("interval", "Pass interval (s)", "scheduler cadence"), knob("max_grabs_per_pass", "Max grabs / pass", "avalanche guard"), knob("min_bitrate", "Min bitrate (kbps)", "lossy floor; 0 = off"),
          knob("max_attempts", "Max grab attempts", "before exhausted"), knob("search_miss_cap", "Search-miss cap", "candidate-less searches before 'unfindable'")),
          h("div", { class: "mt" }, boolKnob("prefer_lossless", "Prefer lossless", "rank lossless candidates first")),
          h("details", { class: "acc mt" }, h("summary", {}, "Env-only settings (read-only)"), h("div", { class: "acc-body" }, h("dl", { class: "kv small" }, ...Object.entries(a.readonly).flatMap(([k, v]) => [h("dt", {}, k), h("dd", { class: "mono" }, String(v))]))))));
    }

    async function spotify(scope, out, reload) {
      const st = await api("/api/settings");
      if (!scope.alive()) return;
      const sp = st.spotify;
      // the sp_dc cookie is a long-lived account credential: masked unless asked
      const spdc = h("input", { class: "input mono", id: uid("spdc"), type: "password", placeholder: "sp_dc cookie value", autocomplete: "new-password", spellcheck: "false" });
      // the label says what a press does next (Show/Hide); it carries the state, so no aria-pressed on top
      const reveal = h("button", { class: "btn ghost", type: "button", "aria-controls": spdc.id, onClick: () => { const show = spdc.type === "password"; spdc.type = show ? "text" : "password"; reveal.textContent = show ? "Hide" : "Show"; } }, "Show");
      const cid = h("input", { class: "input", placeholder: "Client ID" }), csec = h("input", { class: "input", type: "password", placeholder: "Client Secret" }), paste = h("input", { class: "input", placeholder: "Paste the 127.0.0.1/callback?code=… URL" });
      const lastSync = sp.last_sync ? ` · last sync ${sp.last_sync.status}${sp.last_sync.requests ? ` (${sp.last_sync.requests} requests)` : ""}` : "";
      const status = !sp.sync_ready ? h("div", { class: "notice warn mb" }, h("div", { class: "body" }, h("b", {}, sp.api_ready ? APP_ONLY : "Not connected.")))
        : sp.last_sync?.error ? h("div", { class: "notice bad mb" }, h("div", { class: "body" }, h("b", {}, "Connected, but the last sync failed: "), sp.last_sync.error))
        : h("div", { class: "notice good mb" }, h("div", { class: "body" }, h("b", {}, "Connected"), lastSync));
      mount(out, status,
        h("div", { class: "grid c2" },
          h("div", { class: "card accent" }, h("h3", {}, "Browser cookie (recommended)"), h("div", { class: "hint mb" }, "No dev app, no Premium gate. On a computer logged into ", h("b", {}, "open.spotify.com"), ": DevTools (F12) → Application → Cookies → https://open.spotify.com → copy ", h("b", {}, "sp_dc"), ". Lasts about a year. ", sp.proxy ? "Spotify traffic egresses through the VPN proxy." : ""),
            h("div", { class: "row nowrap" }, spdc, reveal, h("button", { class: "btn primary", onClick: action(null, async () => { const r = await api("/api/spotify/spdc", { sp_dc: spdc.value.trim() }); passToast(`Connected as ${r.user}`, r); reload(); refreshStatusSoon(); }) }, "Connect"))),
          h("div", { class: "card" }, h("h3", {}, "Developer app"), h("div", { class: "hint mb" }, "Create an app at developer.spotify.com/dashboard with redirect URI exactly ", h("code", { class: "mono" }, "http://127.0.0.1:8888/callback"), " (Spotify rejects localhost / https / trailing slash)."),
            h("div", { class: "stack" }, h("div", { class: "row nowrap" }, cid, csec, h("button", { class: "btn", onClick: action(null, async () => { await api("/api/spotify/creds", { client_id: cid.value.trim(), client_secret: csec.value.trim() }); toast("Saved", "ok"); reload(); }) }, "Save")),
              sp.creds_saved ? h("button", { class: "btn sm ghost danger", onClick: action(null, async () => { if (await confirm({ title: "Clear saved app credentials?", body: "Forgets the Client ID and Secret saved here. A pair set in the environment still applies.", ok: "Clear", danger: true })) { await api("/api/spotify/creds/clear", {}); toast("App credentials cleared", "ok"); reload(); } }) }, "Clear saved app credentials") : null,
              h("button", { class: "btn ghost", onClick: action(null, async () => { const r = await api("/api/spotify/auth_url"); if (!isSafeHref(r.url)) throw new Error("Spotify sent an approval URL that is not http(s)"); window.open(r.url, "_blank", "noopener,noreferrer"); toast(h("span", {}, "Opened Spotify approval — ", h("a", { href: r.url, target: "_blank", rel: "noopener noreferrer", class: "acc" }, "open link if blocked")), "ok", 10000); }) }, "Open Spotify approval…"),
              h("div", { class: "row nowrap" }, paste, h("button", { class: "btn", onClick: action(null, async () => { const r = await api("/api/spotify/exchange", { url: paste.value.trim() }); passToast(r.sync_ready ? "Connected" : APP_ONLY, r); reload(); }) }, "Connect"))))),
        sp.api_ready || sp.sync_ready ? h("div", { class: "row mt" }, h("button", { class: "btn sm danger", onClick: action(null, async () => { if (await confirm({ title: "Disconnect Spotify?", body: "Removes the stored token/cookie. The cache stays.", ok: "Disconnect", danger: true })) { await api("/api/spotify/disconnect", {}); reload(); } }) }, "Disconnect")) : null);
    }

    async function ytmusic(scope, out, reload) {
      mount(out, h("div", { class: "skel" }, h("div"), h("div")));
      const st = await api("/api/ytmusic/status");
      if (!scope.alive()) return;
      const ck = st.cookies || {}, pr = st.probe;
      let banner;
      if (pr && pr.ok && pr.premium) {
        banner = h("div", { class: "notice good mb" }, h("div", { class: "body" }, h("b", {}, "YouTube Premium active · "), pr.max_audio, pr.checked_ts ? ` · verified ${fmt.ago(pr.checked_ts)}` : ""));
      } else if (ck.connected && pr && pr.ok && !pr.premium) {
        banner = h("div", { class: "notice warn mb" }, h("div", { class: "body" }, h("b", {}, "Signed in, but Premium 256k AAC not detected · "), pr.max_audio || "free tier", " — re-export fresh cookies from music.youtube.com if you have Premium."));
      } else if (ck.connected && pr && !pr.ok) {
        banner = h("div", { class: "notice bad mb" }, h("div", { class: "body" }, h("b", {}, "Probe failed: "), pr.error || "unknown error"));
      } else if (ck.connected) {
        banner = h("div", { class: "notice info mb" }, h("div", { class: "body" }, h("b", {}, "YouTube cookies saved "), `(${ck.cookie_count} entries) — click `, h("b", {}, "Test Premium quality"), " below to verify 256 kbps AAC (format 141)."));
      } else {
        banner = h("div", { class: "notice warn mb" }, h("div", { class: "body" }, h("b", {}, "Not signed in. "), "Anonymous downloads cap at ~160 kbps Opus. Sign in with your YouTube Music cookies below to unlock YouTube Premium 256 kbps AAC (format 141)."));
      }

      const txt = h("textarea", { class: "input mono", rows: 5, placeholder: "Paste exported Netscape cookies.txt OR the Cookie: header from music.youtube.com DevTools", autocomplete: "off", style: { resize: "vertical" } });
      const fileInp = h("input", { type: "file", accept: ".txt,text/plain", style: { display: "none" } });
      fileInp.addEventListener("change", async () => {
        const f = fileInp.files?.[0]; if (!f) return;
        txt.value = await f.text();
        toast(`Loaded ${f.name} — click Connect to save`, "ok");
      });

      const dropBadge = st.configured
        ? (st.drop_dir_writable ? h("span", { class: "badge ok" }, `writable · ${st.drop_dir}`) : h("span", { class: "badge bad" }, `not writable · ${st.drop_dir}`))
        : h("span", { class: "badge warn" }, "MUSIC_SCOUT_YTMUSIC_DROP_DIR not set");

      mount(out, banner,
        h("div", { class: "grid c2" },
          h("div", { class: "card accent" },
            h("h3", {}, "Sign in to YouTube Music (Premium)"),
            h("div", { class: "hint mb" },
              "On a browser signed into ", h("b", {}, "music.youtube.com"), " with your YouTube Premium account, either: ",
              "(1) export ", h("code", { class: "mono" }, "cookies.txt"), " with a Netscape cookie exporter extension, or ",
              "(2) open DevTools (F12) → Network → click any ", h("code", { class: "mono" }, "music.youtube.com"), " request → copy the ", h("b", {}, "Cookie"), " request header. ",
              "Stored ", h("code", { class: "mono" }, "0600"), " in ", h("code", { class: "mono" }, "/state/yt_cookies.txt"), " and never echoed back."),
            h("div", { class: "stack" },
              txt,
              h("div", { class: "row" },
                h("button", { class: "btn primary", onClick: action(null, async () => {
                  const r = await api("/api/ytmusic/cookies", { cookies: txt.value.trim() });
                  toast(`Saved ${r.cookies.cookie_count} YouTube cookies`, "ok");
                  txt.value = "";
                  reload();
                }) }, "Connect"),
                h("button", { class: "btn", onClick: () => fileInp.click() }, "Upload cookies.txt…"),
                fileInp,
                h("button", { class: "btn ml-auto", onClick: action(null, async () => {
                  const r = await api("/api/ytmusic/test", {});
                  toast(r.ok ? (r.premium ? `Premium verified: ${r.max_audio}` : `Connected (free): ${r.max_audio}`) : `Probe failed: ${r.error}`, r.ok && r.premium ? "ok" : r.ok ? "warn" : "bad", 6000);
                  reload();
                }) }, "Test Premium quality")))),
          h("div", { class: "card" },
            h("h3", {}, "Fallback Pipeline Status"),
            h("dl", { class: "kv small mb" },
              h("dt", {}, "Auto-fallback"), h("dd", {}, h("span", { class: "badge " + (st.enabled ? "ok" : "dim") }, st.enabled ? `on (after ${st.after_misses} misses, max ${st.max_per_pass}/pass)` : "off (manual grabs only)")),
              h("dt", {}, "Drop-off folder"), h("dd", {}, dropBadge),
              h("dt", {}, "yt-dlp binary"), h("dd", {}, h("span", { class: "badge " + (st.ytdlp_available ? "ok" : "bad") }, st.ytdlp_available ? "installed" : "missing")),
              h("dt", {}, "Audio quality"), h("dd", { class: "mono small" }, pr?.max_audio || (ck.connected ? "untested — click Test Premium quality" : "free tier (~160k Opus)")),
              h("dt", {}, "Guardrail"), h("dd", { class: "muted small" }, "Never runs on lossless upgrade wants; matches official Albums & Singles only.")),
            h("div", { class: "row" },
              h("a", { class: "btn sm", href: "#/settings?tab=automation" }, "Auto-fallback settings"),
              h("a", { class: "btn sm ghost", href: "#/queue?status=exhausted" }, "Browse exhausted queue →")))),
        ck.connected ? h("div", { class: "row mt" }, h("button", { class: "btn sm danger", onClick: action(null, async () => {
          if (await confirm({ title: "Sign out of YouTube Music?", body: "Removes /state/yt_cookies.txt. Future grabs will fall back to free-tier quality.", ok: "Sign out", danger: true })) {
            await api("/api/ytmusic/disconnect", {});
            toast("Signed out of YouTube Music");
            reload();
          }
        }) }, "Sign out")) : null);
    }

    async function peers(scope, out, reload) {
      const p = await api("/api/peers");
      if (!scope.alive()) return;
      const banInp = h("input", { class: "input sm", placeholder: "username", style: { maxWidth: "220px" } });
      mount(out, h("div", { class: "hint mb" }, `Peer reputation from grab outcomes. A peer whose grabs all fail ${p.strikes} times is auto-banned. Banned peers are excluded from every hunt and every picker.`),
        h("div", { class: "grid c2" },
          h("div", { class: "card" }, h("h3", {}, "Banned", h("span", { class: "right" }, p.banned.length)), h("div", { class: "row mb" }, banInp, h("button", { class: "btn sm danger", onClick: action(null, async () => { await api("/api/ban", { username: banInp.value.trim(), reason: "manual" }); banInp.value = ""; reload(); }) }, "Ban")),
            p.banned.length ? h("div", { class: "list" }, ...p.banned.map(b => h("div", { class: "item" }, h("div", { class: "main" }, h("div", { class: "t mono small" }, b.username), h("div", { class: "s" }, b.reason, " · ", b.at || "")), h("div", { class: "end" }, h("button", { class: "btn xs", onClick: action(null, async () => { await api("/api/unban", { username: b.username }); reload(); }) }, "Unban"))))) : h("div", { class: "hint" }, "none")),
          h("div", { class: "card" }, h("h3", {}, "Reputation", h("span", { class: "right" }, "top peers by grabs")), h("div", { class: "table-wrap", style: { border: 0 } }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, h("th", {}, "Peer"), h("th", { class: "num" }, "Grabs"), h("th", { class: "num" }, "OK"), h("th", { class: "num" }, "Failed"), h("th", { class: "num" }, "Rep"), h("th", {}))),
            h("tbody", {}, ...p.stats.slice(0, 60).map(s => h("tr", {}, h("td", { class: "mono small" }, s.username, s.banned ? h("span", { class: "badge bad", style: { marginLeft: "6px" } }, "banned") : null), h("td", { class: "num" }, s.grabs), h("td", { class: "num good" }, s.completed), h("td", { class: "num " + (s.failed ? "bad" : "") }, s.failed), h("td", { class: "num" }, s.reputation), h("td", {}, h("div", { class: "actions" }, !s.banned ? h("button", { class: "btn xs danger", onClick: action(null, async () => { await api("/api/ban", { username: s.username, reason: "manual" }); reload(); }) }, "Ban") : null))))))))));
    }

    // ---- import blocklist ------------------------------------------------------
    async function blocklist(scope, out) {
      let q = "", loadGen = 0;
      const input = debouncedInput(scope, { placeholder: "filter", delay: 250, style: { maxWidth: "260px" }, onInput: (v) => { q = v; load(); } });
      const addInp = h("textarea", { class: "input", rows: 2, placeholder: "exact albumartist to block — one per line for many", style: { maxWidth: "460px", resize: "vertical" } });
      const list = h("div", {});
      const head = h("div", { class: "row mb" });
      const addBtn = h("button", { class: "btn sm danger", onClick: action(null, async () => {
        const names = addInp.value.split(/\n/).map(s => s.trim()).filter(Boolean);
        if (!names.length) return;
        if (!(await confirm({ title: `Block ${names.length === 1 ? names[0] : names.length + " artists"}?`, body: "Future downloads with this albumartist route to the quarantine directory instead of the library; open Music Scout wants for them are parked. Existing files are untouched — remove them from the artist's shelf if you want them gone.", ok: "Block", danger: true }))) return;
        const r = await api("/api/library/blocklist", { add: names });
        toast(`${r.added.length} blocked${r.skipped.length ? ` · ${r.skipped.length} already listed` : ""}${r.wants_parked ? ` · ${r.wants_parked} wants parked` : ""}`, "ok");
        addInp.value = ""; load();
      }) }, "Block");
      mount(out, h("div", { class: "hint mb" }, "The blocklist is the configured artist blocklist file — the watcher checks every download's albumartist against it (case, punctuation and accent-insensitive; \"the\" ignored) and quarantines matches before they ever reach beets. Music Scout also refuses to create wants for blocked artists. Edits here go through the beets container and take effect on the next import."),
        can("operator") ? h("div", { class: "card mb" }, h("h3", {}, "Block an artist"), h("div", { class: "row nowrap", style: { alignItems: "flex-start" } }, addInp, addBtn), h("div", { class: "hint mt" }, "Tip: from an artist's shelf, ", h("b", {}, "Remove artist…"), " can block and quarantine in one go.")) : null,
        head, h("div", { class: "filterbar" }, input), list);
      async function load() {
        const myGen = ++loadGen;
        let r;
        try { r = await api(`/api/library/blocklist?q=${encodeURIComponent(q)}`); } catch (e) { if (myGen === loadGen && scope.alive()) mount(list, h("div", { class: "notice bad" }, e.message)); return; }
        if (myGen !== loadGen || !scope.alive()) return;
        mount(head, h("span", { class: "badge " + (r.available ? "dim" : "bad") }, r.available ? `${fmt.num(r.count)} blocked artists` : "blocklist file not readable"), h("a", { class: "btn xs ghost ml-auto", href: "#/library?tab=removed" }, "Removals →"));
        mount(list, r.entries.length ? h("div", { class: "card tight" }, h("div", { class: "list" }, ...r.entries.map(n => h("div", { class: "item" }, h("div", { class: "main" }, h("a", { class: "t", href: `#/library/artist/${encodeURIComponent(n)}` }, n)), h("div", { class: "end" }, blockButton(n, true, { cls: "btn xs", after: load })))))) : h("div", { class: "empty" }, q ? "No entries match." : "Nothing blocked."));
      }
      await load();
    }

    // ---- own account -----------------------------------------------------------
    async function account(scope, out) {
      const me = session.me;
      const cur = h("input", { class: "input", type: "password", placeholder: "current password", autocomplete: "current-password" });
      const pw = h("input", { class: "input", type: "password", placeholder: "new password (8+ chars)", autocomplete: "new-password" });
      const pw2 = h("input", { class: "input", type: "password", placeholder: "repeat new password", autocomplete: "new-password" });
      const sessBox = h("div", { class: "card" }, h("h3", {}, "Sessions"), h("div", { class: "skel" }, h("div")));
      const paintSessions = async () => {
        let s; try { s = await api("/api/auth/sessions"); } catch (e) { if (scope.alive()) mount(sessBox, h("h3", {}, "Sessions"), h("div", { class: "notice bad" }, e.message)); return; }
        if (!scope.alive()) return;
        mount(sessBox, h("h3", {}, "Sessions", h("span", { class: "right" }, `${s.sessions.length} active`)),
          h("div", { class: "hint mb" }, "Every browser you are signed in on. Sessions slide with use; 'remember me' ones last 30 days."),
          h("div", { class: "list" }, ...s.sessions.map(x => h("div", { class: "item" }, h("div", { class: "main" }, h("div", { class: "t small" }, x.current ? h("span", { class: "badge ok", style: { marginRight: "6px" } }, "this browser") : null, (x.ua || "unknown client").slice(0, 70)), h("div", { class: "s" }, `${x.ip || "?"} · signed in ${fmt.datetime(x.created_ts)} · last seen ${fmt.ago(x.last_seen_ts)}${x.remember ? " · remembered" : ""}`)), h("div", { class: "end" }, !x.current ? h("button", { class: "btn xs danger", onClick: action(null, async () => { await api("/api/auth/session/revoke", { id: x.id }); toast("Session revoked"); paintSessions(); }) }, "Revoke") : null)))),
          s.sessions.length > 1 ? h("div", { class: "row mt" }, h("button", { class: "btn sm danger", onClick: action(null, async () => { const r = await api("/api/auth/logout_all", {}); toast(`${r.revoked} other sessions signed out`, "ok"); paintSessions(); }) }, "Sign out everywhere else")) : null);
      };
      mount(out, h("div", { class: "grid c2" },
        h("div", { class: "stack", style: { gap: "12px" } },
          h("div", { class: "card" }, h("h3", {}, "You"), h("div", { class: "row mb" }, h("span", { class: "avatar", style: { width: "40px", height: "40px", borderRadius: "50%", background: "var(--acc-dim)", color: "var(--acc2)", display: "inline-flex", alignItems: "center", justifyContent: "center", fontWeight: "700" } }, (me.display || me.username).slice(0, 1).toUpperCase()), h("div", {}, h("div", { class: "b" }, me.display || me.username), h("div", { class: "muted small" }, me.username, " · ", h("span", { class: "badge " + (me.role === "admin" ? "acc" : me.role === "operator" ? "info" : "dim") }, me.role), me.via === "token" ? " · API token" : ""))),
            h("div", { class: "hint" }, me.role === "admin" ? "Administrator: everything, plus user management and the audit trail." : me.role === "operator" ? "Operator: every action in the console. Ask an admin for user management." : "Viewer: read-only, plus ZIP downloads and managing your own sessions."),
            h("div", { class: "row mt" }, h("button", { class: "btn sm", onClick: logout }, "Sign out"))),
          me.via === "cookie" ? h("div", { class: "card" }, h("h3", {}, "Change password"), h("div", { class: "stack" }, cur, pw, pw2, h("div", { class: "row" }, h("button", { class: "btn sm primary", onClick: action(null, async () => { if (pw.value !== pw2.value) throw new Error("passwords do not match"); await api("/api/auth/password", { current: cur.value, new: pw.value }); toast("Password changed · other sessions signed out", "ok"); cur.value = pw.value = pw2.value = ""; paintSessions(); }) }, "Change password")))) : null),
        sessBox));
      paintSessions();
    }

    // ---- user management (admin) ----------------------------------------------
    async function users(scope, out) {
      if (!isAdmin()) { mount(out, h("div", { class: "notice warn" }, h("div", { class: "body" }, "Admins only."))); return; }
      const list = h("div", {});
      const roleBadge = (r) => h("span", { class: "badge " + (r === "admin" ? "acc" : r === "operator" ? "info" : "dim") }, r);
      const addUser = () => {
        const u = h("input", { class: "input", placeholder: "username", autocapitalize: "none" }), d = h("input", { class: "input", placeholder: "display name (optional)" });
        const p = h("input", { class: "input", type: "password", placeholder: "temporary password (8+ chars)", autocomplete: "new-password" });
        const role = h("select", { class: "select" }, ...session.roles.map(r => h("option", { value: r, selected: r === "operator" }, r)));
        const must = h("input", { type: "checkbox", checked: true });
        modal({ title: "Add user", body: h("div", { class: "stack" }, field("Username", u), field("Display name", d), field("Role", role, "viewer = read-only · operator = every action · admin = + users"), field("Password", p), h("label", { class: "row small" }, must, " must change password at first sign-in")),
          actions: [{ label: "Create", cls: "primary", onClick: async () => { await api("/api/users/create", { username: u.value.trim(), display: d.value.trim(), password: p.value, role: role.value, must_change_pw: must.checked }); toast(`Created ${u.value.trim()}`, "ok"); load(); } }] });
      };
      const resetPw = (x) => {
        const p = h("input", { class: "input", type: "password", placeholder: "new temporary password", autocomplete: "new-password" });
        modal({ title: `Reset password · ${x.username}`, body: h("div", { class: "stack" }, h("div", { class: "hint" }, "All their sessions are revoked and they must pick a new password at next sign-in."), p),
          actions: [{ label: "Reset", cls: "danger", onClick: async () => { await api("/api/users/password", { id: x.id, new: p.value }); toast("Password reset", "ok"); load(); } }] });
      };
      mount(out, h("div", { class: "row mb" }, h("div", { class: "hint", style: { flex: 1 } }, "Roles: ", h("b", {}, "viewer"), " reads everything; ", h("b", {}, "operator"), " runs everything (wants, jobs, beets, removals); ", h("b", {}, "admin"), " also manages users and sees the audit trail. The last active admin cannot be demoted, disabled or deleted. Lost admin password → ", h("code", { class: "mono" }, "docker exec -it music-scout music-scout user passwd <name>"), "."), h("button", { class: "btn sm primary", onClick: addUser }, "Add user")), list);
      async function load() {
        let r; try { r = await api("/api/users"); } catch (e) { if (scope.alive()) mount(list, h("div", { class: "notice bad" }, e.message)); return; }
        if (!scope.alive()) return;
        mount(list, h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {}, h("th", {}, "User"), h("th", {}, "Role"), h("th", {}, "Status"), h("th", {}, "Last sign-in"), h("th", { class: "num" }, "Sessions"), h("th", {}, "Created"), h("th", {}))),
          h("tbody", {}, ...r.users.map(x => { const me = x.id === session.me.id;
            const roleSel = h("select", { class: "select sm", onChange: action(null, async (e) => { const v = e.target.value; if (!(await confirm({ title: `Make ${x.username} ${v}?`, ok: "Change" }))) { e.target.value = x.role; return; } await api("/api/users/update", { id: x.id, role: v }); toast(`${x.username} → ${v}`, "ok"); load(); }) }, ...r.roles.map(rr => h("option", { value: rr, selected: rr === x.role }, rr)));
            return h("tr", { class: x.disabled ? "bad" : "" },
              h("td", {}, h("div", { class: "b" }, x.display || x.username, me ? h("span", { class: "badge ok", style: { marginLeft: "6px" } }, "you") : null), h("div", { class: "muted small mono" }, x.username)),
              h("td", {}, me ? roleBadge(x.role) : roleSel),
              h("td", {}, x.disabled ? h("span", { class: "badge bad" }, "disabled") : h("span", { class: "badge ok" }, "active"), x.must_change_pw ? h("span", { class: "badge warn", style: { marginLeft: "4px" } }, "must change pw") : null),
              h("td", { class: "muted small" }, x.last_login_ts ? fmt.ago(x.last_login_ts) : "never"),
              h("td", { class: "num" }, x.sessions),
              h("td", { class: "muted small" }, fmt.date(x.created_ts), x.created_by ? ` by ${x.created_by}` : ""),
              h("td", {}, h("div", { class: "actions" },
                !me ? h("button", { class: "btn xs", onClick: () => resetPw(x) }, "Reset pw") : null,
                x.sessions ? h("button", { class: "btn xs", onClick: action(null, async () => { const j = await api("/api/users/revoke", { id: x.id }); toast(`${j.revoked} sessions revoked`); load(); }) }, "Sign out") : null,
                !me ? h("button", { class: "btn xs " + (x.disabled ? "good" : ""), onClick: action(null, async () => { await api("/api/users/update", { id: x.id, disabled: !x.disabled }); toast(x.disabled ? "Enabled" : "Disabled"); load(); }) }, x.disabled ? "Enable" : "Disable") : null,
                !me ? h("button", { class: "btn xs danger", onClick: action(null, async () => { if (!(await confirm({ title: `Delete ${x.username}?`, body: "Their sessions end immediately. The audit trail keeps their name.", ok: "Delete", danger: true, typed: x.username }))) return; await api("/api/users/delete", { id: x.id }); toast("Deleted"); load(); }) }, "Delete") : null))); })))));
      }
      await load();
    }

    async function system(scope, out, reload) {
      const [st, b, svc, db, me] = await Promise.all([api("/api/settings"), api("/api/backups"), api("/api/services").catch(() => null), api("/api/beets/db_stats").catch(() => ({})), api("/api/auth/me").catch(() => ({}))]);
      if (!scope.alive()) return;
      const conn = (name, ok, detail) => h("div", { class: "svc" }, h("span", { class: "dot " + (ok ? "ok" : "bad") }), h("span", { class: "nm" }, name), h("span", { class: "st" }, detail || (ok ? "configured" : "not configured")));
      const yt = st.ytmusic || {};
      const ytDetail = !yt.configured
        ? "not configured"
        : !yt.ytdlp_available
          ? "yt-dlp missing"
          : yt.premium
            ? "Premium 256k AAC"
            : yt.connected
              ? "signed in"
              : "free tier (drop dir ready)";
      mount(out, h("div", { class: "grid c2" },
        h("div", { class: "card" }, h("h3", {}, "Connections"),
          conn("Spotify", st.spotify.sync_ready, st.spotify.sync_ready ? "sp_dc cookie" : st.spotify.api_ready ? "developer app — sync needs sp_dc" : ""),
          conn("YouTube Music", Boolean(yt.configured && yt.ytdlp_available), ytDetail),
          conn("slskd", st.slskd.configured, st.slskd.url),
          conn("Navidrome", st.navidrome.configured, st.navidrome.url),
          conn("Prowlarr", st.prowlarr.configured),
          conn("AudioMuse", st.audiomuse.configured),
          conn("Webhook", st.webhook),
          conn("beets console", st.console, st.console ? "docker socket mounted" : "socket missing"),
          h("div", { class: "section-title" }, "Paths"), h("dl", { class: "kv small" }, ...Object.entries(st.paths).flatMap(([k, v]) => [h("dt", {}, k), h("dd", { class: "mono" }, v || "not configured")])),
          h("div", { class: "section-title" }, "beets DB"), h("dl", { class: "kv small" }, h("dt", {}, "musiclibrary.db"), h("dd", { class: "mono" }, fmt.bytes(db.db)), h("dt", {}, "WAL"), h("dd", { class: "mono" }, fmt.bytes(db.wal)), h("dt", {}, "import.log"), h("dd", { class: "mono" }, fmt.bytes(db.import_log), db.import_log_mtime ? ` · ${fmt.ago(db.import_log_mtime)}` : ""))),
        h("div", { class: "stack", style: { gap: "12px" } },
          h("div", { class: "card" }, h("h3", {}, "Access"), h("div", { class: "hint" }, "Browser access is by account (Settings → Account / Users). Scripts and curl can use ", h("code", { class: "mono" }, "X-Music-Scout-Token"), " with ", h("code", { class: "mono" }, "MUSIC_SCOUT_UI_TOKEN"), " from .env — it acts as an admin named ", h("i", {}, "token"), ". ", me.token_configured ? h("span", { class: "badge ok" }, "token configured") : h("span", { class: "badge dim" }, "no API token set"))),
          h("div", { class: "card" }, h("h3", {}, "Backups", h("button", { class: "btn xs right", onClick: action(null, async () => { const r = await api("/api/backups/music-scout", {}); toast(`Snapshot ${r.backup}`, "ok"); reload(); }) }, "Snapshot music_scout.db now")),
            h("div", { class: "hint mb" }, `music_scout.db ${fmt.bytes(b.state_db_size)} · beets DB ${fmt.bytes(b.beets_db_size)}. Daily Music Scout snapshots keep 14 days; beets backups happen at the start of nightly maintenance. Accounts and sessions live in music_scout.db too.`),
            h("div", { class: "grid c2" }, h("div", {}, h("div", { class: "section-title" }, "Music Scout"), ...b.music_scout.slice(0, 8).map(f => h("div", { class: "row small mono" }, h("span", { class: "ellip" }, f.name), h("span", { class: "muted ml-auto" }, fmt.bytes(f.size))))), h("div", {}, h("div", { class: "section-title" }, "beets"), ...b.beets.slice(0, 8).map(f => h("div", { class: "row small mono" }, h("span", { class: "ellip" }, f.name), h("span", { class: "muted ml-auto" }, fmt.bytes(f.size))))))),
          svc?.available ? h("div", { class: "card" }, h("h3", {}, "Containers"), ...svc.services.map(s => h("div", { class: "svc" }, h("span", { class: "dot " + (!s.exists ? "" : s.running ? (s.health === "unhealthy" ? "warn" : "ok") : "bad") }), h("span", { class: "nm" }, s.name), h("span", { class: "st" }, s.exists ? `${s.status}${s.health ? " · " + s.health : ""}` : "absent")))) : null)));
    }
    tabCtl.go();
  },
};
