/* User-facing copy across the SPA (huntarr/web/static). */
import { test } from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const STATIC = fileURLToPath(new URL("../../huntarr/web/static/", import.meta.url));
const sources = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((e) =>
  e.isDirectory() ? sources(join(dir, e.name)) : e.name.endsWith(".js") ? [join(dir, e.name)] : []);

test("X1: no message says a pass was spawned; actions only ask for one", () => {
  const stale = sources(STATIC).flatMap((f) => readFileSync(f, "utf8").split("\n")
    .flatMap((line, i) => (/pass spawned|spawn(s|ed)? a pass/i.test(line) ? [`${f.slice(STATIC.length)}:${i + 1}`] : [])));
  assert.deepEqual(stale, [], "X1: a pass is requested and starts shortly (or after the running one); nothing spawns it");
});

test("R2-6: one helper words whether a pass is queued, and every request that queues one reports through it", () => {
  const lines = sources(STATIC).flatMap((f) => readFileSync(f, "utf8").split("\n").map((line, i) => [`${f.slice(STATIC.length)}:${i + 1}`, line]));
  const where = (re) => lines.filter(([, line]) => re.test(line)).map(([at]) => at);
  assert.equal(where(/a pass is queued/).length, 1, `R2-6: the phrase must be defined once, found at ${where(/a pass is queued/)}`);
  assert.deepEqual(where(/pass will start shortly/), [], "R2-6: no message may promise a pass the server did not confirm");
  const count = (src, re) => (src.match(re) || []).length;
  const unreported = sources(STATIC).map((f) => [f.slice(STATIC.length), readFileSync(f, "utf8")])
    .filter(([, src]) => count(src, /api\("\/api\/(add|retry|artist_check)"/g) > count(src, /passToast\(/g)).map(([f]) => f);
  assert.deepEqual(unreported, [], "R2-6: these files ask for a pass more often than they report pass_queued with passToast");
});
