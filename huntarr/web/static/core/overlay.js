/* The sheet stack: drawers, modals, the mobile menu and the palette.
   Every sheet pushes a history entry so the phone's Back gesture closes the
   top sheet instead of leaving the view. UI closes go through history.back()
   and let popstate do the teardown; programmatic teardown (route change)
   skips history entirely. overlayClose resolves once the sheet is really
   gone, so a caller can open the next sheet without racing the
   history.back() it triggered.

   A sheet closed while another sits above it cannot pop its own entry
   without taking the upper sheet's with it, so it is retired: torn down at
   once, kept in the stack until Back reaches its entry, and stepped over
   then, so no Back press lands on a sheet that is already gone. */

// The open sheets, bottom to top: one stack per page, like the session
// history it mirrors.
const overlays = [];
let seq = 0;

export function overlayOpen(destroy) {
  let resolveClosed;
  const closed = new Promise((res) => { resolveClosed = res; });
  const ctl = { id: ++seq, destroy, closed, resolveClosed, box: null, opener: null, closing: false, retired: false };
  overlays.push(ctl);
  try { history.pushState({ ...(history.state || {}), ovl: ctl.id }, "", location.href); } catch {}
  return ctl;
}

function teardown(ctl) {
  try { ctl.destroy(); } catch (e) { console.warn("overlay teardown", e); }
}

function overlayDestroy(ctl) {
  const i = overlays.indexOf(ctl); if (i < 0) return;
  overlays.splice(i, 1);
  if (ctl.retired) return;                      // already torn down when it was retired
  teardown(ctl);
  if (ctl.box) handBackFocus(ctl.opener);
  ctl.resolveClosed();
}

function retire(ctl) {
  ctl.retired = true;
  teardown(ctl);
  ctl.resolveClosed();
}

// Idempotent: a second close while the first one's Back is pending must not
// pop the entry under the sheet as well.
export function overlayClose(ctl) {
  if (!overlays.includes(ctl) || ctl.retired || ctl.closing) return ctl.closed;
  if (history.state?.ovl === ctl.id) { ctl.closing = true; history.back(); }   // popstate → overlayDestroy
  else if (ctl === overlays.at(-1)) overlayDestroy(ctl);
  else retire(ctl);
  return ctl.closed;
}

// the sheet the user sees on top, not one already on its way out
export const topOverlay = () => overlays.findLast((o) => !o.retired && !o.closing) || null;

// route change: tear every sheet down without touching history
export function closeAllOverlays() { [...overlays].reverse().forEach(overlayDestroy); }

window.addEventListener("popstate", () => {
  const cur = history.state?.ovl || 0;
  for (const ctl of [...overlays].reverse()) if (ctl.id > cur) overlayDestroy(ctl);
  // a sheet still here was not what this Back closed (a newer sheet took its
  // place first), so it can be closed again
  for (const ctl of overlays) ctl.closing = false;
  const top = overlays.at(-1);
  if (top?.retired && top.id === cur) history.back();   // step over the retired sheet's entry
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
// still open (then into that sheet) or is gone (then the view). Those two
// fallbacks are whole containers: focusing one must not scroll it.
function handBackFocus(opener) {
  const below = overlays.findLast((o) => o.box && !o.retired);
  if (below && !below.box.contains(opener)) below.box.focus({ preventScroll: true });
  else if (opener?.isConnected) opener.focus();
  else document.getElementById("view")?.focus({ preventScroll: true });
}
