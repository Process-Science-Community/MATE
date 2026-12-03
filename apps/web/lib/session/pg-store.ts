/**
 * Postgres session store: table `web_sessions` (migration 0019_ha_foundation),
 * shared by every web replica (docs/k8s/ha/05-web.md §3.2-3.6).
 *
 * - The raw sid is never stored: rows are keyed by sha256(sid), tokens are sealed
 *   with AES-256-GCM bound to that hash (crypto.ts).
 * - A DB blip never logs anyone out: reads fall back to the per-replica stale-read
 *   cache (l1.ts), then retry within SESSION_READ_BUDGET_MS, then throw
 *   StoreUnavailableError ("auth unknown"); touch/delete/replace are buffered
 *   (pending.ts) and flushed after reconnect.
 * - Only `create` and the refresh `commit` write token_ct; `commit` is a CAS on the
 *   version read under `SELECT ... FOR UPDATE`, so concurrent refreshes on several
 *   replicas serialise on the row.
 *
 * Node runtime only (driver: `postgres`, pure JS). Never import from middleware.ts.
 */
import type { JWT } from "next-auth/jwt";
import postgres from "postgres";
import { type KeyRing, open, seal, sidHash } from "./crypto";
import {
  RefreshCommitError,
  SessionKeyUnavailableError,
  StoreUnavailableError,
  isStoreUnavailable,
} from "./errors";
import { StaleReadCache } from "./l1";
import { type PendingOp, PendingBuffer } from "./pending";
import type { RefreshCommit, SessionStore, StoredSession } from "./types";
import { isValidSid } from "./types";

export interface PgStoreOptions {
  url: string;
  keys: KeyRing;
  poolMax?: number; // WEB_SESSION_DB_POOL_MAX
  staleMaxS?: number; // SESSION_STALE_MAX_S
  readBudgetMs?: number; // SESSION_READ_BUDGET_MS
  touchIntervalS?: number; // SESSION_TOUCH_INTERVAL_S
  pendingMaxAgeS?: number; // SESSION_PENDING_MAX_AGE_S
  l1Max?: number; // SESSION_L1_MAX
  /** Driver connect timeout, seconds. */
  connectTimeoutS?: number;
  /** KEYCLOAK_REFRESH_TIMEOUT_MS: the longest a refresh holds the row lock for Keycloak. */
  keycloakTimeoutMs?: number;
  /** Server-side lock_timeout / statement_timeout inside the refresh transaction. */
  refreshLockTimeoutMs?: number;
}

type Sql = postgres.Sql;

interface Row {
  key_id: number;
  token_ct: Buffer;
  version: string | number; // bigint arrives as a string
  expires_at: Date;
}

// The connection is gone: postgres.js codes, Node socket errnos, and the SQLSTATEs
// with which the server ends a session (class 08, 57P01-57P03).
const CONNECTION_LOST_CODES = new Set([
  "CONNECT_TIMEOUT",
  "CONNECTION_CLOSED",
  "CONNECTION_ENDED",
  "CONNECTION_DESTROYED",
  "ECONNREFUSED",
  "ECONNRESET",
  "ENOTFOUND",
  "EAI_AGAIN",
  "ETIMEDOUT",
  "EPIPE",
  "EHOSTUNREACH",
  "ENETUNREACH",
  "57P01", // admin_shutdown
  "57P02", // crash_shutdown
  "57P03", // cannot_connect_now
]);
// The connection works but cannot serve us right now.
const OVERLOADED_SQLSTATES = new Set([
  "53300", // too_many_connections
  "25006", // read_only_sql_transaction: we reached a demoted primary
  "57014", // statement timeout
  "55P03", // lock timeout
]);

function errorCode(e: unknown): string | null {
  const code = typeof e === "object" && e !== null ? (e as { code?: unknown }).code : undefined;
  return typeof code === "string" ? code : null;
}

function isConnectionLost(e: unknown): boolean {
  if (e instanceof AggregateError) return e.errors.some(isConnectionLost);
  const code = errorCode(e);
  return code !== null && (CONNECTION_LOST_CODES.has(code) || code.startsWith("08"));
}

/** True for errors that mean the store is unreachable or overloaded. Anything else
 *  (42P01 missing table, a type error) is a bug and must surface, not read as
 *  "logged out". */
export function isUnavailableError(e: unknown): boolean {
  if (isStoreUnavailable(e) || isConnectionLost(e)) return true;
  const code = errorCode(e);
  return code !== null && OVERLOADED_SQLSTATES.has(code);
}

function unavailable(e: unknown): StoreUnavailableError {
  return e instanceof StoreUnavailableError
    ? e
    : new StoreUnavailableError(`session store unavailable: ${(e as Error)?.message ?? e}`, {
        cause: e,
      });
}

/** Reject with StoreUnavailableError if `p` has not settled within ms. While the
 *  server is unreachable the driver keeps reconnecting and a query would wait for
 *  it indefinitely; every caller-facing operation is bounded by this instead. (The
 *  query itself stays queued and runs on reconnect; every statement here is
 *  idempotent or CAS-guarded, so a late run is harmless.) */
function within<T>(p: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new StoreUnavailableError("session store timed out")), ms);
  });
  return Promise.race([p, timeout]).finally(() => clearTimeout(timer));
}

/** `p`'s value, or undefined if it has not settled within ms. */
function settleWithin<T>(p: Promise<T>, ms: number): Promise<T | undefined> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<undefined>((r) => {
    timer = setTimeout(() => r(undefined), ms);
  });
  return Promise.race([p, timeout]).finally(() => clearTimeout(timer));
}

const delay = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));
const READ_BACKOFF_MS = [100, 300, 700];
// Server-side bounds inside the refresh transaction (spec §3.4).
const REFRESH_LOCK_TIMEOUT_MS = 8000;
// Added to the sum of the refresh's own bounds for the client-side deadline: the
// UPDATE + COMMIT under a held row lock, and timer slop on a loaded host.
const REFRESH_DEADLINE_SLACK_MS = 2000;
// Sign-in may wait a little longer than a read before it reports failure.
const CREATE_BUDGET_FACTOR = 2;

export class PgSessionStore implements SessionStore {
  readonly mode = "pg" as const;
  readonly sql: Sql;
  private readonly keys: KeyRing;
  private readonly staleMaxMs: number;
  private readonly readBudgetMs: number;
  private readonly touchIntervalS: number;
  private readonly keycloakTimeoutMs: number;
  private readonly refreshLockTimeoutMs: number;
  /** Client-side bound on a whole refresh transaction (withRefreshLock). */
  readonly refreshDeadlineMs: number;
  readonly l1: StaleReadCache;
  readonly pending: PendingBuffer;

  constructor(opts: PgStoreOptions) {
    this.keys = opts.keys;
    this.staleMaxMs = (opts.staleMaxS ?? 600) * 1000;
    this.readBudgetMs = opts.readBudgetMs ?? 1500;
    this.keycloakTimeoutMs = opts.keycloakTimeoutMs ?? 5000;
    this.refreshLockTimeoutMs = opts.refreshLockTimeoutMs ?? REFRESH_LOCK_TIMEOUT_MS;
    // Taking a connection (read budget) + waiting for the row lock + the Keycloak
    // call + slack. Past this the connection is presumed dead (a primary gone
    // without a RST hangs every statement until TCP gives up, ~15 min).
    this.refreshDeadlineMs =
      this.readBudgetMs + this.refreshLockTimeoutMs + this.keycloakTimeoutMs + REFRESH_DEADLINE_SLACK_MS;
    this.touchIntervalS = opts.touchIntervalS ?? 300;
    this.l1 = new StaleReadCache(opts.l1Max ?? 20_000);
    this.pending = new PendingBuffer({
      execute: (key, op) => this.applyPending(key, op),
      maxAgeMs: (opts.pendingMaxAgeS ?? 600) * 1000,
    });
    const multiHost = /^[^/]*\/\/[^/]*,/.test(opts.url);
    this.sql = postgres(opts.url, {
      max: opts.poolMax ?? 5,
      idle_timeout: 30,
      connect_timeout: opts.connectTimeoutS ?? 2,
      max_lifetime: 1800,
      prepare: true,
      // No array types are used. With the default (true) every new connection first
      // runs a pg_type lookup whose promise postgres.js 3.4 never handles: a
      // connection reset during it (failover) is an unhandled rejection, which
      // crashes the Node process.
      fetch_types: false,
      onnotice: () => {},
      // Reconnect delay after failed attempts, seconds. The driver default grows to
      // 20 s, which would keep every replica on "auth unknown" for up to 20 s after
      // a 30 s failover has already ended; cap it at ~2 s.
      backoff: (retries: number) => (0.5 + Math.random() / 2) * Math.min(0.1 * 2 ** retries, 2),
      connection: {
        application_name: "mate-web",
        statement_timeout: 2000,
        lock_timeout: 1000,
        idle_in_transaction_session_timeout: 15000,
      },
      ...(multiHost ? { target_session_attrs: "read-write" as const } : {}),
    });
  }

  // --- reads -------------------------------------------------------------------

  /** Decrypt a row; null when the tag fails (tampered/corrupt). Throws
   *  SessionKeyUnavailableError for a key id this replica lacks. */
  private toSession(hash: Buffer, row: Row): StoredSession | null {
    let token: JWT | null;
    try {
      token = open(this.keys, row.key_id, hash, row.token_ct);
    } catch (e) {
      if (e instanceof SessionKeyUnavailableError) {
        console.error(`[session] key_id ${e.keyId} not configured`);
      }
      throw e;
    }
    if (!token) {
      console.warn("[session] stored session failed to decrypt; treating it as no session");
      return null;
    }
    return { token, version: Number(row.version), expiresAtMs: row.expires_at.getTime() };
  }

  private async selectRow(hash: Buffer): Promise<Row | null> {
    const rows = await this.sql<Row[]>`
      SELECT key_id, token_ct, version, expires_at FROM web_sessions
       WHERE sid_hash = ${hash} AND expires_at > now()`;
    return rows[0] ?? null;
  }

  /** Apply this replica's own pending write so reads see it (read-your-writes). */
  private overlay(key: string, s: StoredSession | null): StoredSession | null {
    const op = this.pending.peek(key);
    if (!op) return s;
    if (op.kind === "delete") return null;
    if (!s) return null;
    if (op.kind === "touch") return { ...s, expiresAtMs: Math.max(s.expiresAtMs, op.expiresAtMs) };
    if (op.expectedVersion !== s.version) return s; // another replica already moved on
    return { token: op.token, version: s.version, expiresAtMs: s.expiresAtMs };
  }

  async read(sid: string): Promise<StoredSession | null> {
    if (!isValidSid(sid)) return null;
    const hash = sidHash(sid);
    const key = hash.toString("hex");
    if (this.pending.peek(key)?.kind === "delete") return null;

    const started = Date.now();
    let lastError: unknown;
    for (let attempt = 0; ; attempt++) {
      const left = this.readBudgetMs - (Date.now() - started);
      try {
        const row = await within(this.selectRow(hash), Math.max(1, left));
        const session = row ? this.toSession(hash, row) : null;
        if (session) this.l1.set(key, session);
        else this.l1.delete(key);
        return this.overlay(key, session);
      } catch (e) {
        if (!isUnavailableError(e)) throw e;
        lastError = e;
      }
      // The store did not answer: a recent copy beats "auth unknown".
      const cached = this.l1.get(key, this.staleMaxMs);
      if (cached) return this.overlay(key, cached);
      if (lastError instanceof SessionKeyUnavailableError) throw lastError; // config, not a blip
      const wait = READ_BACKOFF_MS[attempt];
      if (wait === undefined || Date.now() - started + wait >= this.readBudgetMs) break;
      await delay(wait * (0.75 + Math.random() * 0.5));
    }
    throw unavailable(lastError);
  }

  staleRead(sid: string): StoredSession | null {
    if (!isValidSid(sid)) return null;
    const key = sidHash(sid).toString("hex");
    if (this.pending.peek(key)?.kind === "delete") return null;
    const cached = this.l1.get(key, this.staleMaxMs);
    return cached ? this.overlay(key, cached) : null;
  }

  // --- writes ------------------------------------------------------------------

  async create(sid: string, token: JWT, ttlSeconds: number): Promise<void> {
    if (!isValidSid(sid)) throw new Error("invalid session id");
    const hash = sidHash(sid);
    const { keyId, ct } = seal(this.keys, hash, token);
    const userSub = typeof token.sub === "string" ? token.sub : null;
    let expiresAt: Date;
    try {
      const rows = await within(
        this.sql<{ expires_at: Date }[]>`
          INSERT INTO web_sessions (sid_hash, user_sub, key_id, token_ct, version, expires_at)
          VALUES (${hash}, ${userSub}, ${keyId}, ${ct}, 1, now() + make_interval(secs => ${ttlSeconds}))
          RETURNING expires_at`,
        this.readBudgetMs * CREATE_BUDGET_FACTOR,
      );
      expiresAt = rows[0].expires_at;
    } catch (e) {
      throw isUnavailableError(e) ? unavailable(e) : e;
    }
    this.l1.set(hash.toString("hex"), { token, version: 1, expiresAtMs: expiresAt.getTime() });
  }

  async touch(sid: string, ttlSeconds: number): Promise<void> {
    if (!isValidSid(sid)) return;
    const hash = sidHash(sid);
    const key = hash.toString("hex");
    const threshold = Math.max(0, ttlSeconds - this.touchIntervalS);
    // Skip the round trip while this replica's copy is fresh enough.
    const cached = this.l1.get(key, this.staleMaxMs);
    if (cached && cached.expiresAtMs >= Date.now() + threshold * 1000) return;
    try {
      // SKIP LOCKED: a refresh holding the row extends the expiry itself; never wait.
      // Never inserts, so a session deleted elsewhere stays deleted.
      const rows = await within(
        this.sql<{ expires_at: Date }[]>`
          UPDATE web_sessions
             SET expires_at = GREATEST(expires_at, now() + make_interval(secs => ${ttlSeconds})),
                 updated_at = now()
           WHERE sid_hash = (
             SELECT sid_hash FROM web_sessions
              WHERE sid_hash = ${hash} AND expires_at > now()
                AND expires_at < now() + make_interval(secs => ${threshold})
                FOR UPDATE SKIP LOCKED)
          RETURNING expires_at`,
        this.readBudgetMs,
      );
      if (rows[0] && cached) {
        this.l1.set(key, { ...cached, expiresAtMs: rows[0].expires_at.getTime() });
      }
    } catch (e) {
      if (isUnavailableError(e)) {
        this.pending.touch(key, Date.now() + ttlSeconds * 1000);
        return;
      }
      console.error("[session] touch failed:", e);
    }
  }

  /** CAS write of a new token over `expectedVersion`. Returns the new version, or
   *  null when the row is gone or another write already bumped the version. */
  private async casReplace(
    db: Sql | postgres.TransactionSql,
    hash: Buffer,
    next: JWT,
    expectedVersion: number,
    ttlSeconds: number,
  ): Promise<{ version: number; expiresAtMs: number } | null> {
    const { keyId, ct } = seal(this.keys, hash, next);
    const rows = await db<{ version: string; expires_at: Date }[]>`
      UPDATE web_sessions
         SET key_id = ${keyId}, token_ct = ${ct}, version = version + 1, updated_at = now(),
             expires_at = GREATEST(expires_at, now() + make_interval(secs => ${ttlSeconds}))
       WHERE sid_hash = ${hash} AND version = ${expectedVersion}
      RETURNING version, expires_at`;
    const row = rows[0];
    return row ? { version: Number(row.version), expiresAtMs: row.expires_at.getTime() } : null;
  }

  /**
   * Run `fn` holding the session row's lock (`SELECT ... FOR UPDATE` in a
   * transaction), so one replica at a time refreshes a session; the others wait,
   * then see the refreshed row and adopt it. Errors:
   * - StoreUnavailableError when the lock cannot be taken (DB down: the caller
   *   takes the degraded path);
   * - RefreshCommitError when `fn` obtained a new token (called `commit`) but it
   *   did not become durable (commit or COMMIT failed, the connection died, or
   *   the deadline passed): it carries the token, which must be buffered, not
   *   fetched from Keycloak a second time;
   * - anything `fn` throws, unchanged.
   * The whole transaction is bounded client-side by `refreshDeadlineMs`. Once `fn`
   * runs (it may be waiting for Keycloak), a failure of the transaction waits for
   * fn's outcome before deciding: plain "unavailable" only when no token was
   * obtained.
   */
  async withRefreshLock<T>(
    sid: string,
    fn: (cur: StoredSession | null, commit: RefreshCommit) => Promise<T>,
    ttlSeconds: number = 24 * 60 * 60,
  ): Promise<T> {
    if (!isValidSid(sid)) return fn(null, () => Promise.reject(new Error("invalid session id")));
    const hash = sidHash(sid);
    const key = hash.toString("hex");
    const st: {
      base: StoredSession | null;
      committed: { next: JWT; version: number; expiresAtMs: number } | null;
      /** The token fn asked to commit (Keycloak already answered). */
      grant: JWT | null;
      /** fn's settled outcome, once fn has been called. */
      fnOutcome: Promise<{ ok: true; value: T } | { ok: false; error: unknown }> | null;
      begun: boolean;
      abandoned: boolean;
      lost: boolean;
      /** We gave up on this transaction: it must not start fn or write anything. */
      dead: boolean;
      /** The driver connection the transaction runs on (to terminate it). */
      conn: { terminate(): void } | null;
    } = {
      base: null,
      committed: null,
      grant: null,
      fnOutcome: null,
      begun: false,
      abandoned: false,
      lost: false,
      dead: false,
      conn: null,
    };
    const gone = () => new StoreUnavailableError("session store: refresh transaction abandoned");

    const body = async (tx: postgres.TransactionSql): Promise<T> => {
      // BEGIN ran late (the server came back after we gave up): do nothing.
      if (st.abandoned) throw new StoreUnavailableError("refresh lock abandoned");
      st.begun = true;
      // `onexecute` (postgres.js 3.4.x, version pinned) hands us the connection, so
      // a transaction past its deadline can be terminated instead of left queued.
      const onexecute = (c: { terminate(): void }) => ((st.conn = c), true);
      await tx.unsafe(`SET LOCAL lock_timeout = '${this.refreshLockTimeoutMs}ms'`, [], {
        onexecute,
      } as postgres.UnsafeQueryOptions);
      await tx.unsafe(`SET LOCAL statement_timeout = '${this.refreshLockTimeoutMs}ms'`);
      const rows = await tx<Row[]>`
        SELECT key_id, token_ct, version, expires_at FROM web_sessions
         WHERE sid_hash = ${hash} AND expires_at > now() FOR UPDATE`;
      const cur = rows[0] ? this.toSession(hash, rows[0]) : null;
      st.base = cur;
      // The lock came back after we gave up: never start a refresh nobody awaits
      // (it would redeem the refresh token behind the degraded path's back).
      if (st.dead) throw gone();
      const commit: RefreshCommit = async (next) => {
        if (!cur) throw new Error("commit without a session row");
        st.grant = next;
        if (st.dead) throw new RefreshCommitError(next, cur.version, { cause: gone() });
        let out: { version: number; expiresAtMs: number } | null;
        try {
          out = await this.casReplace(tx, hash, next, cur.version, ttlSeconds);
        } catch (e) {
          if (!isUnavailableError(e)) throw e;
          throw new RefreshCommitError(next, cur.version, { cause: e });
        }
        // Cannot happen while we hold the row lock; a bug if it does.
        if (!out) throw new Error("refresh commit lost its CAS under the row lock");
        st.committed = { next, ...out };
      };
      const running = fn(cur, commit);
      st.fnOutcome = running.then(
        (value) => ({ ok: true as const, value }),
        (error: unknown) => ({ ok: false as const, error }),
      );
      return running;
    };

    const tx = this.sql.begin(
      (sql) =>
        new Promise<T>((resolve, reject) => {
          // postgres.js 3.4 writes ROLLBACK/COMMIT to the socket after the body
          // settles; when the connection died meanwhile that write dereferences a
          // null socket and throws an uncaught TypeError (process crash). So once
          // the connection is lost, the body never settles: `begin` has already
          // rejected (CONNECTION_CLOSED) and the server rolled back by itself.
          body(sql).then(
            (v) => (st.lost ? undefined : resolve(v)),
            (e: unknown) => {
              const cause = e instanceof RefreshCommitError ? e.cause : e;
              if (st.lost || isConnectionLost(cause)) {
                st.lost = true;
                return;
              }
              reject(e);
            },
          );
        }),
    );
    tx.catch((e: unknown) => {
      if (isConnectionLost(e)) st.lost = true;
    });
    // Taking the lock needs a connection: bound that by the read budget. The whole
    // transaction is bounded by the deadline: server-side timeouts cannot fire on
    // a server that vanished without a RST, and TCP would wait ~15 min.
    let timer: ReturnType<typeof setTimeout> | undefined;
    let deadlineTimer: ReturnType<typeof setTimeout> | undefined;
    const notBegun = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        if (st.begun) return;
        st.abandoned = true;
        reject(new StoreUnavailableError("session store: refresh lock not acquired in time"));
      }, this.readBudgetMs);
    });
    const deadline = new Promise<never>((_, reject) => {
      deadlineTimer = setTimeout(() => {
        // The connection is presumed dead: nothing may settle the body onto it
        // (no ROLLBACK/COMMIT writes), and its queued statements are failed.
        st.dead = true;
        st.lost = true;
        st.conn?.terminate();
        reject(new StoreUnavailableError("session store: refresh transaction past its deadline"));
      }, this.refreshDeadlineMs);
    });

    let result: T;
    try {
      result = (await Promise.race([tx, notBegun, deadline])) as T;
    } catch (e) {
      st.dead = true; // fn must not start, and commit must not write, from now on
      if (!isUnavailableError(e)) throw e;
      if (st.fnOutcome) {
        // fn has run and may still be waiting for Keycloak: its grant decides. A
        // token Keycloak issued must be buffered, never redeemed a second time.
        const outcome = await settleWithin(st.fnOutcome, this.keycloakTimeoutMs + REFRESH_DEADLINE_SLACK_MS);
        const grant = st.committed?.next ?? st.grant;
        if (grant && st.base) throw new RefreshCommitError(grant, st.base.version, { cause: e });
        if (outcome?.ok) {
          // fn needed no write (adopted a fresher row, Keycloak transient): its answer stands.
          if (st.base) this.l1.set(key, st.base);
          return outcome.value;
        }
        if (outcome && !isUnavailableError(outcome.error)) throw outcome.error;
      }
      throw unavailable(e);
    } finally {
      clearTimeout(timer);
      clearTimeout(deadlineTimer);
    }
    if (st.committed) {
      const { next, version, expiresAtMs } = st.committed;
      this.l1.set(key, { token: next, version, expiresAtMs });
    } else if (st.base) {
      this.l1.set(key, st.base);
    } else {
      this.l1.delete(key);
    }
    return result;
  }

  bufferReplace(sid: string, next: JWT, expectedVersion: number, ttlSeconds: number): void {
    if (!isValidSid(sid)) return;
    this.pending.replace(sidHash(sid).toString("hex"), next, expectedVersion, ttlSeconds);
  }

  async delete(sid: string): Promise<void> {
    if (!isValidSid(sid)) return;
    const hash = sidHash(sid);
    const key = hash.toString("hex");
    this.l1.delete(key);
    try {
      await within(this.sql`DELETE FROM web_sessions WHERE sid_hash = ${hash}`, this.readBudgetMs);
    } catch (e) {
      if (isUnavailableError(e)) {
        this.pending.delete(key);
        return;
      }
      console.error("[session] delete failed:", e);
    }
  }

  async sweepExpired(batch: number, maxBatches: number): Promise<number> {
    let total = 0;
    for (let i = 0; i < maxBatches; i++) {
      const res = await this.sql`
        DELETE FROM web_sessions WHERE sid_hash IN (
          SELECT sid_hash FROM web_sessions
           WHERE expires_at < now() - interval '1 hour' LIMIT ${batch})`;
      total += res.count;
      if (res.count < batch) break;
    }
    return total;
  }

  private async applyPending(key: string, op: PendingOp): Promise<"done" | "retry"> {
    const hash = Buffer.from(key, "hex");
    try {
      if (op.kind === "delete") {
        await within(this.sql`DELETE FROM web_sessions WHERE sid_hash = ${hash}`, this.readBudgetMs);
      } else if (op.kind === "touch") {
        await within(
          this.sql`
            UPDATE web_sessions
               SET expires_at = GREATEST(expires_at, ${new Date(op.expiresAtMs)}), updated_at = now()
             WHERE sid_hash = ${hash} AND expires_at > now()`,
          this.readBudgetMs,
        );
      } else {
        const out = await within(
          this.casReplace(this.sql, hash, op.token, op.expectedVersion, op.ttlSeconds),
          this.readBudgetMs,
        );
        if (!out) console.warn("[session] buffered token write superseded by a newer one; dropped");
        else this.l1.set(key, { token: op.token, ...out });
      }
      return "done";
    } catch (e) {
      if (isUnavailableError(e)) return "retry";
      throw e;
    }
  }

  async close(timeoutMs: number): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    await this.pending.drain(timeoutMs);
    await this.sql.end({ timeout: Math.max(0, (deadline - Date.now()) / 1000) });
  }
}
