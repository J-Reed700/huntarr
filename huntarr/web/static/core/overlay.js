/* The sheet stack: drawers, modals, the mobile menu and the palette.
   Every sheet pushes a history entry so the phone's Back gesture closes the
   top sheet instead of leaving the view. UI closes go through history.back()
   and let popstate do the teardown; programmatic teardown (route change)
   skips history entirely. overlayClose resolves once the sheet is really
   gone, so a caller can open the next sheet without racing the
   history.back() it triggered. */

// The open sheets, bottom to top: one stack per page, like the session
// history it mirrors.
const overlays = [];
let seq = 0;

export function overlayOpen(destroy) {
  let resolveClosed;
  const closed = new Promise((res) => { resolveClosed = res; });
  const ctl = { id: ++seq, destroy, closed, resolveClosed, box: null, opener: null };
  overlays.push(ctl);
  try { history.pushState({ ...(history.state || {}), ovl: ctl.id }, "", location.href); } catch {}
  return ctl;
}

export function overlayDestroy(ctl) {
  const i = overlays.indexOf(ctl); if (i < 0) return;
  overlays.splice(i, 1);
  try { ctl.destroy(); } catch (e) { console.warn("overlay teardown", e); }
  if (ctl.box) handBackFocus(ctl.opener);
  ctl.resolveClosed();
}

export function overlayClose(ctl) {
  if (overlays.includes(ctl)) {
    if (history.state?.ovl === ctl.id) history.back();   // popstate → overlayDestroy
    else overlayDestroy(ctl);
  }
  return ctl.closed;
}

export const topOverlay = () => overlays.at(-1) || null;

// route change: tear every sheet down without touching history
export function closeAllOverlays() { [...overlays].reverse().forEach(overlayDestroy); }

window.addEventListener("popstate", () => {
  const cur = history.state?.ovl || 0;
  for (const ctl of [...overlays].reverse()) if (ctl.id > cur) overlayDestroy(ctl);
});

// ---------- focus ----------
// A sheet keeps keyboard focus inside itself while open and hands it back
// when it goes.
const FOCUSABLE = [
  "a[href]", "button:not([disabled])", "input:not([disabled]):not([type=hidden])", "select:not([disabled])", "textarea:not([disabled])",
  "details > summary:first-of-type", "[contenteditable]:not([contenteditable=false])", "audio[controls]", "video[controls]", "iframe",
  "[tabindex]:not([tabindex='-1'])",
].join(", ");
// hidden, or inside a collapsed <details>, is not a Tab stop
export const focusables = (box) => [...box.querySelectorAll(FOCUSABLE)].filter((el) => !el.closest("[hidden], details:not([open]) > :not(summary)"));

// Tab wraps only at the sheet's first and last stops; between them the
// browser moves focus itself, so stops this list misses still work.
export function trapFocus(ctl, box, initial) {
  ctl.box = box;
  ctl.opener = document.activeElement;
  box.addEventListener("keydown", (e) => {
    if (e.key !== "Tab") return;
    const els = focusables(box);
    if (!els.length) { e.preventDefault(); return; }
    const at = document.activeElement, i = els.indexOf(at);
    if (i < 0 && at !== box) return;
    if (i < 0 || i === (e.shiftKey ? 0 : els.length - 1)) { e.preventDefault(); (e.shiftKey ? els.at(-1) : els[0]).focus(); }
  });
  (initial || box).focus();
}

// Back to whatever opened the sheet, unless that sits behind a sheet that is
// still open (then into that sheet) or is gone (then the view).
function handBackFocus(opener) {
  const below = overlays.findLast((o) => o.box);
  if (below && !below.box.contains(opener)) below.box.focus();
  else if (opener?.isConnected) opener.focus();
  else document.getElementById("view")?.focus();
}
