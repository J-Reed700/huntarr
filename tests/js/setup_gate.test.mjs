/* First-run setup gate (app.js authGate("setup")). */
import { test, before } from "node:test";
import assert from "node:assert/strict";
import { bootApp, until } from "./support/browser.mjs";

let b;
before(async () => { b = await bootApp({ me: null }); });

test("R1-F19: the setup token field is required and offered to one-time-code autofill", () => {
  const token = b.$(".gate").querySelectorAll("input").find((i) => /setup token/i.test(i.placeholder));
  assert.ok(token.hasAttribute("required"), "R1-F19: the setup token must be required");
  assert.equal(token.getAttribute("autocomplete"), "one-time-code", "R1-F19: the setup token is a one-time code");
});

test("SEC-3: the setup form asks for the setup token and sends it as setup_token", async () => {
  const gate = b.$(".gate");
  assert.equal(gate?.dataset.mode, "setup");
  const inputs = gate.querySelectorAll("input");
  const byPh = (re) => inputs.find((i) => re.test(i.placeholder));
  const token = byPh(/setup token/i);
  assert.ok(token, "SEC-3: the setup form needs a Setup token input");
  assert.match(gate.textContent, /setup-token/, "SEC-3: the hint must say where the token is written");
  assert.match(gate.textContent, /log/i, "SEC-3: the hint must mention the server log");
  b.route("/api/auth/setup", (_url, body) => ({ ok: true, user: { username: body.username, display: "", role: "admin" } }));
  byPh(/^username$/).value = "admin1";
  byPh(/^password$/).value = "correct horse";
  byPh(/repeat password/).value = "correct horse";
  token.value = "  tok-123  ";
  b.submit(gate.querySelector("form"));
  await until(() => b.calls("/api/auth/setup").length, { what: "setup POST" });
  const body = b.calls("/api/auth/setup")[0].body;
  assert.equal(body.setup_token, "tok-123", "SEC-3: the token must be sent (trimmed) as setup_token");
  assert.equal(body.username, "admin1");
});
