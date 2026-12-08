#!/usr/bin/env node
// Refuse to deploy a hub that could trust a header anyone can send.
//
// The Python hub's `dev-insecure` mode trusts an X-Hub-Namespace header, and
// it is safe only because it refuses to bind anywhere but loopback. A Worker
// is never on loopback, so it has no such mode, and this script is what keeps
// it that way. wrangler.jsonc names it as the build command, and `wrangler
// deploy` runs the build command first and stops when it fails.
//
// It refuses when:
//   - `main` is not src/index.js;
//   - anything `main` imports, however deep, lies outside src/ (the test
//     harness lives in test/ and must never be bundled);
//   - any file under src/ mentions the dev-mode header, X-Hub-Namespace;
//   - HUB_AUTH is not `access` in `vars`, or in any `env.<name>.vars`
//     (wrangler does not inherit vars into a named environment).
//
// What it cannot see: it checks the tree it lives in (hub/worker), not the
// config wrangler was handed, so `wrangler deploy --config <elsewhere>`, a
// `--var HUB_AUTH:...` or `wrangler secret put HUB_AUTH` all pass it. Those
// are caught by the Worker itself: src/index.js refuses to start when
// HUB_AUTH is not `access`, and Cloudflare runs that top level when the
// script is uploaded, so the deploy fails there (test/startup.test.mjs shows
// workerd refusing to start; a real upload has not been tried).
//
//     node scripts/check-deployable.mjs [--root <dir>]

import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

const HEADER = /x-hub-namespace/i;
const ALLOWED_BARE = new Set(["cloudflare:workers"]);

/** JSON with comments and trailing commas, as wrangler.jsonc allows. */
export function parseJsonc(text) {
  let out = "";
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === '"') {
      let j = i + 1;
      while (j < text.length && text[j] !== '"') j += text[j] === "\\" ? 2 : 1;
      out += text.slice(i, j + 1);
      i = j;
    } else if (c === "/" && text[i + 1] === "/") {
      while (i < text.length && text[i] !== "\n") i++;
      out += "\n";
    } else if (c === "/" && text[i + 1] === "*") {
      i = text.indexOf("*/", i + 2);
      if (i < 0) throw new Error("unterminated comment");
      i += 1;
    } else {
      out += c;
    }
  }
  return JSON.parse(out.replace(/,(\s*[}\]])/g, "$1"));
}

function specifiers(source) {
  const found = [];
  const pattern = /\b(?:import|export)\b[^;"'`]*?\bfrom\s*["']([^"']+)["']|\bimport\s*\(?\s*["']([^"']+)["']/g;
  for (const match of source.matchAll(pattern)) found.push(match[1] ?? match[2]);
  return found;
}

function walk(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    return entry.isDirectory() ? walk(path) : [path];
  });
}

/** Every reason this tree must not be deployed; empty when it may. */
export function problems(root) {
  const found = [];
  const configPath = join(root, "wrangler.jsonc");
  if (!existsSync(configPath)) return [`no wrangler.jsonc in ${root}`];
  const config = parseJsonc(readFileSync(configPath, "utf8"));
  const src = resolve(root, "src");

  const main = config.main?.replace(/^\.\//, "");
  if (main !== "src/index.js") {
    found.push(`main is ${JSON.stringify(config.main)}, not src/index.js`);
  } else {
    const seen = new Set();
    const queue = [resolve(root, main)];
    while (queue.length) {
      const file = queue.pop();
      if (seen.has(file)) continue;
      seen.add(file);
      if (!file.startsWith(src + sep)) {
        found.push(`src/index.js reaches ${relative(root, file)}, outside src/`);
        continue;
      }
      if (!existsSync(file)) {
        found.push(`src/index.js imports ${relative(root, file)}, which does not exist`);
        continue;
      }
      for (const spec of specifiers(readFileSync(file, "utf8"))) {
        if (spec.startsWith(".")) queue.push(resolve(dirname(file), spec));
        else if (!ALLOWED_BARE.has(spec)) {
          found.push(`${relative(root, file)} imports ${spec}: only src/ and cloudflare:workers are deployed`);
        }
      }
    }
  }

  if (existsSync(src)) {
    for (const file of walk(src)) {
      if (HEADER.test(readFileSync(file, "utf8"))) {
        found.push(`${relative(root, file)} mentions X-Hub-Namespace, the dev-insecure header`);
      }
    }
  }

  const environments = [["top level", config]].concat(
    Object.entries(config.env ?? {}).map(([name, env]) => [`env.${name}`, env]));
  for (const [where, env] of environments) {
    const mode = env?.vars?.HUB_AUTH;
    if (mode !== "access") {
      found.push(`${where}: vars.HUB_AUTH is ${JSON.stringify(mode ?? null)}; ` +
                 "a deployed hub must use `access` (dev-insecure is never deployable)");
    }
  }
  return found;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const at = process.argv.indexOf("--root");
  const root = at > 0 ? resolve(process.argv[at + 1])
                      : resolve(dirname(fileURLToPath(import.meta.url)), "..");
  const found = problems(root);
  if (found.length) {
    console.error("refusing to deploy this hub:");
    for (const problem of found) console.error(`  - ${problem}`);
    process.exit(1);
  }
  console.log("deployable: HUB_AUTH=access, and src/ trusts no namespace header");
}
