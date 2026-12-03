/**
 * Server-side session store contract (docs/k8s/ha/05-web.md §3.4).
 *
 * Node runtime only: never import anything under lib/session/ from middleware.ts.
 *
 * The write model: only `create` (sign-in) and the `commit` handed out by
 * `withRefreshLock` (token refresh) ever write the sealed token. Every other
 * write only extends `expires_at` (`touch`) or removes the session (`delete`),
 * so a replica holding a stale token can never overwrite a newer one.
 */
import type { JWT } from "next-auth/jwt";

export type SessionStoreMode = "cookie" | "file" | "pg";

export interface StoredSession {
  /** Decrypted Auth.js token; `token.sid === sid`. */
  token: JWT;
  /** Row version, bumped on every token write (CAS). File mode: always 1. */
  version: number;
  expiresAtMs: number;
}

/** CAS-writes `next` over the row version the lock holder saw. */
export type RefreshCommit = (next: JWT) => Promise<void>;

export interface SessionStore {
  readonly mode: "file" | "pg";
  /** INSERT a brand-new session. Throws StoreUnavailableError (sign-in then fails visibly). */
  create(sid: string, token: JWT, ttlSeconds: number): Promise<void>;
  /** null = absent, expired or undecryptable. Throws StoreUnavailableError |
   *  SessionKeyUnavailableError only when neither the store nor the stale-read
   *  cache can answer. */
  read(sid: string): Promise<StoredSession | null>;
  /** This replica's recent copy (stale-read cache plus its own pending writes), with
   *  no store round trip; null when there is none. For the degraded refresh path only:
   *  never use it to decide that a session exists while the store can answer. */
  staleRead(sid: string): StoredSession | null;
  /** Extend expires_at to now+ttl when it is older than ttl - SESSION_TOUCH_INTERVAL_S.
   *  Never throws (buffered on failure), never resurrects a deleted session, and
   *  skips (does not wait) when a refresh holds the session. */
  touch(sid: string, ttlSeconds: number): Promise<void>;
  /** Serialise refreshes of one session across all replicas. `fn` sees the current
   *  session (null if deleted or expired); `commit` CAS-writes inside the lock. */
  withRefreshLock<T>(
    sid: string,
    fn: (cur: StoredSession | null, commit: RefreshCommit) => Promise<T>,
  ): Promise<T>;
  /** Buffered token write for the degraded path (store down during a refresh).
   *  CAS on expectedVersion when flushed. */
  bufferReplace(sid: string, next: JWT, expectedVersion: number, ttlSeconds: number): void;
  /** Never throws; buffered and retried on failure. A pending delete supersedes
   *  a pending touch or replace. */
  delete(sid: string): Promise<void>;
  /** Delete sessions that expired more than 1 h ago, in batches. Returns the count. */
  sweepExpired(batch: number, maxBatches: number): Promise<number>;
  /** Flush pending writes (bounded by timeoutMs) and release resources. */
  close(timeoutMs: number): Promise<void>;
}

/** Only our own random hex ids are sessions: anything else is untrusted input. */
export function isValidSid(sid: unknown): sid is string {
  return typeof sid === "string" && /^[a-f0-9]{32,128}$/.test(sid);
}
