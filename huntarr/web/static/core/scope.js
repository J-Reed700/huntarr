/* View lifecycle scope: the timers, listeners and polls a view starts are
   registered here and torn down together when the view goes away. */
export function createScope({ paused = () => false } = {}) {
  let cleanups = [];
  function onCleanup(fn) { cleanups.push(fn); }
  function poll(fn, ms, { immediate = true } = {}) {
    let stopped = false, timer = null, running = false;
    const tick = async () => {
      if (stopped || paused()) {
        if (!stopped) timer = setTimeout(tick, ms);
        return;
      }
      if (!running) { running = true; try { await fn(); } catch (e) { console.warn("poll", e); } running = false; }
      if (!stopped) timer = setTimeout(tick, ms);
    };
    if (immediate) tick(); else timer = setTimeout(tick, ms);
    const stop = () => { stopped = true; clearTimeout(timer); };
    onCleanup(stop);
    return stop;
  }
  function dispose() {
    const fns = cleanups;
    cleanups = [];
    fns.forEach(f => { try { f(); } catch {} });
  }
  return { onCleanup, poll, dispose };
}
