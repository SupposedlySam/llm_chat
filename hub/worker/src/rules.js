// What a request may carry, and every refusal it can earn.
//
// The constants and the ORDER of the checks follow hub/llm_chat_hub.py, so a
// body with two faults earns the same status from either hub. Pure functions:
// nothing here touches storage, the network or the clock.

export const MAX_TEXT = 20000;
export const MAX_PAGE = 500;
// Enough for any legal message: a character JSON escapes takes 6 bytes, and
// one outside the basic plane 12.
export const MAX_BODY = 16 * MAX_TEXT;
// How much of a body over the limit is read off the wire before the answer.
export const DRAIN_MAX = 4 * 1024 * 1024;
export const PRESENCE_MAX = 200;
export const KINDS = ["say", "join", "leave", "topic", "close"];

// Anchored with \z semantics: JavaScript's `$` without the m flag matches only
// at the very end, so `jonah.acme\n` is refused. (Python's `$` also matches
// before a final newline; see "Where this diverges" in hub/README.md.)
export const NAME_OK = /^[a-z0-9][a-z0-9._-]{0,63}$/i;
export const NAMESPACE_OK = /^[a-z0-9][a-z0-9_-]{0,23}$/i;
// An age X25519 recipient: `age1` and 58 characters of lowercase bech32.
export const AGE_KEY_OK = /^age1[02-9ac-hj-np-z]{58}$/;

/** A request refused with an HTTP status and a reason for the caller. */
export class Refused extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

const isObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

/** Python's truthiness, for `body.get("extra") or {}`. */
const falsy = (value) =>
  value === null || value === undefined || value === false || value === 0 ||
  value === "" || (Array.isArray(value) && value.length === 0) ||
  (isObject(value) && Object.keys(value).length === 0);

export function roomName(name, rooms) {
  if (typeof name !== "string" || !NAME_OK.test(name)) {
    throw new Refused(400, "bad room name");
  }
  if (rooms && !rooms.has(name)) {
    throw new Refused(404, `no bridged room called ${name} on this hub`);
  }
  return name;
}

/** Each name must be well formed and inside the caller's namespace. */
export function checkNames(ns, names) {
  for (const name of names) {
    if (typeof name !== "string" || !NAME_OK.test(name)) {
      throw new Refused(400, `bad name: ${JSON.stringify(name ?? null)}`);
    }
    if (!name.startsWith(ns + ".")) {
      throw new Refused(403, `${ns} may only speak for ${ns}.*, not ${name}`);
    }
  }
}

/** `?since=N`, as Python's int() reads it; absent or blank is 0. */
export function sinceParam(query) {
  const given = query.getAll("since").filter((v) => v !== "");
  const raw = given.length ? given[0] : "0";
  if (!/^\s*[+-]?\d+\s*$/.test(raw)) {
    throw new Refused(400, "since must be a number");
  }
  return Number.parseInt(raw.trim(), 10);
}

/** Python's int() over a JSON value: truncates a float, reads a digit string. */
function pyInt(value) {
  if (typeof value === "boolean") return value ? 1 : 0;
  if (typeof value === "number" && Number.isFinite(value)) {
    return Math.trunc(value);
  }
  if (typeof value === "string" && /^\s*[+-]?\d+\s*$/.test(value)) {
    return Number.parseInt(value.trim(), 10);
  }
  return null;
}

export function liveNames(ns, body) {
  const names = isObject(body) ? body.live : undefined;
  if (!Array.isArray(names) || names.length > PRESENCE_MAX) {
    throw new Refused(400, "live must be a list of names");
  }
  checkNames(ns, names);
  return names;
}

/** The key a PUT /v1/keys carries. A `namespace` in the body is ignored:
 * the credential already said whose key this is. */
export function ageKey(body) {
  const age = isObject(body) ? body.age : undefined;
  if (typeof age !== "string" || !AGE_KEY_OK.test(age)) {
    throw new Refused(400, "age must be an age public key (age1 and 58 " +
                           "bech32 characters)");
  }
  return age;
}

/** A POSTed message, validated in the Python hub's order. */
export function message(ns, body) {
  if (!isObject(body)) throw new Refused(400, "body must be a JSON object");
  const sender = body.from;
  const text = body.text;
  checkNames(ns, [sender]);
  // Length in code points, as Python's len() counts, not UTF-16 units.
  if (typeof text !== "string" || !text || [...text].length > MAX_TEXT) {
    throw new Refused(400, `text must be 1-${MAX_TEXT} characters`);
  }
  const kind = "kind" in body ? body.kind : "say";
  if (!KINDS.includes(kind)) {
    throw new Refused(400, `kind must be one of ${KINDS.join(", ")}`);
  }
  const audience = body.audience ?? null;
  if (audience !== null && typeof audience !== "string") {
    throw new Refused(400, "audience must be a string or null");
  }
  const originSeq = pyInt(body.origin_seq);
  if (originSeq === null) throw new Refused(400, "origin_seq is required");
  const extra = falsy(body.extra) ? {} : body.extra;
  if (!isObject(extra)) throw new Refused(400, "extra must be an object");
  return { from: sender, text, kind, audience, origin_seq: originSeq, extra };
}
