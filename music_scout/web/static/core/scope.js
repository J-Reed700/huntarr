/* View lifecycle scope: the timers, listeners, polls and requests a view (or
   one tab of it, or a drawer) starts are registered on its scope and torn
   down together when it goes away. A scope that is already gone tears down
   anything registered later at once, so a loader that resumes from an await
   can never leak work into whatever replaced it. */
export function createScope({ paused = () => false, onError = null } = {}) {
  // The polls of this scope and its children that are failing right now,
  // each with its last error. onError hears the newest error while any poll
  // fails, and null once none does.
  const failing = new Map();
  const report = (poll, e) => {
    if (e) failing.set(poll, e);
    else if (!failing.delete(poll)) return;
    if (onError) onError(e || [...failing.values()].at(-1) || null);
  };
  return makeScope(paused, report);
}

function makeScope(paused, report) {
  let cleanups = [];
  let dead = false;
  const run = (fn) => { try { fn(); } catch (e) { console.warn("scope cleanup", e); } };

  // Returns a function that unregisters fn, for work that finishes first.
  function onCleanup(fn) {
    if (dead) { run(fn); return () => {}; }
    cleanups.push(fn);
    return () => { cleanups = cleanups.filter((f) => f !== fn); };
  }

  // Runs fn now (or after ms) and again ms after each run finishes, while the
  // scope lives. A failed run is reported; the first good run after a
  // failure, or stopping while failing, withdraws the report.
  function poll(fn, ms, { immediate = true } = {}) {
    if (dead) return () => {};
    let stopped = false, timer = null, failing = false;
    const tick = async () => {
      if (stopped) return;
      if (!paused()) {
        try { await fn(); if (failing && !stopped) { failing = false; report(stop, null); } }
        catch (e) { console.warn("poll", e); if (!stopped) { failing = true; report(stop, e); } }
      }
      if (!stopped) timer = setTimeout(tick, ms);
    };
    const stop = () => {
      if (stopped) return;
      stopped = true;
      clearTimeout(timer);
      if (failing) report(stop, null);
    };
    onCleanup(stop);
    if (immediate) tick(); else timer = setTimeout(tick, ms);
    return stop;
  }

  // A scope that dies with this one but can also be disposed on its own
  // (one tab of a view). Its polls report to the same place.
  function child() {
    const c = makeScope(paused, report);
    c.onCleanup(onCleanup(c.dispose));
    return c;
  }

  function dispose() {
    if (dead) return;
    dead = true;
    const fns = cleanups;
    cleanups = [];
    fns.reverse().forEach(run);
  }

  return { alive: () => !dead, onCleanup, poll, child, dispose };
}
