/**
 * Auth.js contract probe (docs/k8s/ha/05-web.md §2.1, §3.5 mechanism 3, step W0).
 *
 * The HA session store keeps a DB blip from logging anyone out by having
 * `jwt.decode` return a non-null marker token instead of null. That only works
 * because of how Auth.js's JWT session action treats the two outcomes:
 *   - decode returns null  -> JWTSessionError is logged and the session cookie is cleared;
 *   - decode returns a token -> the success path runs: no clearing cookie, the
 *     body is whatever the session callback made of the token.
 * This drives the real library (no Auth.js internals stubbed; only the codec,
 * which is the app's own extension point) so an upgrade that changes either
 * branch fails here instead of logging users out in production.
 */
import NextAuth from "next-auth";
import type { JWT, JWTDecodeParams } from "next-auth/jwt";
import KeycloakProvider from "next-auth/providers/keycloak";
import { NextRequest } from "next/server";
import { expect, test } from "vitest";

// useSecureCookies: false, as auth.ts does for an http AUTH_URL.
const SESSION_COOKIE = "authjs.session-token";
const SID = "a".repeat(64);

type Cookie = { name: string; value: string; attrs: Map<string, string> };

function parseSetCookie(header: string): Cookie {
  const [pair, ...rest] = header.split(";");
  const eq = pair.indexOf("=");
  const attrs = new Map<string, string>();
  for (const part of rest) {
    const [k, ...v] = part.trim().split("=");
    attrs.set(k.toLowerCase(), v.join("="));
  }
  return { name: pair.slice(0, eq).trim(), value: pair.slice(eq + 1).trim(), attrs };
}

function isClearing(c: Cookie): boolean {
  const expires = c.attrs.get("expires");
  return (
    c.value === "" ||
    c.attrs.get("max-age") === "0" ||
    (expires !== undefined && Date.parse(expires) <= Date.now())
  );
}

/** A real NextAuth instance configured like auth.ts with the session store on:
 * JWT strategy, custom codec whose cookie value is the sid. */
function authWithDecode(decode: (params: JWTDecodeParams) => Promise<JWT | null>) {
  const decodedTokens: Array<string | undefined> = [];
  const loggedErrors: string[] = [];
  const { handlers } = NextAuth({
    secret: "authjs-contract-test-secret",
    trustHost: true,
    useSecureCookies: false,
    providers: [
      KeycloakProvider({
        clientId: "flows-funds-web",
        clientSecret: "unused",
        issuer: "http://keycloak.invalid/realms/flows-funds",
      }),
    ],
    session: { strategy: "jwt", maxAge: 60 * 60 * 24 },
    jwt: {
      async encode({ token }) {
        return typeof token?.sid === "string" ? token.sid : "";
      },
      async decode(params) {
        decodedTokens.push(params.token);
        return decode(params);
      },
    },
    callbacks: {
      jwt: ({ token }) => token,
      session: ({ session, token }) => ({ ...session, error: token.error }),
    },
    logger: {
      error: (error) => loggedErrors.push(error.name),
      warn: () => {},
      debug: () => {},
    },
  });
  return { handlers, decodedTokens, loggedErrors };
}

async function getSession(handlers: { GET: (req: NextRequest) => Promise<Response> }) {
  const res = await handlers.GET(
    new NextRequest("http://localhost:3000/api/auth/session", {
      headers: { cookie: `${SESSION_COOKIE}=${SID}` },
    }),
  );
  const sessionCookies = res.headers
    .getSetCookie()
    .map(parseSetCookie)
    .filter((c) => c.name.startsWith(SESSION_COOKIE));
  return { res, sessionCookies };
}

test("authjs_clears_cookie_on_null_decode_and_keeps_it_on_marker", async () => {
  // 1. decode -> null: Auth.js treats the session as broken and deletes the cookie.
  const nullCase = authWithDecode(async () => null);
  const cleared = await getSession(nullCase.handlers);
  expect(nullCase.decodedTokens).toEqual([SID]);
  expect(cleared.res.status).toBe(200);
  expect(await cleared.res.json()).toBeNull();
  expect(nullCase.loggedErrors).toEqual(["JWTSessionError"]);
  expect(cleared.sessionCookies.map((c) => c.name)).toEqual([SESSION_COOKIE]);
  expect(isClearing(cleared.sessionCookies[0])).toBe(true);

  // 2. decode -> marker token (store unavailable): the success path runs, so the
  // cookie survives and the marker's error reaches the session body.
  const marker = { sid: SID, error: "SessionStoreUnavailable" } as Record<string, unknown> as JWT;
  const markerCase = authWithDecode(async () => marker);
  const kept = await getSession(markerCase.handlers);
  expect(markerCase.decodedTokens).toEqual([SID]);
  expect(markerCase.loggedErrors).toEqual([]);
  expect(kept.res.status).toBe(200);
  expect(await kept.res.json()).toMatchObject({ error: "SessionStoreUnavailable" });
  expect(kept.sessionCookies.filter(isClearing)).toEqual([]);
  // What it does emit is the re-encoded cookie (encode returned the sid): same value.
  expect(kept.sessionCookies.map((c) => [c.name, c.value])).toEqual([[SESSION_COOKIE, SID]]);
});
