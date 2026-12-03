/**
 * Auth.js v5 configuration.
 *
 * - Sessions use the JWT strategy. Where the session lives depends on
 *   SESSION_STORE (lib/session, docs/k8s/ha/05-web.md §3.1), read on first use:
 *   `cookie` (dev, lite, e2e) keeps Auth.js's own encrypted cookie; `file`
 *   (single-host compose) and `pg` (HA replicas) keep the token server-side and
 *   the cookie carries only an opaque session id, so it stays tiny and can't
 *   overflow the upstream proxy's buffer (nor trip Safari's chunked-cookie loop).
 * - Store mode write model: only sign-in (`create`) and the refresh commit write
 *   the token; every other encode only slides the expiry (`touch`).
 * - A store that cannot answer never logs anyone out: `decode` returns a marker
 *   token (`error: "SessionStoreUnavailable"`), which keeps Auth.js on its
 *   success path (no cookie clearing; pinned by lib/session/authjs-contract.test.ts).
 *   /api/auth/session maps it to 503 (app/api/auth/[...nextauth]/route.ts) and
 *   server components to a retry page (lib/server-auth.ts).
 * - The `jwt` callback rotates the access token through Keycloak when it is
 *   within 30 s of expiry, via the cross-replica refresh coordinator
 *   (lib/session/refresh.ts). Only a Keycloak rejection (invalid_grant & co.)
 *   sets `token.error = "RefreshAccessTokenError"`; the api wrapper then
 *   triggers a fresh sign-in. A Keycloak outage or timeout keeps the old token.
 * - Logout (GET /logout) ends the Keycloak SSO session too: it redeems the
 *   stored refresh token at Keycloak's `/logout` endpoint (endKeycloakSession),
 *   so a returning browser isn't signed straight back in, as the previous user,
 *   from the surviving SSO cookie. That needs no id_token (which is what would
 *   bloat the cookie past the upstream reverse proxy's header buffer – 502 on
 *   the callback) and no browser round-trip. Every sign-in also sends
 *   prompt=login (see /login/start), so a failed Keycloak call – or the
 *   university IdP's own session – still can't skip the credentials prompt.
 */

import { randomBytes } from "node:crypto";
import NextAuth, { type DefaultSession } from "next-auth";
import KeycloakProvider from "next-auth/providers/keycloak";
import CredentialsProvider from "next-auth/providers/credentials";
import {
  decode as jweDecode,
  encode as jweEncode,
  getToken,
  type JWT,
  type JWTDecodeParams,
  type JWTEncodeParams,
} from "next-auth/jwt";
import type { NextRequest } from "next/server";
import { SESSION_COOKIE_NAMES } from "@/lib/clear-session";
import { getSessionStore, isStoreUnavailable } from "@/lib/session";
import { REFRESH_MARGIN_S, RefreshCoordinator } from "@/lib/session/refresh";
import { parseSocialIdps } from "@/lib/social-idps";

/** Why a session has no usable token: the refresh token is dead (sign in again), or
 *  the session store cannot answer right now (auth unknown: retry, never sign out). */
export type SessionError = "RefreshAccessTokenError" | "SessionStoreUnavailable";

declare module "next-auth" {
  interface Session {
    accessToken?: string;
    error?: SessionError;
    provider?: string;
    /** Unix seconds the access token expires at – lets the browser cache the
     * session (lib/api.ts) instead of hitting /api/auth/session per request. */
    expiresAt?: number;
    user: {
      id: string;
      /** Keycloak realm roles, surfaced for client-side nav gating. */
      roles?: string[];
      /** Convenience flag – true iff `roles` includes the `admin` realm role. */
      isAdmin?: boolean;
    } & DefaultSession["user"];
  }
}

declare module "next-auth/jwt" {
  interface JWT {
    accessToken?: string;
    refreshToken?: string;
    expiresAt?: number;
    provider?: string;
    error?: SessionError;
    /** Keycloak realm roles, decoded from the access token (no signature check
     * – we trust our own freshly-minted token; the API re-validates server-side). */
    roles?: string[];
    /** Server-side store key (file and pg modes): the session cookie's value. */
    sid?: string;
  }
}

/** Decode the `realm_access.roles` from a Keycloak access token's payload.
 * No signature verification – this only drives UI affordances; every protected
 * API call is independently validated against the JWKS on the backend. */
function rolesFromAccessToken(accessToken: string | undefined): string[] {
  if (!accessToken) return [];
  const payload = accessToken.split(".")[1];
  if (!payload) return [];
  try {
    const json = Buffer.from(
      payload.replace(/-/g, "+").replace(/_/g, "/"),
      "base64",
    ).toString("utf8");
    const claims = JSON.parse(json) as { realm_access?: { roles?: unknown } };
    const roles = claims.realm_access?.roles;
    return Array.isArray(roles) ? roles.filter((r): r is string => typeof r === "string") : [];
  } catch {
    return [];
  }
}

const KEYCLOAK_ISSUER = process.env.KEYCLOAK_ISSUER ?? "http://localhost:8080/realms/flows-funds";
export const KEYCLOAK_CLIENT_ID = process.env.KEYCLOAK_CLIENT_ID ?? "flows-funds-web";
const KEYCLOAK_CLIENT_SECRET = process.env.KEYCLOAK_CLIENT_SECRET ?? "";
// When set to a brokered IdP alias (e.g. "keycloak-oidc"), kc_idp_hint is added
// to the authorize request so Keycloak skips its own login form and redirects
// straight to that IdP.
//
// It is deliberately NOT declared on the provider below: a provider-level
// authorization param is unconditional, so it left no way to reach Keycloak's
// own username/password form - locking out every local realm account. It is
// instead passed per sign-in by GET /login/start, which omits it for `?local=1`
// (the "Sign in with a Mate account" link). Exported for that route.
export const KEYCLOAK_IDP_HINT = process.env.KEYCLOAK_IDP_HINT ?? "";
// Providers to offer next to the two doors above ("google,microsoft,github"): the
// Keycloak IdP aliases infra/keycloak/configure-social-idps.sh created. Each is one more
// value of the same per-sign-in kc_idp_hint, set by GET /login/start?idp=<id> – so, like
// the hint, it is not a provider-level param and never locks the email form out. Unknown
// ids are dropped (lib/social-idps).
export const SOCIAL_IDPS_ENABLED = parseSocialIdps(process.env.KEYCLOAK_SOCIAL_IDPS);
// Optional internal back-channel base URL for Keycloak, e.g.
// "http://keycloak:8080/auth/realms/flows-funds". When set, every SERVER-SIDE
// Keycloak call (code->token, userinfo, the refresh in doRefreshAccessToken,
// logout, the account API) goes straight to Keycloak over the internal
// container network, and Auth.js runs no OIDC discovery at all (see the
// provider config below). The browser-facing issuer + authorization endpoint
// stay on KEYCLOAK_ISSUER (public HTTPS), so the `iss` check and the login
// redirect are unchanged. In production this is required: the web container
// cannot verify the certificate it gets for the public hostname, and the old
// NODE_TLS_REJECT_UNAUTHORIZED=0 workaround is gone (docker-compose.prod.yml).
// Leave unset for local dev (the dev Keycloak is reached directly, no proxy in
// between; Auth.js then discovers from the issuer as usual).
const KEYCLOAK_INTERNAL_URL = process.env.KEYCLOAK_INTERNAL_URL ?? "";

// Public base URL of the deployment (https in prod, http://localhost in dev).
const AUTH_URL = process.env.AUTH_URL ?? "";
// Pin whether Auth.js uses `__Secure-`-prefixed, `Secure` cookies to the stable
// AUTH_URL scheme instead of letting it infer per-request from X-Forwarded-Proto.
// Behind the uni edge proxy + Caddy that header isn't pinned, so the authorize
// leg (a `signIn` server action) and the callback leg (`/api/auth/callback/*`)
// can disagree on the cookie NAME. The OAuth check cookies (PKCE code_verifier,
// state, nonce) are keyed by their own name (it's the HKDF salt), so a name flip
// makes the callback derive a different key and jose can't decrypt the verifier
// it finds — surfacing as `InvalidCheck: pkceCodeVerifier value could not be
// parsed`, which kills login at the callback even though the opaque session-store
// cookie (a plain sid, no crypto) keeps existing sessions working. Pinning this
// makes the two legs agree unconditionally.
const USE_SECURE_COOKIES = AUTH_URL.startsWith("https://");

// Demo/dev login bypass. When DEMO_MODE is truthy we add a credentials provider
// ("demo") that signs a fixed demo user in with no form and no Keycloak round
// trip, minting DEMO_ACCESS_TOKEN as the session access token. The API accepts
// that exact sentinel as the demo user when its own DEMO_MODE is on (see
// auth/dependencies.DEMO_ACCESS_TOKEN). Both flags must be set, and NEITHER
// belongs in a real production deployment.
export const DEMO_MODE = ["1", "true", "yes", "on"].includes(
  (process.env.DEMO_MODE ?? "").toLowerCase(),
);
// When DEMO_ADMIN is truthy, the demo session is flagged isAdmin so admin-only UI
// shows. The API must also have DEMO_ADMIN on to actually authorise /admin/*.
export const DEMO_ADMIN = ["1", "true", "yes", "on"].includes(
  (process.env.DEMO_ADMIN ?? "").toLowerCase(),
);
const DEMO_ACCESS_TOKEN = "demo-access-token";
const DEMO_USER = { id: "demo-user", name: "Demo User", email: "demo@mate.local" };
// Auth.js still encrypts the local demo cookie. Keep a fixed local-only
// fallback so plugin development does not require configuring a secret.
// Production/non-demo deployments must provide AUTH_SECRET explicitly.
const AUTH_SECRET =
  process.env.AUTH_SECRET ||
  (DEMO_MODE ? "mate-local-demo-auth-secret-change-for-shared-use" : undefined);

/** Keycloak's OIDC endpoint for the SERVER-SIDE calls (token refresh, logout):
 * the internal back-channel when configured (see KEYCLOAK_INTERNAL_URL),
 * otherwise the public issuer – the same route the provider's own token
 * endpoint takes. */
function keycloakEndpoint(name: "token" | "logout"): string {
  return `${KEYCLOAK_INTERNAL_URL || KEYCLOAK_ISSUER}/protocol/openid-connect/${name}`;
}

/** Keycloak's Account REST API – the signed-in user's own account, here their linked
 * sign-in methods – for SERVER-SIDE calls carrying the session's access token (it
 * already has the `account` audience and `manage-account-links`). Routed like the
 * token and logout calls above. See lib/sign-in-methods. */
export function keycloakAccountEndpoint(path: string): string {
  return `${KEYCLOAK_INTERNAL_URL || KEYCLOAK_ISSUER}/account${path}`;
}

/** Keycloak's broker link endpoint. The user's BROWSER is sent there, so it is always
 * the public issuer – never the internal back-channel URL. */
export function keycloakLinkEndpoint(alias: string): string {
  return `${KEYCLOAK_ISSUER}/broker/${encodeURIComponent(alias)}/link`;
}

// Bound on the Keycloak refresh call (KEYCLOAK_REFRESH_TIMEOUT_MS): a hung Keycloak
// must not hold a request, or the refresh row lock, indefinitely.
const KEYCLOAK_REFRESH_TIMEOUT_MS = Number(process.env.KEYCLOAK_REFRESH_TIMEOUT_MS) || 5000;

// Cross-replica refresh coordinator (lib/session/refresh): one Keycloak grant per
// session per rotation, across replicas (row lock) and within one (single-flight).
// Created on first use, like the store it locks on, so nothing is read at build time.
const coordinatorHolder = globalThis as typeof globalThis & {
  __mateRefreshCoordinator?: RefreshCoordinator;
};
function refreshCoordinator(): RefreshCoordinator {
  coordinatorHolder.__mateRefreshCoordinator ??= new RefreshCoordinator({
    store: getSessionStore(),
    keycloak: {
      tokenUrl: keycloakEndpoint("token"),
      clientId: KEYCLOAK_CLIENT_ID,
      clientSecret: KEYCLOAK_CLIENT_SECRET,
      timeoutMs: KEYCLOAK_REFRESH_TIMEOUT_MS,
    },
    ttlSeconds: SESSION_MAX_AGE,
  });
  return coordinatorHolder.__mateRefreshCoordinator;
}

// Logout waits on Keycloak, so a hung one mustn't hold the user on a blank page.
const KEYCLOAK_LOGOUT_TIMEOUT_MS = 3000;

/**
 * End the Keycloak SSO session a refresh token belongs to (direct, back-channel
 * logout). Keycloak then revokes the whole user session: the browser's SSO
 * cookie goes dead – the next authorize shows a login form instead of silently
 * issuing a code – and so does every token of it, this refresh token included.
 *
 * Only HTTP 204 means the session ended. Without a valid refresh token Keycloak
 * answers 200 + an HTML page (or 400) and leaves the session alive, so `resp.ok`
 * would report success for a no-op. 400 is also the normal answer for a session
 * that is already gone (expired, logged out in another tab), so it isn't logged.
 *
 * Never throws: logout must always go on to clear the local session. When this
 * returns false, prompt=login on every sign-in (see /login/start) is the second
 * layer that still forces a credentials prompt.
 */
export async function endKeycloakSession(refreshToken: string): Promise<boolean> {
  try {
    const resp = await fetch(keycloakEndpoint("logout"), {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        client_id: KEYCLOAK_CLIENT_ID,
        client_secret: KEYCLOAK_CLIENT_SECRET,
        refresh_token: refreshToken,
      }),
      signal: AbortSignal.timeout(KEYCLOAK_LOGOUT_TIMEOUT_MS),
    });
    await resp.body?.cancel();
    if (resp.status === 204) return true;
    if (resp.status !== 400) console.warn(`[auth] Keycloak logout answered HTTP ${resp.status}`);
    return false;
  } catch (err) {
    console.warn("[auth] Keycloak logout failed:", err instanceof Error ? err.message : err);
    return false;
  }
}

/** The session ids a request's session cookie(s) carry (store modes only). */
function cookieSids(req: NextRequest): string[] {
  return SESSION_COOKIE_NAMES.flatMap((name) => {
    const sid = req.cookies.get(name)?.value;
    return sid ? [sid] : [];
  });
}

/**
 * The Keycloak refresh token(s) behind the session cookie(s) of a request – what
 * /logout redeems (endKeycloakSession) before it drops the local session. Covers
 * every storage mode: the server-side store (the cookie is an opaque sid; during a
 * store outage this replica's recent copy answers) and the default encrypted
 * cookie JWT. Never throws; a session that can't be read just yields no token.
 */
export async function readRefreshTokens(req: NextRequest): Promise<string[]> {
  const tokens: Array<JWT | null> = [];
  try {
    const store = getSessionStore();
    if (store) {
      for (const sid of cookieSids(req)) {
        try {
          tokens.push((await store.read(sid))?.token ?? null);
        } catch (e) {
          if (!isStoreUnavailable(e)) throw e;
          tokens.push(store.staleRead(sid)?.token ?? null);
        }
      }
    } else {
      tokens.push(await getToken({ req, secret: AUTH_SECRET, secureCookie: USE_SECURE_COOKIES }));
    }
  } catch (e) {
    console.warn("[auth] reading the session for logout failed:", e instanceof Error ? e.message : e);
  }
  return [...new Set(tokens.flatMap((t) => (t?.refreshToken ? [t.refreshToken] : [])))];
}

/** Drop the server-side session(s) behind a request's cookie(s). Never throws: during
 *  a store outage the delete is buffered (lib/session), and cookie mode has no state. */
export async function deleteStoredSessions(req: NextRequest): Promise<void> {
  const store = getSessionStore();
  if (!store) return;
  await Promise.all(cookieSids(req).map((sid) => store.delete(sid)));
}

// Cookie/session TTL. The effective ceiling is Keycloak's online-session cap
// (realm ssoSessionMaxLifespan, currently 24 h) — a 30-day cookie was
// misleading because the refresh token dies with the SSO session well before
// then. Keep this equal to ssoSessionMaxLifespan so the cookie can't outlive
// the ability to refresh.
const SESSION_MAX_AGE = 60 * 60 * 24; // 24 hours, in seconds

/** What `decode` hands Auth.js when the store cannot answer: non-null, so Auth.js
 *  keeps the cookie (a null or a throw would clear it, i.e. log the user out). */
function storeUnavailableMarker(sid: string): JWT {
  return { sid, error: "SessionStoreUnavailable" };
}

// The session codec. Cookie mode delegates to Auth.js's own JWE; the store modes keep
// the token server-side and hand the browser only the sid. The mode is resolved per
// call: getSessionStore() reads SESSION_STORE on first use, never at build time.
const jwtCodec = {
  async encode(params: JWTEncodeParams<JWT>): Promise<string> {
    const store = getSessionStore();
    if (!store) return jweEncode(params);
    const token = params.token;
    if (!token) return "";
    // Auth unknown: rewrite the cookie with the same sid, write nothing.
    if (token.error === "SessionStoreUnavailable") return token.sid ?? "";
    const ttl = params.maxAge ?? SESSION_MAX_AGE;
    if (!token.sid) {
      // Sign-in: the only writer of a token besides the refresh commit. Throws
      // StoreUnavailableError during an outage, so the sign-in fails visibly.
      const sid = randomBytes(32).toString("hex");
      await store.create(sid, { ...token, sid }, ttl);
      return sid;
    }
    // Every other session read only slides the expiry (never throws).
    await store.touch(token.sid, ttl);
    return token.sid;
  },
  async decode(params: JWTDecodeParams): Promise<JWT | null> {
    const store = getSessionStore();
    if (!store) return jweDecode(params);
    const sid = params.token;
    if (!sid) return null;
    try {
      const stored = await store.read(sid);
      return stored ? { ...stored.token, sid } : null;
    } catch (e) {
      // Auth.js clears the cookie on ANY decode failure, so even an unexpected store
      // error (a missing table, a bug) answers "auth unknown" instead of logging
      // everyone out. Logged loudly; the store's own outages are expected and quiet.
      if (!isStoreUnavailable(e)) console.error("[session] session read failed:", e);
      return storeUnavailableMarker(sid);
    }
  },
};

export const { handlers, signIn, signOut, auth } = NextAuth({
  secret: AUTH_SECRET,
  providers: [
    KeycloakProvider({
      // Label only (Auth.js's built-in pages list providers by it). The provider
      // *id* stays "keycloak": it is part of the callback URL registered on the
      // Keycloak client, and users never see it.
      name: "Email",
      clientId: KEYCLOAK_CLIENT_ID,
      clientSecret: KEYCLOAK_CLIENT_SECRET,
      issuer: KEYCLOAK_ISSUER,
      // Route the server-side OIDC back-channel over the internal network when
      // configured (see KEYCLOAK_INTERNAL_URL). `issuer` stays public so the
      // `iss` check keeps using the public hostname.
      //
      // All three endpoints are given explicitly so Auth.js never runs OIDC
      // discovery: @auth/core discovers from `issuer` (the public HTTPS URL)
      // whenever `authorization`, or both `token` and `userinfo`, are missing,
      // and it ignores `wellKnown` for that request. Inside the web container
      // the public hostname resolves to our Caddy with the VM's own certificate
      // (a name mismatch), so a discovery fetch only worked with
      // NODE_TLS_REJECT_UNAUTHORIZED=0. `authorization` is the PUBLIC URL - the
      // browser is redirected there, the server never fetches it; token and
      // userinfo are server-side calls and use the internal URL.
      ...(KEYCLOAK_INTERNAL_URL
        ? {
            authorization: `${KEYCLOAK_ISSUER}/protocol/openid-connect/auth`,
            token: `${KEYCLOAK_INTERNAL_URL}/protocol/openid-connect/token`,
            userinfo: `${KEYCLOAK_INTERNAL_URL}/protocol/openid-connect/userinfo`,
          }
        : {}),
      // kc_idp_hint is NOT set here on purpose – see KEYCLOAK_IDP_HINT above.
      // /login/start passes it per request, which keeps the provider's default
      // OIDC scope intact and leaves a route to Keycloak's own login form.
    }),
    // Demo bypass – only registered when DEMO_MODE is on. No credentials are
    // checked; it always returns the same fixed demo user.
    ...(DEMO_MODE
      ? [
          CredentialsProvider({
            id: "demo",
            name: "Demo",
            credentials: {},
            authorize: () => DEMO_USER,
          }),
        ]
      : []),
  ],
  // Our own login screen is the only sign-in page: without this Auth.js falls back
  // to its built-in one (reachable at /api/auth/signin, which the middleware leaves
  // public) and a failed sign-in lands there as "Sign in with <provider name>".
  //
  // `error` too: every sign-in failure Auth.js doesn't class as the user's fault
  // goes to its error page as `?error=Configuration` – "Server error. There is a
  // problem with the server configuration." That includes the everyday
  // `InvalidCheck: pkceCodeVerifier value could not be parsed`, which is just a
  // login tab left open past the 15-min PKCE cookie (or a skewed client clock),
  // not a broken server. /login shows a "try again" notice for any ?error= and
  // its CTA (/login/start) wipes the stale check cookies, so a retry recovers.
  // A real misconfiguration still logs `[auth][error]` server-side.
  pages: { signIn: "/login", error: "/login" },
  // Self-hosted behind the uni edge proxy + Caddy: trust the forwarded Host so
  // Auth.js builds callback URLs and cookie flags from AUTH_URL rather than
  // re-deriving them from each raw request (prod compose didn't set
  // AUTH_TRUST_HOST; this closes that gap for every environment).
  trustHost: true,
  // Deterministic `__Secure-` cookie naming across the authorize + callback legs
  // (see USE_SECURE_COOKIES) so a non-pinned X-Forwarded-Proto can't flip the
  // prefix mid-flow and break the PKCE check.
  useSecureCookies: USE_SECURE_COOKIES,
  session: { strategy: "jwt", maxAge: SESSION_MAX_AGE },
  jwt: jwtCodec,
  callbacks: {
    async jwt({ token, account }) {
      // Auth unknown (store down): pass the marker through untouched, no refresh.
      if (token.error === "SessionStoreUnavailable") return token;
      if (account) {
        // A sign-in is a new session (encode creates its row), never a write over
        // the row of a cookie the browser still had.
        delete token.sid;
        if (account.provider === "demo") {
          // Fixed demo session – sentinel token the API maps to the demo user.
          // No refresh token; keep it valid for the full session lifetime.
          token.accessToken = DEMO_ACCESS_TOKEN;
          token.provider = "demo";
          token.expiresAt = Math.floor(Date.now() / 1000) + SESSION_MAX_AGE;
          token.refreshToken = undefined;
          token.error = undefined;
          return token;
        }
        token.accessToken = account.access_token;
        token.refreshToken = account.refresh_token;
        token.expiresAt = account.expires_at;
        token.provider = account.provider;
        return token;
      }
      // The demo session is non-expiring and has no refresh token – never try
      // to rotate it (that would fail and flag RefreshAccessTokenError).
      if (token.provider === "demo") return token;
      const now = Math.floor(Date.now() / 1000);
      if (token.expiresAt && now < token.expiresAt - REFRESH_MARGIN_S) {
        return token;
      }
      try {
        return await refreshCoordinator().refresh(token);
      } catch (e) {
        // A throw here would make Auth.js clear the cookie: a bug must not log anyone
        // out. Keep the current token; the next session read tries again.
        console.error("[auth] token refresh failed:", e);
        return token;
      }
    },
    async session({ session, token }) {
      session.error = token.error;
      // Auth unknown: no token and no identity; the HTTP layer answers 503.
      if (token.error === "SessionStoreUnavailable") return session;
      session.accessToken = token.accessToken;
      session.provider = token.provider;
      session.expiresAt = token.expiresAt;
      if (token.sub) session.user.id = token.sub;
      // The demo sentinel token isn't a JWT, so roles can't be decoded from it –
      // derive them from DEMO_ADMIN instead (mirrors the API's demo_admin flag).
      if (token.provider === "demo") {
        session.user.roles = DEMO_ADMIN ? ["admin"] : [];
        session.user.isAdmin = DEMO_ADMIN;
        return session;
      }
      // Decode roles from the current access token (re-decoded each read so a
      // rotated token's roles stay correct). Drives only UI gating.
      const roles = rolesFromAccessToken(token.accessToken);
      session.user.roles = roles;
      session.user.isAdmin = roles.includes("admin");
      return session;
    },
  },
});
