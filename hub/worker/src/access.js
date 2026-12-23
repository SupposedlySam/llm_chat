// Cloudflare Access JWTs, verified with WebCrypto.
//
// Access sits in front of the hub, checks the service token, and forwards a
// signed JWT in `Cf-Access-Jwt-Assertion`. The Worker VERIFIES it (RS256,
// against the team's published keys, audience, issuer and expiry) and trusts
// no header on its own: a request that reached the Worker some other way, such
// as its workers.dev name, carries no token Access signed.
//
// Two seams, so tests swap fakes: `fetchJson` (the JWKS fetch) and `clock`
// (milliseconds, like Date.now).

import { Refused } from "./rules.js";
import { welcomePage } from "./welcome.js";

export const CERTS_TTL_MS = 3600 * 1000;

const ALGORITHM = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };

export function b64urlBytes(text) {
  if (typeof text !== "string" || !/^[A-Za-z0-9_-]*$/.test(text)) {
    throw new Error("not base64url");
  }
  const b64 = text.replace(/-/g, "+").replace(/_/g, "/") +
    "=".repeat((4 - (text.length % 4)) % 4);
  return Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
}

function b64urlJson(text) {
  const value = JSON.parse(new TextDecoder().decode(b64urlBytes(text)));
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("not a JSON object");
  }
  return value;
}

export async function fetchJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${url} answered ${response.status}`);
  return response.json();
}

export class AccessVerifier {
  constructor({ teamDomain, audience, fetchJson: fetcher = fetchJson,
                clock = Date.now, ttlMs = CERTS_TTL_MS }) {
    this.certsUrl = `https://${teamDomain}/cdn-cgi/access/certs`;
    this.issuer = `https://${teamDomain}`;
    this.audience = audience;
    this.fetchJson = fetcher;
    this.clock = clock;
    this.ttlMs = ttlMs;
    this.keys = new Map();
    this.fetchedAt = 0;
  }

  /** The verifying key for `kid`, refetching the JWKS when the kid is
   * unknown or the cache is older than the TTL, as the Python hub does. */
  async key(kid) {
    if (!this.keys.has(kid) || this.clock() - this.fetchedAt > this.ttlMs) {
      let found;
      try {
        found = await this.fetchJson(this.certsUrl);
      } catch (error) {
        throw new Refused(502, `could not fetch the Access signing keys: ${error.message}`);
      }
      const keys = new Map();
      for (const jwk of found?.keys ?? []) {
        if (jwk?.kty !== "RSA" || typeof jwk.kid !== "string") continue;
        try {
          keys.set(jwk.kid, await crypto.subtle.importKey(
            "jwk", { kty: "RSA", n: jwk.n, e: jwk.e, ext: true },
            ALGORITHM, false, ["verify"]));
        } catch {
          // A key WebCrypto cannot read verifies nothing; skip it.
        }
      }
      this.keys = keys;
      this.fetchedAt = this.clock();
    }
    return this.keys.get(kid);
  }

  /** The token's claims, or Refused(401). Every check, every time. */
  async claims(token) {
    let head, body, signature, header, claims;
    try {
      const parts = token.split(".");
      if (parts.length !== 3) throw new Error("not three parts");
      [head, body] = parts;
      header = b64urlJson(head);
      claims = b64urlJson(body);
      signature = b64urlBytes(parts[2]);
    } catch {
      throw new Refused(401, "malformed Access token");
    }
    if (header.alg !== "RS256") {
      throw new Refused(401, "Access token is not RS256");
    }
    const key = await this.key(header.kid);
    let valid = false;
    if (key) {
      try {
        valid = await crypto.subtle.verify(
          ALGORITHM, key, signature, new TextEncoder().encode(`${head}.${body}`));
      } catch {
        valid = false;
      }
    }
    if (!valid) throw new Refused(401, "Access token signature does not verify");
    const aud = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
    if (!aud.includes(this.audience)) {
      throw new Refused(401, "Access token is for another application");
    }
    if (claims.iss !== this.issuer) {
      throw new Refused(401, "Access token is from another team");
    }
    const exp = typeof claims.exp === "number" ? claims.exp : 0;
    if (exp * 1000 < this.clock()) {
      throw new Refused(401, "Access token has expired");
    }
    return claims;
  }
}

/** The verified claims of the request's Access JWT, or Refused(401). */
export async function accessClaims(verifier, headers) {
  const token = headers.get("Cf-Access-Jwt-Assertion");
  if (!token) {
    throw new Refused(401, "no Access token: this hub is only reachable " +
                           "through Cloudflare Access");
  }
  return verifier.claims(token);
}

/** headers -> the welcome page, for any JWT that verifies, a person's or a
 * machine's. The page names no namespace, so it needs none. */
export function accessWelcome(verifier, contact) {
  return async function welcome(headers) {
    await accessClaims(verifier, headers);
    return welcomePage(contact);
  };
}

/** headers -> namespace, or Refused. `mapping` is a Map of client id to
 * namespace, so a client id like `__proto__` maps to nothing. */
export function accessNamespaces(verifier, mapping) {
  return async function namespaceFor(headers) {
    const claims = await accessClaims(verifier, headers);
    const clientId = typeof claims.common_name === "string" ? claims.common_name : "";
    const ns = mapping.get(clientId);
    if (!ns) {
      // The client id is not a secret, and naming it is what lets the person
      // wiring this up see which entry HUB_NAMESPACES is missing.
      throw new Refused(403, `this Access credential (common_name=${JSON.stringify(clientId)}) ` +
                             "has no namespace here");
    }
    return ns;
  };
}
