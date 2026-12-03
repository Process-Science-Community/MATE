/**
 * The pg store through a Postgres outage (docs/k8s/ha/05-web.md §3.5, step W1).
 *
 * A TCP proxy sits between the store's pool and Postgres; `cut()` drops every
 * connection and resets new ones, as a Patroni failover does to the pool. No user
 * may be logged out by it: reads fall back to the stale-read cache or report
 * "unavailable" within the read budget, writes wait in the pending buffer.
 */
import type { JWT } from "next-auth/jwt";
import { afterAll, afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";
import { parseKeyRing, sidHash } from "./crypto";
import { StoreUnavailableError } from "./errors";
import { PgSessionStore } from "./pg-store";
import { CuttableProxy, type TestDatabase, cloneDatabase, randomSid, testKeys } from "./testing/pg";

const DAY = 24 * 60 * 60;
const BUDGET_MS = 1500;
const KEYS = parseKeyRing(testKeys());
let db: TestDatabase;
let proxy: CuttableProxy;
let store: PgSessionStore; // the replica behind the proxy
let direct: PgSessionStore; // another replica, still connected

function token(sid: string, accessToken = "AT-1"): JWT {
  return { sub: "kc-user-1", sid, accessToken, refreshToken: `RT-of-${accessToken}` };
}

async function row(sid: string) {
  const rows = await db.sql<{ version: string; expires_at: Date }[]>`
    SELECT version, expires_at FROM web_sessions WHERE sid_hash = ${sidHash(sid)}`;
  return rows[0] ?? null;
}

/** Wait for the store's own flusher (1 s ± 0.5 s ticks) to empty the buffer once the
 *  pool has reconnected (driver backoff capped at ~2 s). The bound is the recovery
 *  time the store promises after an outage ends, not a retry of a flaky check. */
const RECOVERY_MS = 10_000;
async function flushed(): Promise<void> {
  await vi.waitFor(() => expect(store.pending.size).toBe(0), { timeout: RECOVERY_MS, interval: 50 });
}

beforeAll(async () => {
  db = await cloneDatabase();
});
beforeEach(async () => {
  const started = await CuttableProxy.start(db.url);
  proxy = started.proxy;
  store = new PgSessionStore({ url: started.url, keys: KEYS, readBudgetMs: BUDGET_MS });
  direct = new PgSessionStore({ url: db.url, keys: KEYS });
});
afterEach(async () => {
  proxy.restore();
  await Promise.all([store.close(2000), direct.close(1000)]);
  await proxy.close();
});
afterAll(async () => {
  await db.dispose();
});

test("a session this replica served recently is still served while Postgres is unreachable", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), DAY);
  expect((await store.read(sid))?.token).toEqual(token(sid)); // fills the stale-read cache

  proxy.cut();
  const during = await store.read(sid);
  expect(during?.token).toEqual(token(sid));
});

test("with no cached copy the read reports 'unavailable' within the read budget", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), DAY);
  proxy.cut();

  const t0 = Date.now();
  const err = await store.read(sid).catch((e: unknown) => e);
  const elapsed = Date.now() - t0;
  expect(err).toBeInstanceOf(StoreUnavailableError); // auth unknown, never "logged out"
  expect(elapsed).toBeLessThanOrEqual(BUDGET_MS + 100);

  proxy.restore();
  expect((await store.read(sid))?.token).toEqual(token(sid));
});

test("a buffered touch is flushed after reconnect", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), 60);
  proxy.cut();
  await store.touch(sid, DAY); // never throws
  expect(store.pending.size).toBe(1);
  expect((await row(sid))!.expires_at.getTime()).toBeLessThan(Date.now() + 120_000);

  proxy.restore();
  await flushed();
  expect((await row(sid))!.expires_at.getTime()).toBeGreaterThan(Date.now() + (DAY - 120) * 1000);
});

test("a buffered touch does not revive a session that expired before the flush", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), 60);
  proxy.cut();
  await store.touch(sid, DAY);
  expect(store.pending.size).toBe(1);
  await db.sql`UPDATE web_sessions SET expires_at = now() - interval '1 second' WHERE sid_hash = ${sidHash(sid)}`;

  proxy.restore();
  await flushed();
  expect((await row(sid))!.expires_at.getTime()).toBeLessThan(Date.now());
});

test("a buffered delete is flushed after reconnect, and this replica sees it at once", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), DAY);
  expect(await store.read(sid)).not.toBeNull();
  proxy.cut();
  await store.delete(sid); // logout during the outage
  expect(await store.read(sid)).toBeNull(); // not served from the stale cache

  proxy.restore();
  await flushed();
  expect(await row(sid)).toBeNull();
});

test("a buffered token replace is read back at once and flushed with CAS after reconnect", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), DAY);
  const seen = await store.read(sid);
  proxy.cut();
  // Degraded refresh: Keycloak rotated, the row could not be written.
  store.bufferReplace(sid, token(sid, "AT-2"), seen!.version, DAY);
  expect((await store.read(sid))?.token.accessToken).toBe("AT-2");

  proxy.restore();
  await flushed();
  const after = await direct.read(sid);
  expect(after?.token.accessToken).toBe("AT-2");
  expect(after?.version).toBe(2);
});

test("a buffered delete wins over a buffered touch", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), 60);
  proxy.cut();
  await store.touch(sid, DAY);
  await store.delete(sid);
  await store.touch(sid, DAY); // after the logout: must not bring the session back

  proxy.restore();
  await flushed();
  expect(await row(sid)).toBeNull();
});

test("a connection reset while the pool is still connecting is no unhandled rejection", async () => {
  // A failover that resets a connection during its connect-time setup (postgres.js'
  // pg_type lookup when fetch_types is on). In the web server process an unhandled
  // rejection is a crash.
  const sid = randomSid();
  await direct.create(sid, token(sid), DAY);
  const unhandled: unknown[] = [];
  const onUnhandled = (reason: unknown) => unhandled.push(reason);
  process.on("unhandledRejection", onUnhandled);
  try {
    proxy.resetOn("pg_catalog.pg_type");
    expect((await store.read(sid))?.token).toEqual(token(sid)); // first read opens the pool
    // Let a rejection from the reset connection surface (it fires on a later turn).
    await new Promise<void>((r) => setImmediate(r));
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
  expect(unhandled).toEqual([]);
});

test("a refresh whose commit fails hands back the new token instead of losing it", async () => {
  const sid = randomSid();
  await direct.create(sid, token(sid), DAY);
  const err = await store
    .withRefreshLock(sid, async (cur, commit) => {
      proxy.cut(); // failover between the Keycloak answer and the row write
      await commit(token(sid, "AT-rotated"));
      return cur;
    })
    .catch((e: unknown) => e);
  expect(err).toMatchObject({ name: "RefreshCommitError", baseVersion: 1 });
  expect((err as { next: JWT }).next.accessToken).toBe("AT-rotated");
  expect((await row(sid))!.version).toBe("1");
});
