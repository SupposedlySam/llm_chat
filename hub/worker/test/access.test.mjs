// The verifier's cache, at its two seams: the JWKS fetch and the clock. The
// refusals a client can see are in the shared table (test/hub_cases.py) and
// run against this Worker under Miniflare; these are what only a fake clock
// and a counting fetch can show.

import { test } from "node:test";
import assert from "node:assert/strict";
import { AccessVerifier, accessNamespaces } from "../src/access.js";
import { Refused } from "../src/rules.js";
import { handClock } from "./sqlite.mjs";

const TEAM = "team.example.com";
const AUD = "AUD1";
const ALG = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };

const pair = await crypto.subtle.generateKey(
  { ...ALG, modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]) },
  true, ["sign", "verify"]);
const publicJwk = await crypto.subtle.exportKey("jwk", pair.publicKey);

const b64 = (bytes) => Buffer.from(bytes).toString("base64url");
const json64 = (value) => b64(new TextEncoder().encode(JSON.stringify(value)));

async function sign(claims, kid = "k1") {
  const signed = `${json64({ alg: "RS256", kid })}.${json64(claims)}`;
  const sig = await crypto.subtle.sign(ALG, pair.privateKey,
                                       new TextEncoder().encode(signed));
  return `${signed}.${b64(new Uint8Array(sig))}`;
}

function claims(clock, over = {}) {
  return { aud: [AUD], iss: `https://${TEAM}`, exp: clock.now / 1000 + 60,
           common_name: "abc.access", ...over };
}

/** A JWKS fetch that counts, and whose key ids a test can change. */
function certs(kids = ["k1"]) {
  const fetchJson = async (url) => {
    fetchJson.urls.push(url);
    if (fetchJson.fail) throw new Error("offline");
    return { keys: fetchJson.kids.map((kid) => ({ ...publicJwk, kid })) };
  };
  fetchJson.urls = [];
  fetchJson.kids = kids;
  return fetchJson;
}

function verifier(fetchJson, clock) {
  return new AccessVerifier({ teamDomain: TEAM, audience: AUD, fetchJson, clock });
}

test("the keys are fetched from the team's certs URL, once, and cached", async () => {
  const clock = handClock(), fetch = certs(), v = verifier(fetch, clock);
  await v.claims(await sign(claims(clock)));
  await v.claims(await sign(claims(clock)));
  assert.deepEqual(fetch.urls, [`https://${TEAM}/cdn-cgi/access/certs`]);
});

test("an unknown kid refetches at once: a rotated key is picked up", async () => {
  const clock = handClock(), fetch = certs(["k1"]), v = verifier(fetch, clock);
  await v.claims(await sign(claims(clock)));
  fetch.kids = ["k2"];
  await v.claims(await sign(claims(clock), "k2"));
  assert.equal(fetch.urls.length, 2);
});

test("the cache expires after an hour", async () => {
  const clock = handClock(), fetch = certs(), v = verifier(fetch, clock);
  await v.claims(await sign(claims(clock)));
  clock.now += 3600 * 1000;
  await v.claims(await sign(claims(clock)));
  assert.equal(fetch.urls.length, 1, "at exactly the TTL the cache still holds");
  clock.now += 1;
  await v.claims(await sign(claims(clock)));
  assert.equal(fetch.urls.length, 2);
});

test("a JWKS fetch that fails is a 502, not a crash and not a 401", async () => {
  const clock = handClock(), fetch = certs(), v = verifier(fetch, clock);
  fetch.fail = true;
  await assert.rejects(v.claims(await sign(claims(clock))),
                       (e) => e instanceof Refused && e.status === 502);
});

test("expiry is read against the clock, to the second", async () => {
  const clock = handClock(), v = verifier(certs(), clock);
  const token = await sign(claims(clock, { exp: clock.now / 1000 }));
  await v.claims(token);
  clock.now += 1;
  await assert.rejects(v.claims(token), /expired/);
});

test("a token with no expiry is expired", async () => {
  const clock = handClock(), v = verifier(certs(), clock);
  const { exp, ...forever } = claims(clock);
  await assert.rejects(v.claims(await sign(forever)), /expired/);
});

test("a client id named like an Object property maps to nothing", async () => {
  const clock = handClock();
  const namespaceFor = accessNamespaces(verifier(certs(), clock),
                                        new Map([["abc.access", "jonah"]]));
  const as = async (common_name) => namespaceFor(new Headers({
    "Cf-Access-Jwt-Assertion": await sign(claims(clock, { common_name })) }));
  assert.equal(await as("abc.access"), "jonah");
  for (const name of ["__proto__", "constructor", "toString"]) {
    await assert.rejects(as(name), (e) => e.status === 403, name);
  }
});
