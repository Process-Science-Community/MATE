/**
 * Supersede and capacity rules of the pending-write buffer (05-web.md §3.4). The
 * failover pg tests cannot see these: postgres.js still sends a query whose
 * caller gave up once the connection is back, so a superseded DELETE lands anyway.
 */
import { expect, test } from "vitest";
import { type PendingOp, PendingBuffer } from "./pending";

function buffer(maxEntries = 10) {
  const applied: [string, PendingOp][] = [];
  const b = new PendingBuffer({
    execute: async (key, op) => {
      applied.push([key, op]);
      return "done";
    },
    maxAgeMs: 60_000,
    maxEntries,
    intervalMs: 3_600_000, // flushed by hand below
  });
  return { b, applied };
}

test("after a logout no later touch or token write brings the session back", async () => {
  const { b, applied } = buffer();
  b.touch("s", Date.now() + 1000);
  b.delete("s");
  b.touch("s", Date.now() + 2000);
  b.replace("s", { sub: "u" }, 1, 60);
  await b.flush();
  expect(applied).toEqual([["s", { kind: "delete" }]]);
});

test("a token write is not downgraded to a touch (the rotated token would be lost)", async () => {
  const { b, applied } = buffer();
  b.replace("s", { sub: "u", accessToken: "AT-2" }, 1, 60);
  b.touch("s", Date.now() + 1000);
  await b.flush();
  expect(applied.map(([, op]) => op.kind)).toEqual(["replace"]);
});

test("at capacity a touch is evicted before a logout or token write", async () => {
  const { b, applied } = buffer(2);
  b.delete("a");
  b.touch("t", Date.now() + 1000);
  b.replace("r", { sub: "u" }, 1, 60);
  await b.flush();
  expect(applied.map(([k, op]) => `${k}:${op.kind}`)).toEqual(["a:delete", "r:replace"]);
});
