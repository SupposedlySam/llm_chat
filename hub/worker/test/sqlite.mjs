// The SQL port of src/storage.js, over node:sqlite, so the storage logic runs
// in plain Node. Production's adapter is durableSql in src/objects.js; the two
// share nothing but the port's two calls.

import { DatabaseSync } from "node:sqlite";

export function memorySql() {
  const db = new DatabaseSync(":memory:");
  return {
    exec(query, ...bindings) {
      return db.prepare(query).all(...bindings);
    },
    transaction(fn) {
      db.exec("BEGIN");
      try {
        const result = fn();
        db.exec("COMMIT");
        return result;
      } catch (error) {
        db.exec("ROLLBACK");
        throw error;
      }
    },
  };
}

/** A clock a test moves by hand: milliseconds, like Date.now. */
export function handClock(ms = 1_000_000) {
  const clock = () => clock.now;
  clock.now = ms;
  return clock;
}
