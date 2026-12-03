/**
 * Cross-replica Keycloak token refresh (docs/k8s/ha/05-web.md §3.6).
 *
 * - One refresh per session at a time across ALL replicas: the store's
 *   `withRefreshLock` (pg: `SELECT ... FOR UPDATE` on the row; file: in-process
 *   mutex). Inside the lock the coordinator reads the CURRENT row: if another
 *   replica already refreshed, it adopts that token instead of redeeming the
 *   (now rotated) refresh token a second time.
 * - Within one replica, concurrent refreshes of a session share one promise
 *   (keyed by sid; by refresh token in cookie mode, where there is no sid).
 * - Keycloak answers are classified: `rejected` (400/401 + invalid_grant |
 *   invalid_client | unauthorized_client) is the only outcome that flags
 *   `RefreshAccessTokenError` (a re-login). Everything else (network error,
 *   timeout, 5xx, 429, a non-JSON body, any other 400) is `transient`: the old
 *   token is kept with no error flag, and this replica waits
 *   TRANSIENT_BACKOFF_MS before trying that session again.
 * - Degraded path (store unavailable): refresh against the stale-read copy and
 *   buffer the new token (CAS on the version it was based on). If the store
 *   died after Keycloak already rotated, the new token travels in
 *   RefreshCommitError and is buffered; Keycloak is never asked twice.
 *
 * Node runtime only.
 */
import type { JWT } from "next-auth/jwt";
import { isRefreshCommitError, isStoreUnavailable } from "./errors";
import type { SessionStore, StoredSession } from "./types";

export interface KeycloakRefreshConfig {
  /** `<realm>/protocol/openid-connect/token` (the internal back-channel when configured). */
  tokenUrl: string;
  clientId: string;
  clientSecret: string;
  /** KEYCLOAK_REFRESH_TIMEOUT_MS. */
  timeoutMs: number;
}

export type KeycloakRefreshResult =
  | { kind: "ok"; accessToken: string; refreshToken?: string; expiresIn: number }
  | { kind: "rejected"; error: string }
  | { kind: "transient"; reason: string };

const REJECTED_ERRORS = new Set(["invalid_grant", "invalid_client", "unauthorized_client"]);

/** One `refresh_token` grant. Never throws. */
export async function keycloakRefresh(
  cfg: KeycloakRefreshConfig,
  refreshToken: string,
): Promise<KeycloakRefreshResult> {
  let resp: Response;
  try {
    resp = await fetch(cfg.tokenUrl, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "refresh_token",
        client_id: cfg.clientId,
        client_secret: cfg.clientSecret,
        refresh_token: refreshToken,
      }),
      signal: AbortSignal.timeout(cfg.timeoutMs),
    });
  } catch (e) {
    return { kind: "transient", reason: e instanceof Error ? `${e.name}: ${e.message}` : String(e) };
  }
  let data: {
    access_token?: unknown;
    refresh_token?: unknown;
    expires_in?: unknown;
    error?: unknown;
  };
  try {
    data = (await resp.json()) as typeof data;
  } catch {
    return { kind: "transient", reason: `HTTP ${resp.status} with a non-JSON body` };
  }
  if (resp.ok) {
    if (typeof data.access_token !== "string" || typeof data.expires_in !== "number") {
      return { kind: "transient", reason: `HTTP ${resp.status} without access_token/expires_in` };
    }
    return {
      kind: "ok",
      accessToken: data.access_token,
      refreshToken: typeof data.refresh_token === "string" ? data.refresh_token : undefined,
      expiresIn: data.expires_in,
    };
  }
  const error = typeof data?.error === "string" ? data.error : "";
  if ((resp.status === 400 || resp.status === 401) && REJECTED_ERRORS.has(error)) {
    return { kind: "rejected", error };
  }
  return { kind: "transient", reason: `HTTP ${resp.status}${error ? ` ${error}` : ""}` };
}

/** Refresh this many seconds before the access token expires (the jwt callback's margin). */
export const REFRESH_MARGIN_S = 30;
/** After a transient Keycloak answer, the same session is not retried on this replica for this long. */
export const TRANSIENT_BACKOFF_MS = 2000;

export interface RefreshCoordinatorOptions {
  /** null = cookie mode (no server-side session). */
  store: SessionStore | null;
  keycloak: KeycloakRefreshConfig;
  /** Session TTL (seconds) for the buffered write's expiry. */
  ttlSeconds: number;
  transientBackoffMs?: number;
  /** Injectable clock (ms), for tests. */
  now?: () => number;
}

type Outcome = { token: JWT; transient?: boolean };

export class RefreshCoordinator {
  private readonly inflight = new Map<string, Promise<JWT>>();
  private readonly backoffUntil = new Map<string, number>();
  private readonly store: SessionStore | null;
  private readonly keycloak: KeycloakRefreshConfig;
  private readonly ttlSeconds: number;
  private readonly backoffMs: number;
  private readonly now: () => number;

  constructor(opts: RefreshCoordinatorOptions) {
    this.store = opts.store;
    this.keycloak = opts.keycloak;
    this.ttlSeconds = opts.ttlSeconds;
    this.backoffMs = opts.transientBackoffMs ?? TRANSIENT_BACKOFF_MS;
    this.now = opts.now ?? Date.now;
  }

  private fresh(t: JWT): boolean {
    return typeof t.expiresAt === "number" && this.now() / 1000 < t.expiresAt - REFRESH_MARGIN_S;
  }

  private rotated(t: JWT, r: Extract<KeycloakRefreshResult, { kind: "ok" }>): JWT {
    return {
      ...t,
      accessToken: r.accessToken,
      refreshToken: r.refreshToken ?? t.refreshToken,
      // Auth.js v5 expects seconds, not ms.
      expiresAt: Math.floor(this.now() / 1000) + r.expiresIn,
      error: undefined,
    };
  }

  /**
   * Refresh `seen` (the token the request decoded: expired or about to). Never
   * throws for a store or Keycloak outage; the caller still guards against bugs.
   */
  refresh(seen: JWT): Promise<JWT> {
    const sid = this.store && typeof seen.sid === "string" ? seen.sid : null;
    const key = sid ?? seen.refreshToken;
    if (!key) return Promise.resolve({ ...seen, error: "RefreshAccessTokenError" });
    const existing = this.inflight.get(key);
    if (existing) return existing;
    if ((this.backoffUntil.get(key) ?? 0) > this.now()) return Promise.resolve(seen);
    const run = (sid ? this.refreshStored(sid, seen) : this.refreshCookie(seen)).then((o) => {
      if (o.transient) this.backoffUntil.set(key, this.now() + this.backoffMs);
      else this.backoffUntil.delete(key);
      return o.token;
    });
    const pending = run.finally(() => this.inflight.delete(key));
    this.inflight.set(key, pending);
    return pending;
  }

  /** Cookie mode: the cookie is the only copy, so there is nothing to lock. */
  private async refreshCookie(seen: JWT): Promise<Outcome> {
    if (!seen.refreshToken) return { token: { ...seen, error: "RefreshAccessTokenError" } };
    const r = await keycloakRefresh(this.keycloak, seen.refreshToken);
    if (r.kind === "ok") return { token: this.rotated(seen, r) };
    if (r.kind === "rejected") return { token: { ...seen, error: "RefreshAccessTokenError" } };
    console.warn(`[auth] token refresh deferred: ${r.reason}`);
    return { token: seen, transient: true };
  }

  private async refreshStored(sid: string, seen: JWT): Promise<Outcome> {
    const store = this.store as SessionStore;
    try {
      return await store.withRefreshLock(sid, async (cur, commit): Promise<Outcome> => {
        // Deleted (logged out on another replica) or expired.
        if (!cur) return { token: { ...seen, error: "RefreshAccessTokenError" } };
        const t = { ...cur.token, sid };
        if (t.error === "RefreshAccessTokenError") return { token: t };
        // Another replica refreshed while we waited for the lock: adopt its token.
        if (this.fresh(t)) return { token: t };
        if (!t.refreshToken) {
          const dead: JWT = { ...t, error: "RefreshAccessTokenError" };
          await commit(dead);
          return { token: dead };
        }
        // The ROW's refresh token, never `seen`'s: that one may be rotated already.
        const r = await keycloakRefresh(this.keycloak, t.refreshToken);
        if (r.kind === "ok") {
          const next = this.rotated(t, r);
          await commit(next);
          return { token: next };
        }
        if (r.kind === "rejected") {
          const dead: JWT = { ...t, error: "RefreshAccessTokenError" };
          await commit(dead);
          return { token: dead };
        }
        console.warn(`[auth] token refresh deferred: ${r.reason}`);
        return { token: t, transient: true };
      });
    } catch (e) {
      if (!isStoreUnavailable(e)) throw e;
      return this.refreshDegraded(store, sid, seen, e);
    }
  }

  /** The store cannot take the lock or commit: work from the stale-read copy. */
  private async refreshDegraded(
    store: SessionStore,
    sid: string,
    seen: JWT,
    e: unknown,
  ): Promise<Outcome> {
    if (isRefreshCommitError(e)) {
      // Keycloak already answered inside the lock; the row write did not land.
      if (e.next.error === "RefreshAccessTokenError") {
        // A rejection we could not record is unverifiable (another replica may have
        // rotated meanwhile): keep the session, a later refresh re-decides.
        return { token: seen, transient: true };
      }
      store.bufferReplace(sid, e.next, e.baseVersion, this.ttlSeconds);
      return { token: e.next };
    }
    const base: StoredSession | null = store.staleRead(sid);
    // No copy whose version we know: a buffered write could not be CAS-guarded, and
    // redeeming the refresh token without recording the result burns Keycloak's
    // reuse window. Keep the session as it is until the store answers again.
    if (!base) return { token: seen, transient: true };
    const t = { ...base.token, sid };
    if (t.error === "RefreshAccessTokenError" || this.fresh(t)) return { token: t };
    if (!t.refreshToken) return { token: t, transient: true };
    const r = await keycloakRefresh(this.keycloak, t.refreshToken);
    if (r.kind === "ok") {
      const next = this.rotated(t, r);
      store.bufferReplace(sid, next, base.version, this.ttlSeconds);
      return { token: next };
    }
    // `rejected` is unverifiable while the row is unreadable: keep the old token.
    if (r.kind === "transient") console.warn(`[auth] token refresh deferred: ${r.reason}`);
    return { token: t, transient: true };
  }
}
