// The Worker refuses to START with HUB_AUTH other than `access`. Cloudflare
// runs a script's top level when it is uploaded, so this refusal is what fails
// `wrangler deploy` for a value the build check cannot see: a `--var`, a
// secret, or a config passed with `--config` from outside hub/worker.
//
// Run here under Miniflare, through test/serve.mjs, as the parity tests run it.

import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const SERVE = join(dirname(fileURLToPath(import.meta.url)), "serve.mjs");
const ENV = { CF_TEAM_DOMAIN: "team.example.com", CF_ACCESS_AUD: "AUD1",
              HUB_NAMESPACES: JSON.stringify({ "abc.access": "jonah" }) };

async function start(env) {
  const child = spawn(process.execPath, [SERVE], { stdio: ["pipe", "pipe", "inherit"] });
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  child.stdin.write(JSON.stringify({ op: "start", env, jwks: { keys: [] } }) + "\n");
  const { value } = await lines.next();
  child.stdin.end();
  await new Promise((done) => child.on("close", done));
  return JSON.parse(value);
}

test("dev-insecure: the Worker does not start", async () => {
  const answer = await start({ ...ENV, HUB_AUTH: "dev-insecure" });
  assert.equal(answer.url, undefined);
  assert.match(answer.error, /HUB_AUTH=dev-insecure is not available on Workers/);
});

test("any other mode but access: the Worker does not start", async () => {
  const answer = await start({ ...ENV, HUB_AUTH: "none" });
  assert.match(answer.error, /HUB_AUTH must be `access`/);
});

test("access: the Worker starts", async () => {
  const answer = await start({ ...ENV, HUB_AUTH: "access" });
  assert.equal(answer.error, undefined);
  assert.match(answer.url, /^http:\/\/127\.0\.0\.1:\d+$/);
});
