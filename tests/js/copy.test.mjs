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
