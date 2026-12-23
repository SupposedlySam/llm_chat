// The hub's routes, independent of HTTP and of where things are stored, so a
// test can drive it with fakes. Mirrors Hub.handle in hub/llm_chat_hub.py.
//
// Collaborators:
//   namespaceFor(headers) -> namespace, or throws Refused
//   rooms                 -> a Set of allowed rooms, or null for any
//   roomLog(room)         -> {append(room, origin, message), since(room, seq)}
//   directory             -> {setPresence, presence, setKey, allKeys}
//   clock                 -> milliseconds, like Date.now
//   welcome(headers)      -> the welcome page's HTML, or throws Refused;
//                            null for no page

import { ageKey, liveNames, message, Refused, roomName, sinceParam } from "./rules.js";
import { wantsHtml } from "./welcome.js";

export class Hub {
  constructor({ namespaceFor, rooms = null, roomLog, directory, clock = Date.now,
                welcome = null }) {
    this.namespaceFor = namespaceFor;
    this.welcome = welcome;
    this.rooms = rooms;
    this.roomLog = roomLog;
    this.directory = directory;
    this.clock = clock;
  }

  /** {status, payload}, or {status, html} for the welcome page. Every refusal
   * is a thrown Refused with its status. */
  async handle({ method, path, query, headers, body }) {
    // A browser at the root. ONLY here does a credential with no namespace
    // get an answer: everything below asks namespaceFor.
    if (this.welcome && method === "GET" && path === "/" && wantsHtml(headers)) {
      return { status: 200, html: await this.welcome(headers) };
    }
    const ns = await this.namespaceFor(headers);
    const parts = path.split("/").filter(Boolean);
    const route = parts.join("/");
    if (route === "v1/whoami" && method === "GET") {
      return { status: 200, payload: { namespace: ns } };
    }
    if (route === "v1/presence") {
      if (method === "GET") {
        return { status: 200, payload: {
          now: Math.trunc(this.clock() / 1000),
          names: await this.directory.presence() } };
      }
      if (method === "PUT") {
        await this.directory.setPresence(ns, liveNames(ns, body));
        return { status: 200, payload: { ok: true } };
      }
    }
    if (route === "v1/keys") {
      if (method === "GET") {
        return { status: 200, payload: { keys: await this.directory.allKeys() } };
      }
      if (method === "PUT") {
        const changed = await this.directory.setKey(ns, ageKey(body));
        return { status: 200, payload: { namespace: ns, changed } };
      }
    }
    if (parts.length === 4 && parts[0] === "v1" && parts[1] === "rooms" &&
        parts[3] === "messages") {
      const room = roomName(unquote(parts[2]), this.rooms);
      if (method === "GET") {
        const since = sinceParam(query);
        return { status: 200, payload: {
          messages: await this.roomLog(room).since(room, since) } };
      }
      if (method === "POST") {
        const result = await this.roomLog(room).append(room, ns, message(ns, body));
        return { status: result.new ? 201 : 200,
                 payload: { seq: result.seq, new: result.new } };
      }
    }
    throw new Refused(404, "no such endpoint");
  }
}

/** urllib.parse.unquote: a malformed escape stays as it was, never throws. */
function unquote(text) {
  try {
    return decodeURIComponent(text);
  } catch {
    return text;
  }
}
