/**
 * Postgres session store against a real, migrated `web_sessions` table
 * (docs/k8s/ha/05-web.md §3.2-3.4, step W1). Two store instances = two replicas.
 */
import type { JWT } from "next-auth/jwt";
import { afterAll, afterEach, beforeAll, expect, test } from "vitest";
import { parseKeyRing, sidHash } from "./crypto";
import { SessionKeyUnavailableError } from "./errors";
import { PgSessionStore } from "./pg-store";
import { type TestDatabase, cloneDatabase, randomSid, testKeys } from "./testing/pg";

const DAY = 24 * 60 * 60;
let db: TestDatabase;
const stores: PgSessionStore[] = [];

function replica(keys = KEYS): PgSessionStore {
  const s = new PgSessionStore({ url: db.url, keys: parseKeyRing(keys), poolMax: 3 });
  stores.push(s);
  return s;
}
const KEYS = testKeys();

function token(sid: string, accessToken = "AT-1"): JWT {
  return { sub: "kc-user-1", sid, accessToken, refreshToken: `RT-of-${accessToken}` };
}

async function row(sid: string) {
  const rows = await db.sql<
    { token_ct: Buffer; version: string; expires_at: Date; user_sub: string | null }[]
  >`SELECT token_ct, version, expires_at, user_sub FROM web_sessions WHERE sid_hash = ${sidHash(sid)}`;
  return rows[0] ?? null;
}

beforeAll(async () => {
  db = await cloneDatabase();
});
afterEach(async () => {
  await Promise.all(stores.splice(0).map((s) => s.close(1000)));
});
afterAll(async () => {
  await db.dispose();
});

test("create stores only the sid hash and a sealed token; read returns it", async () => {
  const a = replica();
  const sid = randomSid();
  await a.create(sid, token(sid), DAY);

  const r = await row(sid);
  expect(r?.user_sub).toBe("kc-user-1");
  expect(r?.token_ct.toString("latin1")).not.toContain("AT-1");
  const raw = await db.sql`SELECT 1 FROM web_sessions WHERE sid_hash::text LIKE ${`%${sid}%`}`;
  expect(raw.length).toBe(0); // the raw sid is never stored

  const s = await replica().read(sid);
  expect(s?.token).toEqual(token(sid));
  expect(s?.version).toBe(1);
});

test("an expired row reads as null", async () => {
  const a = replica();
  const sid = randomSid();
  await a.create(sid, token(sid), DAY);
  await db.sql`UPDATE web_sessions SET expires_at = now() - interval '1 second' WHERE sid_hash = ${sidHash(sid)}`;
  expect(await a.read(sid)).toBeNull();
});

test("a logout on one replica is seen by another immediately (its cache is not used)", async () => {
  const a = replica();
  const b = replica();
  const sid = randomSid();
  await a.create(sid, token(sid), DAY);
  expect(await b.read(sid)).not.toBeNull(); // b now holds a stale-read copy
  await a.delete(sid);
  expect(await b.read(sid)).toBeNull();
});

test("touch extends the expiry, never changes token_ct, never revives an expired or deleted row", async () => {
  const a = replica();
  const sid = randomSid();
  await a.create(sid, token(sid), 60);
  const before = await row(sid);

  await replica().touch(sid, DAY);
  const after = await row(sid);
  expect(after!.expires_at.getTime()).toBeGreaterThan(Date.now() + (DAY - 120) * 1000);
  expect(after!.token_ct.equals(before!.token_ct)).toBe(true);
  expect(after!.version).toBe(before!.version);

  // Expired (but not yet swept): a touch must not log the user back in.
  await db.sql`UPDATE web_sessions SET expires_at = now() - interval '1 second' WHERE sid_hash = ${sidHash(sid)}`;
  await replica().touch(sid, DAY);
  expect((await row(sid))!.expires_at.getTime()).toBeLessThan(Date.now());

  await a.delete(sid);
  await replica().touch(sid, DAY);
  expect(await row(sid)).toBeNull();
});

test("a fresh session is not rewritten on every touch", async () => {
  const sid = randomSid();
  await replica().create(sid, token(sid), DAY);
  await db.sql`UPDATE web_sessions SET updated_at = '2000-01-01' WHERE sid_hash = ${sidHash(sid)}`;
  await replica().touch(sid, DAY); // expiry is within SESSION_TOUCH_INTERVAL_S of now+ttl
  expect((await db.sql`SELECT updated_at FROM web_sessions WHERE sid_hash = ${sidHash(sid)}`)[0].updated_at)
    .toEqual(new Date("2000-01-01T00:00:00Z"));
});

test("a buffered token write with a stale version loses to the newer refresh (CAS)", async () => {
  const a = replica();
  const b = replica();
  const sid = randomSid();
  await a.create(sid, token(sid), DAY);
  const seenByA = await a.read(sid);

  // b refreshes under the row lock: version 1 -> 2.
  await b.withRefreshLock(sid, async (cur, commit) => {
    expect(cur?.version).toBe(1);
    await commit(token(sid, "AT-from-b"));
  });
  // a refreshed in degraded mode earlier and buffered its token against version 1.
  a.bufferReplace(sid, token(sid, "AT-from-a"), seenByA!.version, DAY);
  await a.pending.flush();

  expect(a.pending.size).toBe(0);
  const now = await replica().read(sid);
  expect(now?.token.accessToken).toBe("AT-from-b");
  expect(now?.version).toBe(2);
});

test("touch on a row held by a refresh skips instead of blocking", async () => {
  const a = replica();
  const b = replica();
  const sid = randomSid();
  await a.create(sid, token(sid), 60);
  const before = await row(sid);

  let release!: () => void;
  const gate = new Promise<void>((r) => (release = r));
  let locked!: () => void;
  const holding = new Promise<void>((r) => (locked = r));
  const refresh = a.withRefreshLock(sid, async () => {
    locked();
    await gate; // the Keycloak call
  });
  await holding;

  // Without SKIP LOCKED this waits for lock_timeout, fails with 55P03 and is buffered.
  let touched = false;
  await b.touch(sid, DAY).then(() => (touched = true));
  expect(touched).toBe(true);
  expect(b.pending.size).toBe(0);
  release();
  await refresh;
  expect((await row(sid))!.expires_at).toEqual(before!.expires_at);
});

test("the sweep deletes only rows more than an hour past expiry", async () => {
  const a = replica();
  const [old, recent, live] = [randomSid(), randomSid(), randomSid()];
  for (const sid of [old, recent, live]) await a.create(sid, token(sid), DAY);
  await db.sql`UPDATE web_sessions SET expires_at = now() - interval '61 minutes' WHERE sid_hash = ${sidHash(old)}`;
  await db.sql`UPDATE web_sessions SET expires_at = now() - interval '59 minutes' WHERE sid_hash = ${sidHash(recent)}`;

  expect(await a.sweepExpired(1, 10)).toBe(1);
  expect(await row(old)).toBeNull();
  expect(await row(recent)).not.toBeNull();
  expect(await row(live)).not.toBeNull();
});

test("a row sealed with a key this replica lacks is 'key unavailable', not 'no session'", async () => {
  const sid = randomSid();
  await replica(`2:${Buffer.alloc(32, 7).toString("base64")}`).create(sid, token(sid), DAY);
  await expect(replica(KEYS).read(sid)).rejects.toBeInstanceOf(SessionKeyUnavailableError);
});

test("a schema bug surfaces as an error, never as 'no session'", async () => {
  const sid = randomSid();
  const a = replica();
  await a.create(sid, token(sid), DAY);
  await db.sql`ALTER TABLE web_sessions RENAME TO web_sessions_gone`;
  try {
    await expect(a.read(sid)).rejects.toMatchObject({ code: "42P01" });
  } finally {
    await db.sql`ALTER TABLE web_sessions_gone RENAME TO web_sessions`;
  }
});
