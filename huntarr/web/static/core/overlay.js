/* The sheet stack: drawers, modals, the mobile menu and the palette.
   Every sheet pushes a history entry so the phone's Back gesture closes the
   top sheet instead of leaving the view. UI closes go through history.back()
   and let popstate do the teardown; programmatic teardown (route change)
   skips history entirely. overlayClose resolves once the sheet is gone and
   history has settled (below), so a caller can open the next sheet without
   racing the history.back() it triggered.

   A sheet closed while another sits above it cannot pop its own entry
   without taking the upper sheet's with it, so it is retired: torn down at
   once, kept in the stack until Back reaches its entry, and stepped over
   then, so no Back press lands on a sheet that is already gone.

   A Back this module asked for lands later. Until it has, and until every
   step-over it leads to has too, history is not settled: a new sheet's entry
   waits (the Back would otherwise pop it), and so does every closed promise
   (a caller's next sheet would otherwise race the step-over). */

// The open sheets, bottom to top: one stack per page, like the session
// history it mirrors.
const overlays = [];
let seq = 0;
// History outlives the page: a reload keeps every entry but numbers sheets
// from 1 again, so an entry names one of this page's sheets only if this
// page pushed it. Any other entry is a page's.
const page = Math.random();
const entrySheet = () => (history.state?.ovlPage === page ? history.state.ovl : 0);
// a Back is on its way; what waits for history to settle runs after it
let traversing = false;
const afterTraverse = [];
const settled = (fn) => { if (traversing) afterTraverse.push(fn); else fn(); };
function traverseBack() { traversing = true; history.back(); }

export function overlayOpen(destroy) {
  let resolveClosed;
  const closed = new Promise((res) => { resolveClosed = res; });
  const ctl = { id: ++seq, destroy, closed, resolveClosed, box: null, opener: null, pushed: false, closing: false, retired: false };
  overlays.push(ctl);
  settled(() => {
    if (!overlays.includes(ctl)) return;          // closed before it got its entry
    try { history.pushState({ ...(history.state || {}), ovl: ctl.id, ovlPage: page }, "", location.href); ctl.pushed = true; } catch {}
  });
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
  // a sheet opened since (while this one's Back was on its way) has focus now
  if (ctl.box && !overlays.some((o) => o.id > ctl.id)) handBackFocus(ctl.opener);
  settled(ctl.resolveClosed);
}

function retire(ctl) {
  ctl.retired = true;
  teardown(ctl);
  settled(ctl.resolveClosed);
}

// Idempotent: a second close while the first one's Back is pending must not
// pop the entry under the sheet as well. A sheet without an entry yet has
// nothing to pop or step over.
export function overlayClose(ctl) {
  if (!overlays.includes(ctl) || ctl.retired || ctl.closing) return ctl.closed;
  if (ctl.pushed && entrySheet() === ctl.id) { ctl.closing = true; traverseBack(); }   // popstate → overlayDestroy
  else if (ctl === overlays.at(-1) || !ctl.pushed) overlayDestroy(ctl);
  else retire(ctl);
  return ctl.closed;
}

// Navigating from inside sheets: leave them all the way Back would, then run
// `go`, so the new view's entry takes the sheets' place in history instead of
// sitting above entries a Back press would land on with nothing to close.
export function leaveSheets(go) {
  settled(() => {
    const n = overlays.filter((o) => o.pushed).length;
    if (!n) return void go();
    afterTraverse.push(go);
    traversing = true;
    history.go(-n);                             // popstate → overlayDestroy for each
  });
}

// An in-app link followed from inside a sheet (the phone menu's included)
// leaves the sheets the same way; a link to the page shown only closes them,
// as following it would change nothing.
document.addEventListener("click", (e) => {
  const href = e.target.closest?.("a")?.getAttribute("href") || "";
  if (!href.startsWith("#/") || e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || !topOverlay()) return;
  e.preventDefault();
  leaveSheets(() => { if (location.hash !== href) location.hash = href; });
});

// the sheet the user sees on top, not one already on its way out
export const topOverlay = () => overlays.findLast((o) => !o.retired && !o.closing) || null;

// route change: tear every sheet down without touching history
export function closeAllOverlays() { [...overlays].reverse().forEach(overlayDestroy); }

window.addEventListener("popstate", () => {
  const cur = entrySheet();
  traversing = true;                            // what this Back settles waits for any step-over below
  for (const ctl of [...overlays].reverse()) if (ctl.pushed && ctl.id > cur) overlayDestroy(ctl);
  // a sheet still here was not what this Back closed (a page entry, not a
  // sheet's, was popped first), so it can be closed again
  for (const ctl of overlays) ctl.closing = false;
  const top = overlays.at(-1);
  if (top?.retired && top.id === cur) return void traverseBack();   // step over the retired sheet's entry
  traversing = false;
  while (!traversing && afterTraverse.length) afterTraverse.shift()();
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
