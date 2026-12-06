/* The server's status answer, shared by the shell and every view, and what it
   says about wants. The shell fetches it (app.js refreshStatus); views read
   it here and hear each new answer through store.on. */

let readyResolve;
export const store = {
  status: null, listeners: new Set(),
  // resolves after the first /api/status answer (or 1.5 s) so views never read status before it exists
  ready: null,
  resetReady() { this.ready = new Promise((res) => { readyResolve = res; setTimeout(res, 1500); }); },
  // an answer came, or none will: stop waiting for one
  markReady() { readyResolve(); },
  on(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); },
  emit() { this.listeners.forEach(f => { try { f(this.status); } catch {} }); },
};
store.resetReady();

// Which want statuses are open (still wanted) is the server's call, sent as
// status.open_statuses. Until a status answer names them nobody knows, and
// these answer null: callers leave out whatever depends on the answer (so
// "not open" is `isOpen(s) === false`), never a guessed list.
export const openStatuses = () => store.status?.open_statuses || null;
export const isOpen = (status) => openStatuses()?.includes(status) ?? null;
export const openCount = (counts) => openStatuses()?.reduce((n, s) => n + (counts?.[s] || 0), 0) ?? null;
// An album can be asked for (Request, Complete, Upgrade, Hunt) when it has no
// want or a closed one: the server reopens a closed want it is asked for
// again. Unknown until the open statuses are, like isOpen.
export const requestable = (w) => isOpen(w?.status) === false;
