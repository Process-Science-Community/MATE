/**
 * Store failures that must never read as "logged out" (docs/k8s/ha/05-web.md §3.4-3.5).
 */
import type { JWT } from "next-auth/jwt";

/** The store cannot answer right now (DB down, failover, timeout). Auth unknown. */
export class StoreUnavailableError extends Error {
  readonly code: string = "SESSION_STORE_UNAVAILABLE";
  constructor(message = "session store unavailable", options?: { cause?: unknown }) {
    super(message, options);
    this.name = "StoreUnavailableError";
  }
}

/** A row is sealed with a key id this replica does not have (rolled out without the
 *  new key). Treated like an unavailable store, never like "no session". */
export class SessionKeyUnavailableError extends Error {
  readonly code = "SESSION_KEY_UNAVAILABLE";
  constructor(readonly keyId: number) {
    super(`session key_id ${keyId} not configured`);
    this.name = "SessionKeyUnavailableError";
  }
}

/** `commit` failed after Keycloak already rotated the token: carries the new token
 *  so the degraded path buffers it instead of redeeming the refresh token again. */
export class RefreshCommitError extends StoreUnavailableError {
  constructor(
    readonly next: JWT,
    readonly baseVersion: number,
    options?: { cause?: unknown },
  ) {
    super("session store unavailable while committing a refreshed token", options);
    this.name = "RefreshCommitError";
  }
}

export function isStoreUnavailable(
  e: unknown,
): e is StoreUnavailableError | SessionKeyUnavailableError {
  return e instanceof StoreUnavailableError || e instanceof SessionKeyUnavailableError;
}
