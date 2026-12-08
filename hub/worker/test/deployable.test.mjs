// scripts/check-deployable.mjs, the build step that keeps dev-insecure (and
// anything else that trusts a header) out of a deployed Worker. Each test
// copies this Worker into a temporary directory, breaks one thing, and asks.

import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { parseJsonc, problems } from "../scripts/check-deployable.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SCRIPT = join(ROOT, "scripts", "check-deployable.mjs");

function copy(t) {
  const dir = mkdtempSync(join(tmpdir(), "hub-worker-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  cpSync(join(ROOT, "src"), join(dir, "src"), { recursive: true });
  cpSync(join(ROOT, "wrangler.jsonc"), join(dir, "wrangler.jsonc"));
  return dir;
}

function editConfig(dir, edit) {
  const path = join(dir, "wrangler.jsonc");
  const config = parseJsonc(readFileSync(path, "utf8"));
  edit(config);
  writeFileSync(path, JSON.stringify(config));
}

function append(dir, file, text) {
  const path = join(dir, file);
  writeFileSync(path, readFileSync(path, "utf8") + text);
}

test("this Worker, as committed, is deployable", () => {
  assert.deepEqual(problems(ROOT), []);
});

test("HUB_AUTH other than access is refused, at the top level", (t) => {
  for (const mode of ["dev-insecure", undefined, "none"]) {
    const dir = copy(t);
    editConfig(dir, (c) => { c.vars.HUB_AUTH = mode; });
    assert.match(problems(dir).join("\n"), /HUB_AUTH/, String(mode));
  }
});

test("...and in every named environment, which does not inherit vars", (t) => {
  const dir = copy(t);
  editConfig(dir, (c) => { c.env = { staging: { vars: { HUB_ROOMS: "x" } } }; });
  assert.match(problems(dir).join("\n"), /env\.staging: vars\.HUB_AUTH is null/);
});

test("any mention of the dev-mode header under src/ is refused", (t) => {
  const dir = copy(t);
  append(dir, "src/hub.js", '\nconst h = "X-Hub-Namespace";\n');
  assert.match(problems(dir).join("\n"), /src\/hub\.js mentions X-Hub-Namespace/);
});

test("an import reaching outside src/ is refused, however deep", (t) => {
  const dir = copy(t);
  append(dir, "src/rules.js", '\nimport "../test/sqlite.mjs";\n');
  assert.match(problems(dir).join("\n"), /reaches test\/sqlite\.mjs, outside src/);
});

test("a package import is refused: only src/ and cloudflare:workers deploy", (t) => {
  const dir = copy(t);
  append(dir, "src/hub.js", '\nexport { x } from "some-package";\n');
  assert.match(problems(dir).join("\n"), /imports some-package/);
});

test("a main other than src/index.js is refused", (t) => {
  const dir = copy(t);
  editConfig(dir, (c) => { c.main = "test/serve.mjs"; });
  assert.match(problems(dir).join("\n"), /main is "test\/serve\.mjs"/);
});

test("the command exits 1 and names each problem, 0 when deployable", (t) => {
  const ok = spawnSync(process.execPath, [SCRIPT], { encoding: "utf8" });
  assert.equal(ok.status, 0, ok.stderr);
  const dir = copy(t);
  editConfig(dir, (c) => { c.vars.HUB_AUTH = "dev-insecure"; });
  const refused = spawnSync(process.execPath, [SCRIPT, "--root", dir], { encoding: "utf8" });
  assert.equal(refused.status, 1);
  assert.match(refused.stderr, /refusing to deploy this hub[\s\S]*dev-insecure is never deployable/);
});

test("parseJsonc keeps // and /* inside strings, and drops trailing commas", () => {
  assert.deepEqual(parseJsonc('{"a": "http://x/*y*/", // note\n "b": [1,2,], /* c */}'),
                   { a: "http://x/*y*/", b: [1, 2] });
});
