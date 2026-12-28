import assert from "node:assert/strict";
import test from "node:test";
import { onRocks } from "../src/log.ts";

test("filtering preserves the original log and order", () => {
  const rock = { name: "Limpet", habitat: "rock" };
  const other = { name: "Barnacle", habitat: "rock" };
  const entries = Object.freeze([rock, { name: "Sand dollar", habitat: "sand" }, other]);
  assert.deepEqual(onRocks(entries), [rock, other]);
  assert.equal(entries.length, 3);
});

test("a new log can be filtered", () => assert.deepEqual(onRocks([]), []));
