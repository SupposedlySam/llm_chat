#!/usr/bin/env node
// Serve the Worker locally under Miniflare, for test/test_hub_parity.py.
//
// It runs src/index.js exactly as deployed, with the bindings and Durable
// Objects wrangler.jsonc declares. The one thing faked is the network: the
// Worker's fetch of the Access signing keys is answered here, with the keys
// the test signs its tokens with. Nothing else leaves the process.
//
// A line-per-message protocol on stdin and stdout, JSON each way:
//   {"op": "start", "env": {...}, "jwks": {...}}  -> {"url": "http://127.0.0.1:N"}
//       a FRESH hub: the old one is disposed, with all its storage
//   {"op": "logs"}  -> {"logs": ["GET /v1/whoami 200", ...]}, then cleared
// End of stdin disposes the hub and exits.

import { createInterface } from "node:readline";
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Miniflare, convertV4MiniflareOptions } from "miniflare";
import { parseJsonc } from "../scripts/check-deployable.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const config = parseJsonc(readFileSync(join(ROOT, "wrangler.jsonc"), "utf8"));

let mf = null;
let logs = [];

function options(env, jwks) {
  const durableObjects = {};
  for (const { name, class_name: className } of config.durable_objects.bindings) {
    durableObjects[name] = { className, useSQLite: true };
  }
  // Every file under src/, `main` first: the deployable set and nothing else,
  // so a Worker that imported test code would fail here as it would deploy.
  const main = join(ROOT, config.main);
  const rest = readdirSync(join(ROOT, "src"), { recursive: true })
    .map((name) => join(ROOT, "src", name))
    .filter((path) => path.endsWith(".js") && path !== main)
    .sort();
  return {
    modulesRoot: ROOT,
    modules: [main, ...rest].map((path) => ({ type: "ESModule", path })),
    compatibilityDate: config.compatibility_date,
    bindings: { ...config.vars, ...env },
    durableObjects,
    host: "127.0.0.1",
    port: 0,
    logRequests: false,
    telemetry: { enabled: false },
    handleStructuredLogs: (log) => logs.push(String(log.message)),
    outboundService: (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/cdn-cgi/access/certs" &&
          url.hostname === env.CF_TEAM_DOMAIN) {
        return new Response(JSON.stringify(jwks), {
          headers: { "Content-Type": "application/json" } });
      }
      return new Response("no network in tests", { status: 502 });
    },
  };
}

const reply = (value) => process.stdout.write(JSON.stringify(value) + "\n");

const lines = createInterface({ input: process.stdin });
for await (const line of lines) {
  const command = JSON.parse(line);
  try {
    if (command.op === "start") {
      if (mf) await mf.dispose();
      logs = [];
      mf = new Miniflare(convertV4MiniflareOptions(options(command.env, command.jwks)));
      const url = await mf.ready;
      reply({ url: url.origin });
    } else if (command.op === "logs") {
      reply({ logs });
      logs = [];
    } else {
      reply({ error: `unknown op ${command.op}` });
    }
  } catch (error) {
    reply({ error: String(error?.stack ?? error) });
  }
}
if (mf) await mf.dispose();
