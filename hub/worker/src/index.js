// The llm_chat hub as a Cloudflare Worker: the same HTTP API, the same Access
// auth, and the same guarantees as hub/llm_chat_hub.py. See hub/README.md,
// "Deploy on Cloudflare Workers".
//
// This file is HTTP and wiring only: read the body, build the hub from the
// environment, answer JSON, log one line. What a request may do is hub.js and
// rules.js; where it is kept is storage.js and objects.js.

import { env as startupEnv } from "cloudflare:workers";
import { AccessVerifier, accessNamespaces, accessWelcome } from "./access.js";
import { ConfigError, configFromEnv, refuseInsecure } from "./config.js";
import { Hub } from "./hub.js";
import { DRAIN_MAX, MAX_BODY, Refused } from "./rules.js";

export { HubDirectory, RoomLog } from "./objects.js";

// A Worker that would trust a header must not start at all. Cloudflare runs
// this top level when the script is uploaded, so a throw here fails
// `wrangler deploy` itself, whatever set HUB_AUTH. The rest of the config
// (secrets set after the first deploy) is checked per request.
refuseInsecure(startupEnv);

const METHODS = new Set(["GET", "POST", "PUT"]);

// One verifier per team and audience, kept for the isolate's life, so the
// JWKS is fetched once an hour rather than once a request.
const verifiers = new Map();

function verifierFor(config) {
  const id = `${config.teamDomain}\n${config.audience}`;
  if (!verifiers.has(id)) {
    verifiers.set(id, new AccessVerifier({
      teamDomain: config.teamDomain, audience: config.audience }));
  }
  return verifiers.get(id);
}

/** The hub for this environment. Storage is the two Durable Objects. */
export function hubFromEnv(env) {
  const config = configFromEnv(env);
  const directory = env.DIRECTORY.get(env.DIRECTORY.idFromName("directory"));
  const verifier = verifierFor(config);
  return new Hub({
    namespaceFor: accessNamespaces(verifier, config.namespaces),
    welcome: accessWelcome(verifier, config.contact),
    rooms: config.rooms,
    roomLog: (room) => env.ROOMS.get(env.ROOMS.idFromName(room)),
    directory,
  });
}

/** The request's JSON body, or null when it has none. Read BEFORE the
 * credential is checked, as the Python hub does, so a body too large is a
 * 413 whoever sends it. */
async function readBody(request) {
  const declared = Number(request.headers.get("Content-Length") || 0);
  if (declared > MAX_BODY) {
    await throwAway(request.body);
    throw new Refused(413, "body too large");
  }
  const text = await request.text();
  if (new TextEncoder().encode(text).length > MAX_BODY) {
    throw new Refused(413, "body too large");
  }
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    throw new Refused(400, "body is not JSON");
  }
}

/** Reads a refused body and keeps none of it. Answering with bytes still
 * arriving resets the connection, and the sender sees no 413. Bounded, because
 * no credential has been looked at yet. */
async function throwAway(body) {
  if (!body) return;
  let left = DRAIN_MAX;
  for await (const chunk of body) {
    left -= chunk.length;
    if (left <= 0) return;
  }
}

function json(status, payload) {
  return new Response(JSON.stringify(payload), {
    status, headers: { "Content-Type": "application/json" } });
}

export async function serve(request, env, makeHub = hubFromEnv) {
  const url = new URL(request.url);
  let status, payload, html;
  try {
    if (!METHODS.has(request.method)) {
      throw new Refused(501, `unsupported method ${request.method}`);
    }
    const hub = makeHub(env);
    const body = await readBody(request);
    ({ status, payload, html } = await hub.handle({
      method: request.method, path: url.pathname, query: url.searchParams,
      headers: request.headers, body }));
  } catch (error) {
    if (error instanceof Refused) {
      ({ status } = error);
      payload = { error: error.message };
    } else if (error instanceof ConfigError) {
      status = 500;
      payload = { error: `hub misconfigured: ${error.message}` };
    } else {
      // Logged by name and message only: a stack can quote the request.
      console.error(`hub error: ${error?.name}: ${error?.message}`);
      status = 500;
      payload = { error: "internal error" };
    }
  }
  // Method, path and status only. Never bodies: they are messages.
  console.log(`${request.method} ${url.pathname}${url.search} ${status}`);
  if (html !== undefined) {
    return new Response(html, {
      status, headers: { "Content-Type": "text/html; charset=utf-8" } });
  }
  return json(status, payload);
}

export default {
  fetch: (request, env) => serve(request, env),
};
