/**
 * The browser api wrapper's reading of the session (docs/k8s/ha/05-web.md §3.5,
 * step W2): only a confirmed-dead session may sign the user out. A session store
 * that cannot answer, or a token the server could not refresh because Keycloak
 * was unreachable, is "auth unknown" and must never navigate to /logout.
 *
 * Runs the real `api()` in node with a minimal `window` (only `location` is used)
 * and a scripted `fetch` standing in for the server (outside the contract).
 */
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const AUTH_401 = { detail: "Missing or invalid bearer token" };
type Route = (url: string) => Response;

let assign: ReturnType<typeof vi.fn>;
let api: typeof import("./api").api;

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function serve(session: Route, apiRoute: Route = () => json(200, { ok: true })) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => (input === "/api/auth/session" ? session(input) : apiRoute(input))),
  );
}

beforeEach(async () => {
  assign = vi.fn();
  vi.stubGlobal("window", { location: { pathname: "/processes", search: "", assign } });
  vi.resetModules(); // the session cache and sign-out guard are module state
  ({ api } = await import("./api"));
});
afterEach(() => {
  vi.unstubAllGlobals();
});

test("a session store outage (503) never signs out", async () => {
  serve(() => json(503, { error: "session_store_unavailable" }));
  await expect(api("/api/v1/event-logs")).resolves.toEqual({ ok: true });
  expect(assign).not.toHaveBeenCalled();
});

test("a 200 session body flagged SessionStoreUnavailable never signs out", async () => {
  // What Auth.js returns for the marker token if the route's 503 mapping is bypassed:
  // a session-shaped body with no access token.
  serve(() => json(200, { user: {}, expires: "2099-01-01T00:00:00.000Z", error: "SessionStoreUnavailable" }));
  await expect(api("/api/v1/event-logs")).resolves.toEqual({ ok: true });
  expect(assign).not.toHaveBeenCalled();
});

test("an expired token the server could not refresh (Keycloak down) is not a logout", async () => {
  const expired = { user: { id: "u" }, accessToken: "AT-old", expiresAt: Math.floor(Date.now() / 1000) - 5 };
  serve(
    () => json(200, expired),
    () => json(401, AUTH_401),
  );
  await expect(api("/api/v1/event-logs")).rejects.toMatchObject({ status: 401 });
  expect(assign).not.toHaveBeenCalled();
});

test("a confirmed-dead session still signs out", async () => {
  serve(() => json(200, { user: { id: "u" }, error: "RefreshAccessTokenError" }));
  await api("/api/v1/event-logs").catch(() => undefined);
  expect(assign).toHaveBeenCalledWith("/logout?callbackUrl=%2Fprocesses");
});

test("a fresh token the API keeps rejecting still signs out", async () => {
  const fresh = { user: { id: "u" }, accessToken: "AT-1", expiresAt: Math.floor(Date.now() / 1000) + 900 };
  serve(
    () => json(200, fresh),
    () => json(401, AUTH_401),
  );
  await api("/api/v1/event-logs").catch(() => undefined);
  expect(assign).toHaveBeenCalledTimes(1);
});
