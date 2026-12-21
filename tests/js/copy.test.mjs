/* User-facing copy across the SPA (music_scout/web/static). */
import { test } from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const STATIC = fileURLToPath(new URL("../../music_scout/web/static/", import.meta.url));
const sources = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((e) =>
  e.isDirectory() ? sources(join(dir, e.name)) : e.name.endsWith(".js") ? [join(dir, e.name)] : []);

test("X1: no message says a pass was spawned; actions only ask for one", () => {
  const stale = sources(STATIC).flatMap((f) => readFileSync(f, "utf8").split("\n")
    .flatMap((line, i) => (/pass spawned|spawn(s|ed)? a pass/i.test(line) ? [`${f.slice(STATIC.length)}:${i + 1}`] : [])));
  assert.deepEqual(stale, [], "X1: a pass is requested and starts shortly (or after the running one); nothing spawns it");
});

// Every route that can ask the hunt loop for a pass, each answering pass_request.
const ASKS_FOR_A_PASS = /api\("\/api\/(pass|add|request|retry|artist_check|request_artist|request_bulk|recovery\/requeue|spotify\/request|spotify\/spdc|spotify\/exchange|library\/want|playlist_toggle|resolve_url)"/g;

test("R2-6: one helper words what came of a pass request, and every route that can ask for one reports through it", () => {
  const lines = sources(STATIC).flatMap((f) => readFileSync(f, "utf8").split("\n").map((line, i) => [`${f.slice(STATIC.length)}:${i + 1}`, line]));
  const where = (re) => lines.filter(([, line]) => re.test(line)).map(([at]) => at);
  assert.equal(where(/pass is queued/i).length, 1, `R2-6: the queued phrase must be written once, found at ${where(/pass is queued/i)}`);
  assert.equal(where(/no pass could be queued/i).length, 1, `R2-6: the failed phrase must be written once, found at ${where(/no pass could be queued/i)}`);
  assert.deepEqual(where(/pass_queued/), [], "R2-6: the server answers pass_request now; pass_queued is gone");
  assert.deepEqual(where(/pass will start shortly|— syncing/), [], "R2-6: no message may promise a pass the server did not confirm");
  const count = (src, re) => (src.match(re) || []).length;
  const unreported = sources(STATIC).map((f) => [f.slice(STATIC.length), readFileSync(f, "utf8")])
    .filter(([, src]) => count(src, ASKS_FOR_A_PASS) > count(src, /passToast\(/g)).map(([f]) => f);
  assert.deepEqual(unreported, [], "R2-6: these files call a pass-requesting route more often than they report its pass_request with passToast");
});

test("R2-5: every route that can start a library-changing job is started through startLibraryJob, so none skips the facet refresh", () => {
  const direct = (route) => sources(STATIC).flatMap((f) => readFileSync(f, "utf8").split("\n")
    .flatMap((line, i) => (line.includes(`api("${route}"`) ? [`${f.slice(STATIC.length)}:${i + 1}`] : [])));
  for (const route of ["/api/library/beet", "/api/library/removal/undo", "/api/beets/import", "/api/beets/smart_merge", "/api/beets/maintenance", "/api/beets/scripts/run"]) {
    assert.deepEqual(direct(route), [], `R2-5: ${route} must be started through startLibraryJob`);
  }
});

test("X4: no view keeps its own list of which want statuses are open", () => {
  // A list of open statuses, as an array literal, a comma-joined filter, a
  // chain of status tests or a hand-made sum of status counts; the queue's
  // chip list of every status runs on past them and does not match.
  const OPEN_LIST = /\[\s*"wanted",\s*"grabbed"(,\s*"exhausted")?\s*\]|\[\s*"wanted",\s*"exhausted"\s*\]|"wanted,grabbed(,exhausted)?"|status === "(wanted|grabbed|exhausted)"\s*\|\||\.(wanted|grabbed|exhausted) \|\| 0\)\s*\+/;
  const own = sources(STATIC).flatMap((f) => readFileSync(f, "utf8").split("\n")
    .flatMap((line, i) => (OPEN_LIST.test(line) ? [`${f.slice(STATIC.length)}:${i + 1}`] : [])));
  assert.deepEqual(own, [], "X4: which statuses are open is status.open_statuses, read through isOpen");
});

test("X5: every Clear says what Clear does in the one shared text", () => {
  const all = sources(STATIC).map((f) => readFileSync(f, "utf8")).join("\n");
  assert.equal((all.match(/Clearing unlinks this source/g) || []).length, 1, "X5: the Clear text is CLEAR_SOURCE_EFFECT, written once");
  assert.doesNotMatch(all, /open or parked|Done wants stay/, "X5: no Clear may describe the old parking Clear");
});

test("X9: no rule is read off a want's source label or bound kind", () => {
  const rules = sources(STATIC).flatMap((f) => readFileSync(f, "utf8").split("\n")
    .flatMap((line, i) => (/\.(source|bound_kind)\s*[!=]==?\s*"|"\s*[!=]==?\s*\w+\.(source|bound_kind)\b/.test(line) ? [`${f.slice(STATIC.length)}:${i + 1}`] : [])));
  assert.deepEqual(rules, [], "X9: source is only the first link's label; the server sends the rules it enforces (lossless_only)");
});
