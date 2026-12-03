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

const UNAVAILABLE_CODES = new Set(["SESSION_STORE_UNAVAILABLE", "SESSION_KEY_UNAVAILABLE"]);

// Checked by `code`/`name`, never `instanceof`: Next bundles each route (and the
// instrumentation hook) separately, so every bundle has its own copy of this module,
// while the store itself is one process-wide object (lib/session/index.ts keeps it on
// globalThis). An error thrown by the store's copy of these classes is no instance of
// the caller's copy, and `instanceof` would turn "auth unknown" into a bug path.

export function isStoreUnavailable(
  e: unknown,
): e is StoreUnavailableError | SessionKeyUnavailableError {
  if (!(e instanceof Error)) return false;
  const code = (e as { code?: unknown }).code;
  return typeof code === "string" && UNAVAILABLE_CODES.has(code);
}

export function isRefreshCommitError(e: unknown): e is RefreshCommitError {
  return isStoreUnavailable(e) && e.name === "RefreshCommitError" && "next" in e;
}
