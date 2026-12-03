/**
 * Session store selection (docs/k8s/ha/05-web.md §3.1, §4.3).
 *
 *   cookie  neither SESSION_STORE nor SESSION_STORE_DIR set (make dev, make lite, e2e):
 *           Auth.js keeps the session in its own JWE cookie, no server state
 *   file    SESSION_STORE_DIR set (single-host compose): sealed files
 *   pg      SESSION_STORE=pg (k8s, and the VM before cutover): table web_sessions
 *
 * Read lazily at first use, never at build time. In pg mode a missing
 * WEB_SESSION_DATABASE_URL or SESSION_ENCRYPTION_KEYS throws: the pod must not
 * become ready with a store that would log everyone out.
 *
 * Node runtime only. auth.ts is the consumer (step W2).
 */
import { fileStoreKeyRing, parseKeyRing } from "./crypto";
import { FileSessionStore } from "./file-store";
import { PgSessionStore } from "./pg-store";
import type { SessionStore, SessionStoreMode } from "./types";

export type { SessionStore, SessionStoreMode, StoredSession, RefreshCommit } from "./types";
export {
  RefreshCommitError,
  SessionKeyUnavailableError,
  StoreUnavailableError,
  isStoreUnavailable,
} from "./errors";

type Env = Record<string, string | undefined>;

function num(env: Env, name: string, fallback: number): number {
  const raw = env[name];
  if (raw === undefined || raw === "") return fallback;
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) throw new Error(`${name} must be a non-negative number`);
  return n;
}

export function sessionStoreMode(env: Env = process.env): SessionStoreMode {
  const explicit = env.SESSION_STORE?.trim();
  if (explicit) {
    if (explicit === "cookie" || explicit === "file" || explicit === "pg") return explicit;
    throw new Error(`SESSION_STORE must be cookie, file or pg (got ${JSON.stringify(explicit)})`);
  }
  return env.SESSION_STORE_DIR ? "file" : "cookie";
}

/** Build the store for `env`; null in cookie mode. Throws on invalid configuration. */
export function createSessionStore(env: Env = process.env): SessionStore | null {
  const mode = sessionStoreMode(env);
  if (mode === "cookie") return null;
  const touchIntervalS = num(env, "SESSION_TOUCH_INTERVAL_S", 300);
  if (mode === "file") {
    const dir = env.SESSION_STORE_DIR;
    if (!dir) throw new Error("SESSION_STORE=file needs SESSION_STORE_DIR");
    const keys = fileStoreKeyRing(env.SESSION_ENCRYPTION_KEYS, env.AUTH_SECRET);
    return new FileSessionStore({ dir, keys, touchIntervalS });
  }
  const url = env.WEB_SESSION_DATABASE_URL;
  if (!url) throw new Error("SESSION_STORE=pg needs WEB_SESSION_DATABASE_URL");
  if (!env.SESSION_ENCRYPTION_KEYS) throw new Error("SESSION_STORE=pg needs SESSION_ENCRYPTION_KEYS");
  return new PgSessionStore({
    url,
    keys: parseKeyRing(env.SESSION_ENCRYPTION_KEYS),
    poolMax: num(env, "WEB_SESSION_DB_POOL_MAX", 5),
    staleMaxS: num(env, "SESSION_STALE_MAX_S", 600),
    readBudgetMs: num(env, "SESSION_READ_BUDGET_MS", 1500),
    touchIntervalS,
    pendingMaxAgeS: num(env, "SESSION_PENDING_MAX_AGE_S", 600),
    l1Max: num(env, "SESSION_L1_MAX", 20_000),
    // Parsed as auth.ts parses it for the Keycloak call itself (bounds the refresh deadline).
    keycloakTimeoutMs: Number(env.KEYCLOAK_REFRESH_TIMEOUT_MS) || 5000,
  });
}

// On globalThis so a dev hot reload of this module does not open a second pool.
const holder = globalThis as typeof globalThis & { __mateSessionStore?: SessionStore | null };

/** The process-wide store, created on first use; null in cookie mode. */
export function getSessionStore(): SessionStore | null {
  if (holder.__mateSessionStore === undefined) holder.__mateSessionStore = createSessionStore();
  return holder.__mateSessionStore;
}
