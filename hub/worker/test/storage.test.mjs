// What only a hand-moved clock and direct storage access can show. What any
// client sees over HTTP is in test/hub_cases.py at the repo root, run against
// this Worker under Miniflare by test/test_hub_parity.py.

import { test } from "node:test";
import assert from "node:assert/strict";
import { Directory, MessageLog } from "../src/storage.js";
import { handClock, memorySql } from "./sqlite.mjs";

const KEY_A = "age1" + "q".repeat(58);
const KEY_B = "age1" + "p".repeat(58);

const say = (origin_seq, text = "hi") =>
  ({ from: "jonah.acme", text, kind: "say", origin_seq });

test("a retry returns the first seq and stores nothing new", () => {
  const log = new MessageLog(memorySql(), "r", handClock());
  assert.deepEqual(log.append("jonah", say(7)), { seq: 1, new: true });
  assert.deepEqual(log.append("jonah", say(7, "changed")), { seq: 1, new: false });
  assert.deepEqual(log.since(0).map((m) => m.text), ["hi"]);
});

test("seq is per room and gap-free, and two rooms share one table", () => {
  const sql = memorySql();
  const a = new MessageLog(sql, "a"), b = new MessageLog(sql, "b");
  a.append("jonah", say(1));
  a.append("jonah", say(2));
  assert.equal(b.append("jonah", say(1)).seq, 1);
  assert.equal(a.append("bob", say(1)).seq, 3);
  assert.deepEqual(a.since(1).map((m) => m.seq), [2, 3]);
  assert.deepEqual(a.since(0, 2).map((m) => m.seq), [1, 2]);
});

test("created_at is the clock's milliseconds; presence and keys are seconds", () => {
  const clock = handClock(1_234_567);
  const log = new MessageLog(memorySql(), "r", clock);
  log.append("jonah", say(1));
  assert.equal(log.since(0)[0].created_at, 1_234_567);
  const dir = new Directory(memorySql(), clock);
  dir.setPresence("jonah", ["jonah.acme"]);
  dir.setKey("jonah", KEY_A);
  assert.equal(dir.presence()["jonah.acme"].seen_at, 1234);
  assert.equal(dir.allKeys().jonah.set_at, 1234);
});

test("the SAME key again is unchanged and keeps its set_at", () => {
  const clock = handClock(1_000_000);
  const dir = new Directory(memorySql(), clock);
  assert.equal(dir.setKey("jonah", KEY_A), true);
  clock.now = 5_000_000;
  assert.equal(dir.setKey("jonah", KEY_A), false);
  assert.deepEqual(dir.allKeys(), { jonah: { age: KEY_A, set_at: 1000 } });
});

test("a NEW key replaces the old one and moves set_at", () => {
  const clock = handClock(1_000_000);
  const dir = new Directory(memorySql(), clock);
  dir.setKey("jonah", KEY_A);
  clock.now = 5_000_000;
  assert.equal(dir.setKey("jonah", KEY_B), true);
  assert.deepEqual(dir.allKeys(), { jonah: { age: KEY_B, set_at: 5000 } });
});

test("presence replaces one origin's names and leaves the others", () => {
  const dir = new Directory(memorySql(), handClock());
  dir.setPresence("jonah", ["jonah.a", "jonah.b"]);
  dir.setPresence("bob", ["bob.x"]);
  dir.setPresence("jonah", ["jonah.b"]);
  assert.deepEqual(Object.keys(dir.presence()).sort(), ["bob.x", "jonah.b"]);
});

test("a failed transaction leaves nothing behind", () => {
  const sql = memorySql();
  const log = new MessageLog(sql, "r");
  assert.throws(() => sql.transaction(() => {
    log.append("jonah", say(1));
    throw new Error("abort");
  }));
  assert.deepEqual(log.since(0), []);
});
