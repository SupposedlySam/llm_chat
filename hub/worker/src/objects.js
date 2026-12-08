// The two Durable Objects: one per room for its log, and one for the
// directory (presence and keys). Each is a thin adapter from Durable Object
// storage to the SQL port in storage.js, exposed over Workers RPC.

import { DurableObject } from "cloudflare:workers";
import { Directory, MessageLog } from "./storage.js";

/** The SQL port over a SQLite-backed Durable Object's storage. */
export function durableSql(storage) {
  return {
    exec: (query, ...bindings) => storage.sql.exec(query, ...bindings).toArray(),
    transaction: (fn) => storage.transactionSync(fn),
  };
}

/** One room. Addressed by `idFromName(room)`, so a room is exactly one
 * object, and its calls run one at a time: that is the seq's lock. */
export class RoomLog extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.log = null;
  }

  logFor(room) {
    this.log ??= new MessageLog(durableSql(this.ctx.storage), room);
    return this.log;
  }

  append(room, origin, message) {
    return this.logFor(room).append(origin, message);
  }

  since(room, seq, limit) {
    return this.logFor(room).since(seq, limit);
  }
}

/** Presence and keys: small, and read whole, so one object holds both. */
export class HubDirectory extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.directory = new Directory(durableSql(ctx.storage));
  }

  setPresence(origin, names) {
    return this.directory.setPresence(origin, names);
  }

  presence() {
    return this.directory.presence();
  }

  setKey(origin, age) {
    return this.directory.setKey(origin, age);
  }

  allKeys() {
    return this.directory.allKeys();
  }
}
