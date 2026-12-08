import { test } from "node:test";
import assert from "node:assert/strict";
import { ConfigError, configFromEnv } from "../src/config.js";

const GOOD = {
  HUB_AUTH: "access", CF_TEAM_DOMAIN: "team.example.com", CF_ACCESS_AUD: "AUD1",
  HUB_NAMESPACES: JSON.stringify({ "abc.access": "jonah", "def.access": "bob" }),
};

test("a good config: namespaces as a Map, no room list means any room", () => {
  const config = configFromEnv(GOOD);
  assert.deepEqual([...config.namespaces], [["abc.access", "jonah"], ["def.access", "bob"]]);
  assert.equal(config.rooms, null);
  assert.equal(config.teamDomain, "team.example.com");
  assert.equal(config.audience, "AUD1");
});

test("HUB_ROOMS is a comma list, as the Python hub reads it", () => {
  assert.deepEqual([...configFromEnv({ ...GOOD, HUB_ROOMS: "acme-desk,,ops" }).rooms],
                   ["acme-desk", "ops"]);
  assert.equal(configFromEnv({ ...GOOD, HUB_ROOMS: "" }).rooms, null);
});

test("dev-insecure is refused by name, and any other mode too", () => {
  assert.throws(() => configFromEnv({ ...GOOD, HUB_AUTH: "dev-insecure" }),
                (e) => e instanceof ConfigError && /not available on Workers/.test(e.message));
  for (const mode of [undefined, "", "none", "ACCESS"]) {
    assert.throws(() => configFromEnv({ ...GOOD, HUB_AUTH: mode }), ConfigError, String(mode));
  }
});

test("a bad namespace map is refused", () => {
  for (const value of [undefined, "", "{}", "[]", "null", "not json", '"x"',
                       '{"a": "bad.ns"}', '{"a": 7}', '{"a": ""}',
                       JSON.stringify({ a: "ok", b: "x".repeat(25) })]) {
    assert.throws(() => configFromEnv({ ...GOOD, HUB_NAMESPACES: value }), ConfigError,
                  String(value));
  }
});

test("the team domain and the audience are required", () => {
  for (const name of ["CF_TEAM_DOMAIN", "CF_ACCESS_AUD"]) {
    assert.throws(() => configFromEnv({ ...GOOD, [name]: "" }), new RegExp(name));
  }
});
