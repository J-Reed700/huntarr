/* Toasts: a short message in #toasts that fades on its own. `msg` is text or
   a node; a missing one (an answer without an error field) shows nothing. */
export function toast(msg, kind = "", ms = 3200) {
  const el = document.createElement("div");
  el.className = ("toast " + kind).trim();
  if (msg != null) el.append(msg.nodeType ? msg : String(msg));
  document.getElementById("toasts").appendChild(el);
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .25s"; setTimeout(() => el.remove(), 260); }, ms);
}
export function errToast(e) { toast(e?.message || String(e), "bad", 5000); }
