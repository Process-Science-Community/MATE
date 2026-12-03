/**
 * The Auth.js HTTP surface on the pg session store through a Postgres outage
 * (docs/k8s/ha/05-web.md §3.5 mechanisms 3-4, step W2). Real auth.ts, real
 * route handlers, real store; a TCP proxy between the store's pool and Postgres
 * is cut to play the failover. Only the request objects are made up.
 */
import type { JWT } from "next-auth/jwt";
import { NextRequest } from "next/server";
import { afterAll, beforeAll, expect, test, vi } from "vitest";
import { parseKeyRing, sidHash } from "./crypto";
import { PgSessionStore } from "./pg-store";
import { CuttableProxy, type TestDatabase, cloneDatabase, randomSid, testKeys } from "./testing/pg";

const COOKIE = "authjs.session-token"; // AUTH_URL is http: no __Secure- prefix
const DAY = 24 * 60 * 60;
const KEYS = testKeys();
// The store's documented recovery after an outage ends (driver backoff capped at
// ~2 s, then one read budget): a bound on recovery, not a retry of a flaky check.
const RECOVERY_MS = 10_000;
// Each outage test spans a read budget, the outage and the recovery above.
const TEST_TIMEOUT_MS = 30_000;

let db: TestDatabase;
let proxy: CuttableProxy;
let direct: PgSessionStore; // another replica, never cut
let route: typeof import("@/app/api/auth/[...nextauth]/route");
let logout: typeof import("@/app/logout/route");

beforeAll(async () => {
  db = await cloneDatabase();
  const started = await CuttableProxy.start(db.url);
  proxy = started.proxy;
  Object.assign(process.env, {
    SESSION_STORE: "pg",
    WEB_SESSION_DATABASE_URL: started.url,
    SESSION_ENCRYPTION_KEYS: KEYS,
    AUTH_SECRET: "session-route-test-secret",
    AUTH_URL: "http://localhost:3000",
  });
  route = await import("@/app/api/auth/[...nextauth]/route");
  logout = await import("@/app/logout/route");
  direct = new PgSessionStore({ url: db.url, keys: parseKeyRing(KEYS) });
});
afterAll(async () => {
  proxy.restore();
  const { getSessionStore } = await import("@/lib/session");
  await getSessionStore()?.close(2000);
  await direct.close(1000);
  await proxy.close();
  await db.dispose();
});

async function signedIn(): Promise<string> {
  const sid = randomSid();
  const token: JWT = {
    sid,
    sub: "kc-user-1",
    name: "Ada",
    email: "ada@example.org",
    provider: "keycloak",
    accessToken: "AT-1",
    refreshToken: "RT-1",
    expiresAt: Math.floor(Date.now() / 1000) + 900,
  };
  await direct.create(sid, token, DAY);
  return sid;
}

function request(path: string, sid: string): NextRequest {
  return new NextRequest(`http://localhost:3000${path}`, { headers: { cookie: `${COOKIE}=${sid}` } });
}

function sessionCookies(res: Response): string[] {
  return res.headers.getSetCookie().filter((c) => c.startsWith(`${COOKIE}=`));
}

test("/api/auth/session answers 503 without touching the cookie while the store is down, then the same cookie works", { timeout: TEST_TIMEOUT_MS }, async () => {
  const sid = await signedIn(); // never read by this replica: no stale copy to fall back on
  proxy.cut();
  try {
    const down = await route.GET(request("/api/auth/session", sid));
    expect(down.status).toBe(503);
    expect(down.headers.get("retry-after")).toBe("2");
    expect(down.headers.get("cache-control")).toBe("no-store");
    expect(down.headers.getSetCookie()).toEqual([]);
    expect(await down.json()).toEqual({ error: "session_store_unavailable" });
  } finally {
    proxy.restore();
  }

  let back: Response | undefined;
  await vi.waitFor(
    async () => {
      const res = await route.GET(request("/api/auth/session", sid));
      // Never a logout on the way back: either still 503, or the session.
      expect(sessionCookies(res).every((c) => c.startsWith(`${COOKIE}=${sid};`))).toBe(true);
      expect(res.status).toBe(200);
      back = res;
    },
    { timeout: RECOVERY_MS, interval: 100 },
  );
  const body = (await back!.json()) as { user?: { email?: string }; accessToken?: string };
  expect(body.user?.email).toBe("ada@example.org");
  expect(body.accessToken).toBe("AT-1");
  expect(sessionCookies(back!)).toHaveLength(1); // re-issued with the same sid
});

test("an unknown session id still signs out: Auth.js clears the cookie", { timeout: TEST_TIMEOUT_MS }, async () => {
  const res = await route.GET(request("/api/auth/session", randomSid()));
  expect(res.status).toBe(200);
  expect(await res.json()).toBeNull();
  const [cleared] = sessionCookies(res);
  expect(cleared).toMatch(new RegExp(`^${COOKIE}=;`));
});

test("logout during an outage expires the cookies at once and deletes the session once the store is back", { timeout: TEST_TIMEOUT_MS }, async () => {
  const sid = await signedIn();
  proxy.cut();
  let res: Response;
  try {
    res = await logout.GET(request("/logout", sid));
  } finally {
    proxy.restore();
  }
  expect(res.status).toBe(303);
  expect(res.headers.get("location")).toBe("/login");
  const [expired] = sessionCookies(res);
  expect(expired).toMatch(/Max-Age=0/i);

  await vi.waitFor(
    async () => {
      const rows = await db.sql`SELECT 1 FROM web_sessions WHERE sid_hash = ${sidHash(sid)}`;
      expect(rows).toHaveLength(0);
    },
    { timeout: RECOVERY_MS, interval: 100 },
  );
});
