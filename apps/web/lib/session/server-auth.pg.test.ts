/**
 * Server callers of the session (docs/k8s/ha/05-web.md §3.5 mechanism 4, step W2):
 * `readServerAuth()` and the callers built on it must tell "no session" from "the
 * store cannot answer". Real auth.ts and `auth()`, real pg store behind a cuttable
 * proxy. Only Next's request context (`next/headers`) is supplied by the test.
 */
import type { JWT } from "next-auth/jwt";
import { afterAll, beforeAll, expect, test, vi } from "vitest";
import { parseKeyRing } from "./crypto";
import { PgSessionStore } from "./pg-store";
import { CuttableProxy, type TestDatabase, cloneDatabase, randomSid, testKeys } from "./testing/pg";

const COOKIE = "authjs.session-token";
const DAY = 24 * 60 * 60;
const KEYS = testKeys();
const TEST_TIMEOUT_MS = 20_000;

// The cookie header of the request being served (what Next's request context holds).
let cookieHeader = "";
vi.mock("next/headers", () => ({
  headers: async () => new Headers(cookieHeader ? { cookie: cookieHeader } : {}),
  cookies: async () => ({ get: () => undefined, getAll: () => [], set: () => {} }),
}));

let db: TestDatabase;
let proxy: CuttableProxy;
let direct: PgSessionStore;
let serverAuth: typeof import("@/lib/server-auth");

beforeAll(async () => {
  db = await cloneDatabase();
  const started = await CuttableProxy.start(db.url);
  proxy = started.proxy;
  Object.assign(process.env, {
    SESSION_STORE: "pg",
    WEB_SESSION_DATABASE_URL: started.url,
    SESSION_ENCRYPTION_KEYS: KEYS,
    AUTH_SECRET: "server-auth-test-secret",
    AUTH_URL: "http://localhost:3000",
    INTERNAL_API_URL: "http://127.0.0.1:9", // never reached in these tests
  });
  serverAuth = await import("@/lib/server-auth");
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

async function signedIn(store = direct): Promise<string> {
  const sid = randomSid();
  const token: JWT = {
    sid,
    sub: "kc-user-1",
    email: "ada@example.org",
    provider: "keycloak",
    accessToken: "AT-1",
    refreshToken: "RT-1",
    expiresAt: Math.floor(Date.now() / 1000) + 900,
  };
  await store.create(sid, token, DAY);
  return sid;
}

function as(sid: string | null): void {
  cookieHeader = sid ? `${COOKIE}=${sid}` : "";
}

async function whileDown<T>(fn: () => Promise<T>): Promise<T> {
  proxy.cut();
  try {
    return await fn();
  } finally {
    proxy.restore();
  }
}

test("readServerAuth tells a signed-out request from a store that cannot answer", { timeout: TEST_TIMEOUT_MS }, async () => {
  as(null);
  expect(await serverAuth.readServerAuth()).toEqual({ kind: "none" });
  as(randomSid());
  expect(await serverAuth.readServerAuth()).toEqual({ kind: "none" });

  const healthy = await signedIn();
  as(healthy);
  const ok = await serverAuth.readServerAuth();
  expect(ok.kind).toBe("session");
  expect(ok.kind === "session" && ok.session.accessToken).toBe("AT-1");

  as(await signedIn()); // never read here: no stale copy to fall back on
  expect(await whileDown(() => serverAuth.readServerAuth())).toEqual({ kind: "unavailable" });
});

test("a session sealed with a key this replica lacks is 'unavailable', never 'none'", { timeout: TEST_TIMEOUT_MS }, async () => {
  // A pod rolled out without the newest SESSION_ENCRYPTION_KEYS entry must not log
  // out everyone whose row the other pods sealed with it.
  const newer = new PgSessionStore({ url: db.url, keys: parseKeyRing(`2:${Buffer.alloc(32, 7).toString("base64")}`) });
  try {
    as(await signedIn(newer));
  } finally {
    await newer.close(1000);
  }
  expect(await serverAuth.readServerAuth()).toEqual({ kind: "unavailable" });
});

test("apiServer refuses to call the API untokenized while the store is down", { timeout: TEST_TIMEOUT_MS }, async () => {
  const { apiServer } = await import("@/lib/api-server");
  as(await signedIn());
  const err = await whileDown(() => apiServer("/api/v1/me").catch((e: unknown) => e));
  expect(err).toBeInstanceOf(serverAuth.SessionUnavailableError);
});

test("the sign-in methods API answers 503 + Retry-After while the store is down, 401 when signed out", { timeout: TEST_TIMEOUT_MS }, async () => {
  const methods = await import("@/app/api/account/sign-in-methods/route");
  as(await signedIn());
  const down = await whileDown(() => methods.GET());
  expect(down.status).toBe(503);
  expect(down.headers.get("retry-after")).toBe("2");

  as(null);
  expect((await methods.GET()).status).toBe(401);
});
