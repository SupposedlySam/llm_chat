// The hub's tables, over a small SQL port, with the same schema as the
// Python hub's SQLite file.
//
// A port, not the Durable Object API directly, so the logic runs against any
// SQLite: a Durable Object's storage in production (objects.js) and node:sqlite
// in the unit tests. The port is two calls:
//
//     exec(query, ...bindings) -> an array of row objects
//     transaction(fn)          -> fn's result, all of it or none of it
//
// Every method here is SYNCHRONOUS. That is what makes the per-room seq
// gap-free: a Durable Object runs one call at a time and cannot interleave a
// call that never awaits, which is what the Python hub's lock gives it.

import { MAX_PAGE } from "./rules.js";

export class MessageLog {
  /** One room's append-only log. `clock` is milliseconds, like Date.now. */
  constructor(sql, room, clock = Date.now) {
    this.sql = sql;
    this.room = room;
    this.clock = clock;
    sql.exec(`CREATE TABLE IF NOT EXISTS messages (
        room TEXT NOT NULL, seq INTEGER NOT NULL,
        origin TEXT NOT NULL, origin_seq INTEGER NOT NULL,
        sender TEXT NOT NULL, text TEXT NOT NULL,
        audience TEXT, kind TEXT NOT NULL, extra TEXT,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (room, seq),
        UNIQUE (room, origin, origin_seq))`);
  }

  /** {seq, new}. IDEMPOTENT on (origin, origin_seq): a bridge whose response
   * was lost retries, and must not post twice. */
  append(origin, message) {
    return this.sql.transaction(() => {
      const [found] = this.sql.exec(
        "SELECT seq FROM messages WHERE room=? AND origin=? AND origin_seq=?",
        this.room, origin, message.origin_seq);
      if (found) return { seq: found.seq, new: false };
      const [{ last }] = this.sql.exec(
        "SELECT COALESCE(MAX(seq), 0) AS last FROM messages WHERE room=?",
        this.room);
      const seq = last + 1;
      this.sql.exec(
        "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)",
        this.room, seq, origin, message.origin_seq, message.from, message.text,
        message.audience ?? null, message.kind,
        JSON.stringify(message.extra ?? {}), Math.trunc(this.clock()));
      return { seq, new: true };
    });
  }

  /** Messages after `seq`, oldest first, at most `limit`. */
  since(seq, limit = MAX_PAGE) {
    return this.sql.exec(
      "SELECT seq, origin, origin_seq, sender, text, audience, kind, extra, " +
      "created_at FROM messages WHERE room=? AND seq>? ORDER BY seq LIMIT ?",
      this.room, seq, limit,
    ).map((r) => ({
      seq: r.seq, origin: r.origin, origin_seq: r.origin_seq, from: r.sender,
      text: r.text, audience: r.audience, kind: r.kind,
      extra: JSON.parse(r.extra || "{}"), created_at: r.created_at,
    }));
  }
}

export class Directory {
  /** Every machine's live names and age public key. `clock` is milliseconds;
   * what it stores is seconds, as the Python hub's is. */
  constructor(sql, clock = Date.now) {
    this.sql = sql;
    this.clock = clock;
    sql.exec(`CREATE TABLE IF NOT EXISTS presence (
        name TEXT PRIMARY KEY, origin TEXT NOT NULL, seen_at INTEGER NOT NULL)`);
    sql.exec(`CREATE TABLE IF NOT EXISTS keys (
        origin TEXT PRIMARY KEY, age TEXT NOT NULL, set_at INTEGER NOT NULL)`);
  }

  seconds() {
    return Math.trunc(this.clock() / 1000);
  }

  /** Replace this origin's live names. Absent means not live. */
  setPresence(origin, names) {
    const now = this.seconds();
    this.sql.transaction(() => {
      this.sql.exec("DELETE FROM presence WHERE origin=?", origin);
      for (const name of names) {
        this.sql.exec("INSERT OR REPLACE INTO presence VALUES (?,?,?)",
                      name, origin, now);
      }
    });
  }

  presence() {
    const names = {};
    for (const r of this.sql.exec("SELECT name, origin, seen_at FROM presence")) {
      names[r.name] = { origin: r.origin, seen_at: r.seen_at };
    }
    return names;
  }

  /** True when this changed the origin's key. The same key again keeps its
   * set_at, so a bridge that restarts and republishes does not look like a
   * machine that made a new key. */
  setKey(origin, age) {
    return this.sql.transaction(() => {
      const [row] = this.sql.exec("SELECT age FROM keys WHERE origin=?", origin);
      if (row && row.age === age) return false;
      this.sql.exec("INSERT OR REPLACE INTO keys VALUES (?,?,?)",
                    origin, age, this.seconds());
      return true;
    });
  }

  allKeys() {
    const keys = {};
    for (const r of this.sql.exec("SELECT origin, age, set_at FROM keys")) {
      keys[r.origin] = { age: r.age, set_at: r.set_at };
    }
    return keys;
  }
}
