/* View lifecycle scope: the timers, listeners, polls and requests a view (or
   one tab of it, or a drawer) starts are registered on its scope and torn
   down together when it goes away. A scope that is already gone tears down
   anything registered later at once, so a loader that resumes from an await
   can never leak work into whatever replaced it. */
export function createScope({ paused = () => false, onError = null } = {}) {
  let cleanups = [];
  let dead = false;
  const ctrl = new AbortController();
  const run = (fn) => { try { fn(); } catch (e) { console.warn("scope cleanup", e); } };

  function onCleanup(fn) {
    if (dead) run(fn);
    else cleanups.push(fn);
  }

  // Runs fn now (or after ms) and again ms after each run finishes, while the
  // scope lives. A failed run is reported to onError; the first good run
  // after a failure, or stopping while failing, reports null so the error
  // can be cleared.
  function poll(fn, ms, { immediate = true } = {}) {
    if (dead) return () => {};
    let stopped = false, timer = null, failing = false;
    const report = (e) => { if (e) console.warn("poll", e); if (!stopped && onError) onError(e); };
    const tick = async () => {
      if (stopped) return;
      if (!paused()) {
        try { await fn(); if (failing) { failing = false; report(null); } }
        catch (e) { failing = true; report(e); }
      }
      if (!stopped) timer = setTimeout(tick, ms);
    };
    const stop = () => {
      if (stopped) return;
      if (failing) report(null);
      stopped = true;
      clearTimeout(timer);
    };
    onCleanup(stop);
    if (immediate) tick(); else timer = setTimeout(tick, ms);
    return stop;
  }

  // A scope that dies with this one but can also be disposed on its own
  // (one tab of a view).
  function child(opts = {}) {
    const c = createScope({ paused, onError, ...opts });
    onCleanup(c.dispose);
    c.onCleanup(() => { cleanups = cleanups.filter((f) => f !== c.dispose); });
    return c;
  }

  function dispose() {
    if (dead) return;
    dead = true;
    ctrl.abort();
    const fns = cleanups;
    cleanups = [];
    fns.reverse().forEach(run);
  }

  return { alive: () => !dead, signal: ctrl.signal, onCleanup, poll, child, dispose };
}
