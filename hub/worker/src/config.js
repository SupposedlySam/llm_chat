// The Worker's environment, read and refused as a whole.
//
// The Python hub refuses a bad config at startup, before it opens anything.
// A Worker refuses a bad HUB_AUTH when it loads (refuseInsecure, called from
// src/index.js). The rest may be set as secrets after the first deploy, so
// every request asks for the whole config, and a bad one answers 500 with the
// reason, before any body is read or any storage touched.

import { NAMESPACE_OK } from "./rules.js";

export class ConfigError extends Error {}

/**
 * HUB_AUTH must be `access`. There is no `dev-insecure` here: the Python
 * hub's header-trusting mode is for loopback tests, and a Worker is never on
 * loopback. src/index.js calls this when the script loads, so the upload
 * itself fails (Cloudflare runs a script's top level when it is deployed),
 * whether the value came from wrangler.jsonc, `--var` or a secret.
 * scripts/check-deployable.mjs refuses the committed config earlier, at build.
 */
export function refuseInsecure(env) {
  const mode = env.HUB_AUTH;
  if (mode !== "access") {
    throw new ConfigError(
      mode === "dev-insecure"
        ? "HUB_AUTH=dev-insecure is not available on Workers: it trusts a " +
          "header anyone can send. Set HUB_AUTH=access."
        : "HUB_AUTH must be `access`");
  }
}

export function configFromEnv(env) {
  refuseInsecure(env);
  let parsed;
  try {
    parsed = JSON.parse(env.HUB_NAMESPACES || "{}");
  } catch {
    throw new ConfigError("HUB_NAMESPACES is not JSON");
  }
  const entries = parsed && typeof parsed === "object" && !Array.isArray(parsed)
    ? Object.entries(parsed) : [];
  if (!entries.length ||
      entries.some(([, ns]) => typeof ns !== "string" || !NAMESPACE_OK.test(ns))) {
    throw new ConfigError("HUB_NAMESPACES must map client ids to valid namespaces");
  }
  for (const name of ["CF_TEAM_DOMAIN", "CF_ACCESS_AUD"]) {
    if (!env[name]) throw new ConfigError(`${name} is required`);
  }
  const rooms = (env.HUB_ROOMS || "").split(",").filter(Boolean);
  return {
    namespaces: new Map(entries),
    teamDomain: env.CF_TEAM_DOMAIN,
    audience: env.CF_ACCESS_AUD,
    rooms: rooms.length ? new Set(rooms) : null,
    // Optional: whom a person asks to get a machine connected, shown on the
    // welcome page. Set per hub, never committed.
    contact: env.HUB_CONTACT || "",
  };
}
