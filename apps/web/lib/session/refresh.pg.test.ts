/**
 * Cross-replica token refresh (docs/k8s/ha/05-web.md §3.6, step W2) against real
 * Postgres and a fake Keycloak whose refresh tokens are single-use. Two
 * PgSessionStore instances (two pools) with their own RefreshCoordinator are two
 * web replicas.
 */
import type { JWT } from "next-auth/jwt";
import { afterAll, afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";
import { parseKeyRing } from "./crypto";
import { PgSessionStore } from "./pg-store";
import { RefreshCoordinator } from "./refresh";
import { FakeKeycloak } from "./testing/fake-keycloak";
import { CuttableProxy, type TestDatabase, cloneDatabase, randomSid, testKeys } from "./testing/pg";

const DAY = 24 * 60 * 60;
const KEYS = parseKeyRing(testKeys());
let db: TestDatabase;
let kc: FakeKeycloak;
const closers: Array<() => Promise<void>> = [];

interface Replica {
  store: PgSessionStore;
  coordinator: RefreshCoordinator;
}

// Short server-side lock bound for the refresh-deadline tests (deadline = read budget
// 1.5 s + this + the Keycloak timeout + 2 s slack).
const LOCK_TIMEOUT_MS = 1000;

function replica(url = db.url, timeoutMs = 2000, refreshLockTimeoutMs?: number): Replica {
  const store = new PgSessionStore({
    url,
    keys: KEYS,
    poolMax: 3,
    keycloakTimeoutMs: timeoutMs,
    refreshLockTimeoutMs,
  });
  closers.push(() => store.close(2000));
  const coordinator = new RefreshCoordinator({
    store,
    keycloak: { tokenUrl: kc.tokenUrl, clientId: "web", clientSecret: "s", timeoutMs },
    ttlSeconds: DAY,
  });
  return { store, coordinator };
}

async function proxiedReplica(timeoutMs?: number): Promise<Replica & { proxy: CuttableProxy }> {
  const { proxy, url } = await CuttableProxy.start(db.url);
  closers.push(async () => {
    proxy.restore();
  });
  const r = replica(url, timeoutMs, LOCK_TIMEOUT_MS);
  closers.push(() => proxy.close());
  return { ...r, proxy };
}

/** A signed-in session whose access token has expired: the next read refreshes it. */
async function expiredSession(): Promise<JWT> {
  const sid = randomSid();
  const token: JWT = {
    sub: "kc-user-1",
    sid,
    accessToken: "AT-0",
    refreshToken: kc.issueRefreshToken(),
    expiresAt: Math.floor(Date.now() / 1000) - 10,
  };
  const seed = new PgSessionStore({ url: db.url, keys: KEYS, poolMax: 1 });
  await seed.create(sid, token, DAY);
  await seed.close(1000);
  return token;
}

async function stored(sid: string): Promise<{ token: JWT; version: number } | null> {
  const reader = new PgSessionStore({ url: db.url, keys: KEYS, poolMax: 1 });
  try {
    return await reader.read(sid);
  } finally {
    await reader.close(1000);
  }
}

beforeAll(async () => {
  db = await cloneDatabase();
});
beforeEach(async () => {
  kc = await FakeKeycloak.start();
});
afterEach(async () => {
  for (const close of closers.splice(0).reverse()) await close();
  await kc.close();
});
afterAll(async () => {
  await db.dispose();
});

test("two replicas refreshing one session at once redeem its refresh token once and share the result", async () => {
  const seen = await expiredSession();
  const a = replica();
  const b = replica();
  let fromB: Promise<JWT> | null = null;
  kc.onGrant = async () => {
    kc.onGrant = null;
    // Replica A holds the row lock and is talking to Keycloak. Replica B starts now
    // with the same (stale) token; it must queue on the row lock, not call Keycloak.
    fromB = b.coordinator.refresh(seen);
    await vi.waitFor(
      async () => {
        const waiting = await db.sql<{ n: number }[]>`
          SELECT count(*)::int AS n FROM pg_stat_activity
           WHERE datname = current_database() AND wait_event_type = 'Lock'`;
        expect(waiting[0].n).toBe(1);
      },
      { timeout: 5000, interval: 20 },
    );
  };

  const fromA = await a.coordinator.refresh(seen);
  const tokenB = await fromB!;

  expect(kc.calls).toEqual([seen.refreshToken]);
  expect(fromA.accessToken).toBe("AT-1");
  expect(tokenB.accessToken).toBe("AT-1");
  expect(tokenB.refreshToken).toBe(fromA.refreshToken);
  expect(fromA.error).toBeUndefined();
  expect(tokenB.error).toBeUndefined();
  const row = await stored(seen.sid!);
  expect(row?.token.accessToken).toBe("AT-1");
  expect(row?.version).toBe(2);
});

test("a Keycloak 503 or timeout keeps the session: no RefreshAccessTokenError, nothing written", async () => {
  const seen = await expiredSession();
  kc.mode = "unavailable";
  const a = replica(db.url, 300);
  const afterOutage = await a.coordinator.refresh(seen);
  expect(afterOutage.error).toBeUndefined();
  expect(afterOutage.accessToken).toBe("AT-0");
  // The same replica does not hammer Keycloak: the next read within the backoff
  // window keeps the token without another grant.
  await a.coordinator.refresh(seen);
  expect(kc.calls).toHaveLength(1);

  kc.mode = "hang";
  const b = replica(db.url, 300); // its own backoff state
  const t0 = Date.now();
  const afterTimeout = await b.coordinator.refresh(seen);
  expect(Date.now() - t0).toBeLessThan(2000);
  expect(afterTimeout.error).toBeUndefined();
  expect(afterTimeout.accessToken).toBe("AT-0");

  const row = await stored(seen.sid!);
  expect(row?.version).toBe(1);
  expect(row?.token.error).toBeUndefined();
});

test("invalid_grant is recorded only when no other replica refreshed the session meanwhile", async () => {
  // Rejected and not refreshed elsewhere: the session is dead, and says so for everyone.
  const dead = await expiredSession();
  kc.mode = "reject";
  const a = replica();
  expect((await a.coordinator.refresh(dead)).error).toBe("RefreshAccessTokenError");
  expect((await stored(dead.sid!))?.token.error).toBe("RefreshAccessTokenError");

  // Refreshed by replica B first: replica A still holds the old (now redeemed)
  // refresh token in `seen`, which Keycloak would reject. A must adopt B's token.
  kc.mode = "ok";
  const seen = await expiredSession();
  const b = replica();
  const fromB = await b.coordinator.refresh(seen);
  const fromA = await a.coordinator.refresh(seen);
  expect(fromA.error).toBeUndefined();
  expect(fromA.accessToken).toBe(fromB.accessToken);
  expect(kc.calls.filter((rt) => rt === seen.refreshToken)).toHaveLength(1);
  expect((await stored(seen.sid!))?.token.error).toBeUndefined();
});

test("a refresh redeems the row's refresh token, not the older copy the request decoded", async () => {
  // The row moved on (another replica rotated the refresh token) but its access
  // token has expired again; this request still carries the redeemed one.
  const current = await expiredSession();
  const seen: JWT = { ...current, refreshToken: "RT-redeemed-long-ago" };
  const a = replica();

  const next = await a.coordinator.refresh(seen);
  expect(next.error).toBeUndefined();
  expect(kc.calls).toEqual([current.refreshToken]);
});

test("a database cut after Keycloak answered buffers the new token and never asks Keycloak again", async () => {
  const seen = await expiredSession();
  const a = await proxiedReplica();
  expect(await a.store.read(seen.sid!)).not.toBeNull(); // this replica served it (decode)
  kc.onGrant = () => a.proxy.cut(); // failover between Keycloak's answer and the row write

  const next = await a.coordinator.refresh(seen);
  expect(next.accessToken).toBe("AT-1");
  expect(next.error).toBeUndefined();
  expect(kc.calls).toHaveLength(1);
  expect(a.store.pending.size).toBe(1);
  expect((await a.store.read(seen.sid!))?.token.accessToken).toBe("AT-1"); // read-your-writes

  a.proxy.restore();
  await vi.waitFor(() => expect(a.store.pending.size).toBe(0), { timeout: 10_000, interval: 50 });
  const row = await stored(seen.sid!);
  expect(row?.token.accessToken).toBe("AT-1");
  expect(row?.token.refreshToken).toBe(next.refreshToken);
  expect(row?.version).toBe(2);
  expect(kc.calls).toHaveLength(1);
});

test("with the database already down, a session this replica served refreshes from its stale copy", async () => {
  const seen = await expiredSession();
  const a = await proxiedReplica();
  expect(await a.store.read(seen.sid!)).not.toBeNull();
  a.proxy.cut();

  const next = await a.coordinator.refresh(seen);
  expect(next.accessToken).toBe("AT-1");
  expect(kc.calls).toEqual([seen.refreshToken]);

  a.proxy.restore();
  await vi.waitFor(() => expect(a.store.pending.size).toBe(0), { timeout: 10_000, interval: 50 });
  const row = await stored(seen.sid!);
  expect(row?.token.accessToken).toBe("AT-1");
  expect(row?.version).toBe(2);
});

// A primary that vanishes without a RST: the store's socket stays open and nothing
// answers, so no server-side timeout can fire. The refresh must still settle by its
// client-side deadline. (A wider margin than the deadline itself: this host is loaded.)
const DEADLINE_MARGIN_MS = 3000;

test("a refresh whose row lock never answers gives up by its deadline, as 'unavailable'", { timeout: 30_000 }, async () => {
  const seen = await expiredSession();
  const a = await proxiedReplica(1000);
  expect(await a.store.read(seen.sid!)).not.toBeNull();
  a.proxy.blackholeOn("FOR UPDATE"); // BEGIN went through; the SELECT ... FOR UPDATE vanishes

  const fn = vi.fn(async () => "refreshed");
  const t0 = Date.now();
  const err = await a.store.withRefreshLock(seen.sid!, fn).catch((e: unknown) => e);
  const elapsed = Date.now() - t0;
  expect(err).toMatchObject({ name: "StoreUnavailableError", code: "SESSION_STORE_UNAVAILABLE" });
  expect(elapsed).toBeLessThan(a.store.refreshDeadlineMs + DEADLINE_MARGIN_MS);
  expect(fn).not.toHaveBeenCalled();
  expect(kc.calls).toEqual([]);
});

test("a refresh whose commit never answers hands the new token back by its deadline and buffers it", { timeout: 30_000 }, async () => {
  const seen = await expiredSession();
  const a = await proxiedReplica(1000);
  expect(await a.store.read(seen.sid!)).not.toBeNull();
  a.proxy.blackholeOn("UPDATE web_sessions"); // Keycloak answered; the row write vanishes

  const t0 = Date.now();
  const next = await a.coordinator.refresh(seen);
  expect(Date.now() - t0).toBeLessThan(a.store.refreshDeadlineMs + DEADLINE_MARGIN_MS);
  expect(next.accessToken).toBe("AT-1");
  expect(kc.calls).toEqual([seen.refreshToken]); // redeemed once, never again
  expect(a.store.pending.size).toBe(1);

  a.proxy.restore(); // the new primary: the stuck transaction's lock goes with its backend
  await vi.waitFor(() => expect(a.store.pending.size).toBe(0), { timeout: 10_000, interval: 50 });
  const row = await stored(seen.sid!);
  expect(row?.token.accessToken).toBe("AT-1");
  expect(row?.token.refreshToken).toBe(next.refreshToken);
  expect(kc.calls).toHaveLength(1);
});

test("a connection lost while Keycloak is answering: the grant is buffered, the refresh token redeemed once", async () => {
  const seen = await expiredSession();
  const a = await proxiedReplica();
  expect(await a.store.read(seen.sid!)).not.toBeNull();
  // Hold Keycloak's answer until the store has seen its connection close, so the
  // transaction fails while the grant is still pending.
  let noticed!: () => void;
  const closed = new Promise<void>((r) => (noticed = r));
  a.store.sql.options.onclose = () => noticed();
  kc.onGrant = async () => {
    kc.onGrant = null;
    a.proxy.cut();
    await closed;
  };

  const next = await a.coordinator.refresh(seen);
  expect(kc.calls).toEqual([seen.refreshToken]);
  expect(next.accessToken).toBe("AT-1");
  expect(next.error).toBeUndefined();
  expect(a.store.pending.size).toBe(1);

  a.proxy.restore();
  await vi.waitFor(() => expect(a.store.pending.size).toBe(0), { timeout: 10_000, interval: 50 });
  const row = await stored(seen.sid!);
  expect(row?.token.accessToken).toBe("AT-1");
  expect(row?.token.refreshToken).toBe(next.refreshToken);
});
