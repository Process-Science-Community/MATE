/**
 * Keycloak refresh outcomes (docs/k8s/ha/05-web.md §3.6): only a real rejection
 * of the refresh token may end the session. Anything Keycloak (or the path to it)
 * does while restarting is transient. Covers the grant classification and the
 * cookie-mode coordinator (`make dev`, `make lite`); the store modes are covered
 * against real Postgres in refresh.pg.test.ts. `fetch` stands in for Keycloak.
 */
import type { JWT } from "next-auth/jwt";
import { afterEach, expect, test, vi } from "vitest";
import { type KeycloakRefreshConfig, RefreshCoordinator, keycloakRefresh } from "./refresh";

const KC: KeycloakRefreshConfig = {
  tokenUrl: "http://keycloak.test/token",
  clientId: "web",
  clientSecret: "s",
  timeoutMs: 1000,
};

function answer(status: number, body: string, type = "application/json") {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status, headers: { "Content-Type": type } })));
}

afterEach(() => {
  vi.unstubAllGlobals();
});

test.each([
  [400, '{"error":"invalid_grant"}', "rejected"],
  [401, '{"error":"invalid_client"}', "rejected"],
  [400, '{"error":"unauthorized_client"}', "rejected"],
  [400, '{"error":"invalid_request"}', "transient"],
  [429, '{"error":"invalid_grant"}', "transient"],
  [502, "<html>Bad Gateway</html>", "transient"],
  [503, '{"error":"temporarily_unavailable"}', "transient"],
  [200, '{"error":"weird"}', "transient"],
])("HTTP %i %s is %s", async (status, body, kind) => {
  answer(status, body);
  expect((await keycloakRefresh(KC, "RT")).kind).toBe(kind);
});

test("a network error or timeout is transient", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Promise.reject(new TypeError("fetch failed"))));
  expect((await keycloakRefresh(KC, "RT")).kind).toBe("transient");
  vi.stubGlobal(
    "fetch",
    vi.fn((_url: string, init: RequestInit) => new Promise((_, reject) => init.signal?.addEventListener("abort", () => reject(init.signal?.reason)))),
  );
  const t0 = Date.now();
  expect((await keycloakRefresh({ ...KC, timeoutMs: 50 }, "RT")).kind).toBe("transient");
  expect(Date.now() - t0).toBeLessThan(1000);
});

const expired = (): JWT => ({
  accessToken: "AT-0",
  refreshToken: "RT-0",
  expiresAt: Math.floor(Date.now() / 1000) - 1,
});

test("cookie mode: a rotation replaces the tokens, a rejection flags the session, an outage keeps it", async () => {
  const coordinator = () => new RefreshCoordinator({ store: null, keycloak: KC, ttlSeconds: 60 });

  answer(200, '{"access_token":"AT-1","refresh_token":"RT-1","expires_in":900}');
  const rotated = await coordinator().refresh(expired());
  expect(rotated).toMatchObject({ accessToken: "AT-1", refreshToken: "RT-1", error: undefined });
  expect(rotated.expiresAt).toBeGreaterThan(Date.now() / 1000 + 800);

  answer(400, '{"error":"invalid_grant"}');
  expect((await coordinator().refresh(expired())).error).toBe("RefreshAccessTokenError");

  answer(503, "<html>restarting</html>", "text/html");
  const seen = expired();
  expect(await coordinator().refresh(seen)).toBe(seen); // unchanged, no error flag
});

test("concurrent refreshes of one session on one replica share a single grant", async () => {
  const fetchMock = vi.fn(
    async () => new Response('{"access_token":"AT-1","expires_in":900}', { status: 200 }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const c = new RefreshCoordinator({ store: null, keycloak: KC, ttlSeconds: 60 });
  const [a, b] = await Promise.all([c.refresh(expired()), c.refresh(expired())]);
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(a.accessToken).toBe("AT-1");
  expect(b.accessToken).toBe("AT-1");
});
