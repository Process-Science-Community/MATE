/**
 * ServerStateSync's binding of the per-user stores to the signed-in account
 * (docs/k8s/ha/05-web.md §3.5, step W2). During a database failover the session
 * read answers 503, which next-auth's client reports as "unauthenticated" until
 * its next poll; the same account coming back must not re-hydrate the stores
 * from the server over the edits made in between.
 */
import { expect, test } from "vitest";
import { NO_SYNC_IDENTITY, type SyncIdentity, nextSyncIdentity } from "./server-persist";

type Status = "authenticated" | "loading" | "unauthenticated";

/** Feed a sequence of useSession() states; collect each identity change (each change
 *  re-runs the hydrate effect, keyed on enabled + userKey). */
function run(states: Array<[Status, string | null]>): SyncIdentity[] {
  let cur = NO_SYNC_IDENTITY;
  const changes: SyncIdentity[] = [];
  for (const [status, key] of states) {
    const next = nextSyncIdentity(cur, status, key);
    if (next !== cur) changes.push(next);
    cur = next;
  }
  return changes;
}

test("a transient unauthenticated between two reads of the same account does not re-hydrate", () => {
  expect(
    run([
      ["loading", null],
      ["authenticated", "ada@example.org"],
      ["unauthenticated", null], // 503 from /api/auth/session during a failover
      ["authenticated", "ada@example.org"],
    ]),
  ).toEqual([{ enabled: true, userKey: "ada@example.org" }]);
});

test("a different account re-hydrates", () => {
  expect(
    run([
      ["authenticated", "ada@example.org"],
      ["unauthenticated", null],
      ["authenticated", "bob@example.org"],
    ]),
  ).toEqual([
    { enabled: true, userKey: "ada@example.org" },
    { enabled: true, userKey: "bob@example.org" },
  ]);
});

test("nothing syncs before the first signed-in read", () => {
  expect(run([["loading", null], ["unauthenticated", null]])).toEqual([]);
});
