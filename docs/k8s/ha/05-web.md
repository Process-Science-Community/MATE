# 05 – Web (Next.js) full HA

Track: `apps/web` on the Uni Münster cluster. Scope: running at least 2 web replicas with zero downtime through rolling deploys, pod kills, node drains and a Patroni failover of about 30 s.
Status: spec, nothing implemented. Branch `k8s/ha-foundation`. Evidence lines are from the tree at `522ff23`.
Builds on the earlier sizing (`scratchpad/sizing.json`, element 3, plus the critic's corrections in element 6). Everything that sizing deferred is **in scope** here: the cross-replica refresh lock, moving security headers into Next, and session continuity.

---

## 1. Goal & non-goals

**Goal.** `web` runs as at least 2 identical, stateless replicas built from one image for staging and prod. These events must cause no logout, no 5xx and no blank page for a signed-in user:

| Event | Required behaviour |
|---|---|
| Rolling deploy of web (`maxUnavailable: 0`) | No 5xx and no `ChunkLoadError` for open tabs. |
| `kubectl delete pod` / node drain | Readiness drops before the process stops. In-flight requests finish. |
| Patroni switchover or failover (≤ 30 s, primary unreachable) | **No user is logged out.** At worst `/api/auth/session` answers 503 (auth unknown) for the length of the gap. |
| Keycloak pod restart while a token is being refreshed | No `RefreshAccessTokenError`. The refresh is retried. |
| Two replicas refreshing the same session at the same moment | Exactly one Keycloak `refresh_token` grant per session per rotation. Both replicas end up with the same token. |
| Mixed-version window (old and new web pods; web N with api N±1) | Static chunks of both builds are served. Panels keep working. |

**Non-goals.**
- SSE resume (`Last-Event-ID`) in `apps/web/lib/ws.ts`. The events/bus track owns it. §4.6 lists only what web needs from that track.
- Keycloak HA itself, Istio Gateway/VirtualService authoring, and Patroni. Those belong to other tracks. §4 states the exact contract web needs from each.
- Making module panel bundles. The images track bakes them into the api image. Web only stops producing them at container start (§3.7).
- Redis or any non-Postgres store (decision D10).
- Changing the Auth.js major version, the cookie names, or the session lifetime (24 h).

---

## 2. Current behaviour (evidence)

### 2.1 Sessions
- `apps/web/lib/session-store.ts:11-12` says: "Single-instance only: a horizontally scaled deployment would need a shared store". `:19` sets `DIR = process.env.SESSION_STORE_DIR`. `:22` sets `sessionStoreEnabled = Boolean(DIR)`.
- `putSession` (`:32-43`) writes **plaintext** JSON holding the Keycloak access and refresh tokens to `<sid>.json` with mode 0600 (tmp file, then rename). It does this on **every** encode. The comment at `:36-39` says last-writer-wins.
- `readSession` (`:57-81`) returns `null` for missing, unparsable or expired entries. Expired files are evicted lazily (`:77`), and there is no sweep.
- `apps/web/auth.ts:313-328`: when the store is enabled, `jwt.encode` creates a sid (`randomBytes(32)` hex) if the token has none and calls `putSession`. `jwt.decode` returns `readSession(sid)`. The cookie value is the sid.
- `docker-compose.prod.yml:114-125` sets `SESSION_STORE_DIR=/app/sessions` (bind mount `./data/web-sessions`). The comment there says the Safari chunked-cookie login loop is why the store exists: "DO NOT unset again without re-testing login in Safari".
- Auth.js runs `next-auth@5.0.0-beta.25` with `@auth/core@0.37.2` (`pnpm-lock.yaml:221,3209`). `node_modules` is **not installed** in this checkout, so the following is recalled, not read: in the JWT strategy the session action calls `jwt.decode`, and if that returns null **or throws** it logs `JWTSessionError` and appends `sessionStore.clean()` cookies, which deletes the session cookie. It calls `jwt.encode` on every successful session read. Step W0 (§5) confirms this with a test against the real library.

### 2.2 Session consumers (callers of the contract)
- Route: `app/api/auth/[...nextauth]/route.ts:1-3` re-exports `handlers`. This is the only Auth.js entry point.
- `auth()` server callers: `app/(platform)/layout.tsx:32-40` (redirects to `/login` when there is no session or when `error === "RefreshAccessTokenError"`), `app/(auth)/login/page.tsx:26-35`, `app/not-found.tsx:18-20`, `lib/api-server.ts:14-18`, `app/api/account/sign-in-methods/route.ts:16`, `.../[id]/route.ts:20`, `.../[id]/connect/route.ts:33`.
- `readRefreshTokens` (`auth.ts:285-300`) and `app/logout/route.ts:24-67`: logout reads the refresh token, deletes the store entry, ends the Keycloak SSO session, and expires the cookies.
- Browser:
  - `lib/api.ts:191-243` (`fetchSession` and `cachedSession`): any non-OK response becomes `SESSION_FETCH_FAILED` ("auth unknown", never signs out). The session is cached for 5–60 s.
  - `attachAuth` (`lib/api.ts:323-344`) calls `logoutToLogin()` when the session has no access token.
  - `components/providers.tsx:38` sets `SessionProvider refetchInterval={240}`.
  - `components/session-guard.tsx:18-37` acts only on `RefreshAccessTokenError`.
  - `components/server-state-sync.tsx:18-20` keys hydration on `status === "authenticated"` and `session.user.email`.
  - `components/user-menu.tsx:27` and `app/(platform)/profile/page.tsx:20` also read the session.
- `middleware.ts:10-31` (Edge) checks only that the cookie is present. `PUBLIC_PATHS = ["/login", "/logout", "/api/auth"]`.

### 2.3 Token refresh
- `auth.ts:187-199`: `inflightRefreshes` dedupes refreshes in-process, keyed by refresh token. The comment at `:185-186` says multi-instance setups rely on Keycloak `refreshTokenMaxReuse`.
- `auth.ts:201-236` `doRefreshAccessToken`: the Keycloak fetch has **no timeout**. **Any** failure sets `error: "RefreshAccessTokenError"`: non-OK status at `:222`, network error at `:233`. That forces a re-login, so a Keycloak rolling restart or a 502 at the token boundary logs the user out today.
- `auth.ts:424-428`: the `jwt` callback refreshes when `now >= expiresAt - 30`.

### 2.4 API base and build
- `lib/api.ts:28-34`: `PUBLIC_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000"`, inlined at build time. Browser paths that use `apiBase()`: `:357` (`authedFetch`), `:463` (XHR upload), `:527` (URL builder). `lib/ws.ts` goes through `rawFetch`. `lib/module-panels.tsx:76` already uses a relative `/api/v1/...` path.
- `Dockerfile:17-18` sets `ARG NEXT_PUBLIC_API_URL=http://localhost:8000`. `docker-compose.prod.yml:87,89` bakes in `https://mate.uni-muenster.de`. The image is therefore tied to one host.
- Dev setups set the URL explicitly: `.env.example:5`, `apps/web/.env.local.example:7`, `scripts/lite.sh:51`, `docker-compose.yml:252,267`.

### 2.5 Image
- `Dockerfile:5`: `npm install -g pnpm@latest`, which is unpinned.
- `Dockerfile:9-14`: `pnpm-lock.yaml` is **not copied** and the install uses `--frozen-lockfile=false`, so resolution is not reproducible and the same commit can produce different chunk hashes. The lockfile is `lockfileVersion: '9.0'`.
- The runner (`:38-77`) has no `USER`, so it runs as root. It installs a second bundler in `/opt/ff-bundler` (`:59-66`). `HEALTHCHECK` probes `/processes` (`:69-70`), which middleware redirects to `/login`. The CMD is `sh -c "node bundle-modules.mjs; node server.js"` (`:77`), so `sh` is PID 1 and SIGTERM does not reach Node.
- `HOSTNAME=0.0.0.0` is set only in compose (`docker-compose.yml:261-265`). In Kubernetes, `HOSTNAME` is the pod name.
- `package.json` `build` = `bundle-modules.mjs && next build`.
- `next.config.ts` sets no `headers()`, `deploymentId` or `generateBuildId`.
- The only Server Action is the demo login. There is no ISR or `next/image`, and `apiServer` uses `no-store` (`lib/api-server.ts:31`). The only runtime-writable paths are the session dir, `.next/cache` and `/tmp`.

### 2.6 Headers (Caddy, which goes away)
`infra/caddy/Caddyfile`:
- `:40-43`: HSTS, `nosniff` and `Referrer-Policy` on every response.
- `:114-117`: `Cache-Control: no-store` on every web path except `/_next/static/*` and `/_next/image*`.
- `:129-133`: `X-Frame-Options: SAMEORIGIN` and a report-only CSP on web paths.
- `:24-33`: zstd/gzip compression.
- `:145-147`: pins `X-Forwarded-Proto https` toward web.

### 2.7 Tests and CI
- The web lane (`Makefile:124-126`) runs only `pnpm typecheck` and `bundle-modules.mjs`. There is no web unit-test runner. Playwright exists (`apps/web/e2e`, 2 specs).
- `scripts/ci/plan.py:244-249` routes `apps/web/**` to the `web` lane. `API_DECLARED_INPUTS` (`:41-48`) already lists web files that API tests read.
- Alembic head is `0018_hub_datasets`. The api's `Base.metadata` is used by `tests/conftest.py:65` (`create_all`) and by `db/migrate_to_postgres.py:91`.

---

## 3. Target design

### 3.1 Store modes

`SESSION_STORE` selects the backend. It is read lazily at first use and validated in `instrumentation.ts` at server start. It is never read at build time.

| Mode | When | Cookie value | Server state |
|---|---|---|---|
| `cookie` | Default when neither `SESSION_STORE` nor `SESSION_STORE_DIR` is set: `make dev`, `make lite`, e2e | Auth.js JWE | none (today's dev behaviour) |
| `file` | Default when only `SESSION_STORE_DIR` is set: VM compose until it switches | sid | `<dir>/<sid>.json`, now encrypted (§3.3) |
| `pg` | k8s staging and prod, and the VM before cutover (§3.10) | sid | `web_sessions` row |

In `pg` mode a missing `WEB_SESSION_DATABASE_URL` or `SESSION_ENCRYPTION_KEYS` is a **startup failure**: `instrumentation.ts` throws, `/readyz` never turns 200, and the rollout stalls instead of degrading.

### 3.2 Data model (Postgres DB `mate`, schema `public`)

The api's Alembic migration creates the table so that one tool owns the schema. The DDL below is what Postgres must end up with:

```sql
CREATE TABLE web_sessions (
    sid_hash    bytea        NOT NULL PRIMARY KEY,  -- sha256(utf8(sid)), 32 bytes; the raw sid is never stored
    user_sub    text             NULL,              -- Keycloak `sub`; NULL for demo sessions
    key_id      smallint     NOT NULL,              -- which SESSION_ENCRYPTION_KEYS entry sealed token_ct
    token_ct    bytea        NOT NULL,              -- nonce(12) || AES-256-GCM ciphertext || tag(16)
    version     bigint       NOT NULL DEFAULT 1,    -- bumped on every token_ct change (CAS)
    expires_at  timestamptz  NOT NULL,              -- sliding session expiry
    created_at  timestamptz  NOT NULL DEFAULT now(),
    updated_at  timestamptz  NOT NULL DEFAULT now()
) WITH (fillfactor = 70);                            -- room for HOT updates of expires_at
CREATE INDEX ix_web_sessions_expires_at ON web_sessions (expires_at);
CREATE INDEX ix_web_sessions_user_sub   ON web_sessions (user_sub);
```

Alembic: this table ships in the combined revision `0019_ha_foundation` (spec 01 step F3, §3.6 there is
authoritative). It is the one table with `timestamptz` columns (node writes it); a documented exception to the
naive-UTC rule. The code below is what F3 contains for it:

```python
op.create_table(
    "web_sessions",
    sa.Column("sid_hash", sa.LargeBinary(32), primary_key=True),
    sa.Column("user_sub", sa.String(255), nullable=True),
    sa.Column("key_id", sa.SmallInteger(), nullable=False),
    sa.Column("token_ct", sa.LargeBinary(), nullable=False),
    sa.Column("version", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
)
op.create_index("ix_web_sessions_expires_at", "web_sessions", ["expires_at"])
op.create_index("ix_web_sessions_user_sub", "web_sessions", ["user_sub"])
if op.get_bind().dialect.name == "postgresql":
    op.execute("ALTER TABLE web_sessions SET (fillfactor = 70)")
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mate_web') THEN
          GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE web_sessions TO mate_web;
        END IF;
      END $$;""")
```

- The migration is guarded on the live schema, as 0016 and 0018 are, so it is idempotent. The downgrade drops the table.
- A matching ORM class `WebSession` goes into `apps/api/src/mate/api/db/models.py` (shipped by spec 01 F3). Then `create_all`-based tests and `migrate_to_postgres.py` know about the table. The api uses it only for the user-deletion hook (§4.2).
- **DB role** (infra track creates it): `mate_web LOGIN NOINHERIT CONNECTION LIMIT 30`, with `ALTER ROLE mate_web SET statement_timeout = '5s'`. It has no privileges besides the grant above. The infra role-bootstrap Job runs the same `GRANT` after creating the role, so it does not matter whether the migration or the role comes first.

**Why `sid_hash` and AEAD.** A database dump leaks no usable cookie and no Keycloak tokens. The AAD binds each ciphertext to its own `sid_hash` and `key_id`, so an attacker with table write access cannot copy user A's `token_ct` into their own row. Keys are separate from `AUTH_SECRET`, so rotating `AUTH_SECRET` affects only logins in progress (PKCE, state and nonce cookies, 15 min) and does not log everyone out.

### 3.3 Encryption

- `SESSION_ENCRYPTION_KEYS="<kid>:<base64 32 bytes>[,<kid>:<b64>...]"`, where `kid` is an integer 1..32767. The **first** entry encrypts; every listed key can decrypt.
- Plaintext: UTF-8 JSON `{"v":1,"token":<JWT>}`. The `JWT` type is unchanged and includes `sid`.
- AAD: `"mate.web_session.v1" || u16be(key_id) || sid_hash`.
- Nonce: 12 random bytes per seal. Ciphertext layout: `nonce || ct || tag`.
- Outcomes when opening a row:
  - Unknown `key_id` raises `SessionKeyUnavailableError`. This is treated like an unavailable store (§3.5), not like "logged out", so a pod rolled out without the new key cannot log everyone out. It also logs `[session] key_id N not configured` at error level.
  - A failed auth tag or bad JSON with a known key means "no session" (null), plus a warning log.
- File mode uses the same seal, with `key_id` stored in the file. If `SESSION_ENCRYPTION_KEYS` is unset in file mode, the key is `HKDF-SHA256(AUTH_SECRET, salt="mate.web_session.file", info="v1")` with `kid=0`. Plaintext files from the old format (no `ct` field) are still read once and re-sealed on the next write.
- Adding `SESSION_ENCRYPTION_KEYS` to a file-mode deployment (required before the pg cutover, §3.10) logs nobody out: while `AUTH_SECRET` is set, the `kid=0` key stays in the ring as decrypt-only, and each file is re-sealed under the first listed key on its next write. `kid=0` never seals once explicit keys exist.

**Key rotation (zero downtime):**
1. Deploy with `new,old`. The old key stays readable and new rows use the new key.
2. After 24 h plus 10 min (session TTL plus the maximum pending-write age), deploy with `new` only.

Rows are re-sealed under the active key on every `token_ct` write (refresh).

### 3.4 Store interface and the write model (TypeScript, `apps/web/lib/session/`)

The core rule: **only two code paths ever write `token_ct`**. One is `create` at sign-in. The other is `commit` inside the refresh lock (§3.6). The `encode` on every session read only extends `expires_at`, so a stale replica can never overwrite a newer token.

```ts
// lib/session/types.ts
import type { JWT } from "next-auth/jwt";
export type SessionStoreMode = "cookie" | "file" | "pg";
export interface StoredSession {
  token: JWT;          // decrypted; token.sid === sid
  version: number;     // row version (file mode: always 1)
  expiresAtMs: number;
}
export type RefreshCommit = (next: JWT) => Promise<void>;
export interface SessionStore {
  readonly mode: "file" | "pg";
  /** INSERT a brand-new session. Throws StoreUnavailableError (login then fails visibly and is retried). */
  create(sid: string, token: JWT, ttlSeconds: number): Promise<void>;
  /** null = absent, expired or undecryptable. Throws StoreUnavailableError | SessionKeyUnavailableError
   *  only when neither the DB nor the stale-read cache (§3.5) can answer. */
  read(sid: string): Promise<StoredSession | null>;
  /** Extend expires_at to now+ttl if the stored expiry is older than ttl - SESSION_TOUCH_INTERVAL_S.
   *  Never throws: on failure the touch is buffered. Never resurrects a deleted row. */
  touch(sid: string, ttlSeconds: number): Promise<void>;
  /** Serialise refreshes of one session across all replicas (pg: row lock, file: in-process mutex).
   *  fn sees the CURRENT row (null if deleted or expired); commit() CAS-writes token_ct inside the lock. */
  withRefreshLock<T>(sid: string, fn: (cur: StoredSession | null, commit: RefreshCommit) => Promise<T>): Promise<T>;
  /** Buffered token write for the degraded path (DB down during a refresh). CAS on expectedVersion when flushed. */
  bufferReplace(sid: string, next: JWT, expectedVersion: number, ttlSeconds: number): void;
  /** Never throws; buffered and retried on failure. A pending delete supersedes pending touch or replace. */
  delete(sid: string): Promise<void>;
  /** Delete rows with expires_at < now() - 1 h, in batches. Returns the number of rows deleted. */
  sweepExpired(batch: number, maxBatches: number): Promise<number>;
  /** Flush the pending buffer (bounded by timeoutMs) and close the pool. */
  close(timeoutMs: number): Promise<void>;
}
export function getSessionStore(): SessionStore | null;        // null in cookie mode
export function sessionStoreMode(): SessionStoreMode;
```

```ts
// lib/session/errors.ts
export class StoreUnavailableError extends Error { readonly code = "SESSION_STORE_UNAVAILABLE"; }
export class SessionKeyUnavailableError extends Error { readonly code = "SESSION_KEY_UNAVAILABLE"; }
/** Thrown by withRefreshLock when commit() fails after Keycloak already rotated: carries the new token so the
 *  degraded path buffers it instead of redeeming the refresh token a second time. isStoreUnavailable() is true for it. */
export class RefreshCommitError extends StoreUnavailableError { constructor(readonly next: JWT, readonly baseVersion: number) { super(); } }
export function isStoreUnavailable(e: unknown): e is StoreUnavailableError | SessionKeyUnavailableError;
```

**pg implementation** (`lib/session/pg-store.ts`):
- Driver: `postgres` (porsager), exact version pinned, pure JS, Node runtime only, never imported from `middleware.ts`.
- Pool: `max: WEB_SESSION_DB_POOL_MAX` (default 5), `idle_timeout: 30`, `connect_timeout: 2`, `max_lifetime: 1800`, `prepare: true`.
- Connection parameters: `connection: { application_name: "mate-web", statement_timeout: 2000, lock_timeout: 1000, idle_in_transaction_session_timeout: 15000 }`.
- If the DSN lists several hosts, set `target_session_attrs: "read-write"`.

SQL statements, all with explicit column lists:

```sql
-- create
INSERT INTO web_sessions (sid_hash, user_sub, key_id, token_ct, version, expires_at)
VALUES ($1, $2, $3, $4, 1, now() + make_interval(secs => $5));

-- read  (a plain SELECT; it is not blocked by refresh row locks)
SELECT key_id, token_ct, version, expires_at FROM web_sessions
 WHERE sid_hash = $1 AND expires_at > now();

-- touch (skips if a refresh holds the row; never inserts)
UPDATE web_sessions SET expires_at = GREATEST(expires_at, now() + make_interval(secs => $2)), updated_at = now()
 WHERE sid_hash = (SELECT sid_hash FROM web_sessions WHERE sid_hash = $1 FOR UPDATE SKIP LOCKED);

-- refresh lock (inside sql.begin; SET LOCAL lock_timeout = '8s', statement_timeout = '8s')
SELECT key_id, token_ct, version, expires_at FROM web_sessions
 WHERE sid_hash = $1 AND expires_at > now() FOR UPDATE;

-- commit (inside the same transaction) and the bufferReplace flush (own statement)
UPDATE web_sessions SET key_id = $2, token_ct = $3, version = version + 1, updated_at = now(),
       expires_at = GREATEST(expires_at, now() + make_interval(secs => $4))
 WHERE sid_hash = $1 AND version = $5 RETURNING version;

-- delete
DELETE FROM web_sessions WHERE sid_hash = $1;

-- sweep (each replica, every SESSION_SWEEP_INTERVAL_S ± 50 % jitter; idempotent, no leader needed)
DELETE FROM web_sessions WHERE sid_hash IN (
  SELECT sid_hash FROM web_sessions WHERE expires_at < now() - interval '1 hour' LIMIT $1);
```

**Classifying errors as `StoreUnavailableError`.** These count as "store unavailable":
- Driver connection errors: `CONNECT_TIMEOUT`, `CONNECTION_CLOSED`, `CONNECTION_ENDED`, `CONNECTION_DESTROYED`, `ECONNREFUSED`, `ECONNRESET`, `ENOTFOUND`, `EAI_AGAIN`, `ETIMEDOUT`.
- SQLSTATE class `08`, plus `57P01`, `57P02`, `57P03`, `53300`.
- `25006` (read-only transaction, meaning the connection reached a demoted primary).
- `57014` (statement timeout).
- `55P03` (lock timeout).

Anything else (for example `42P01`, missing table) is a bug: it is re-thrown and surfaces as a 500 with a log line. It is never turned into "logged out".

**Pending-write buffer.** One per replica: `Map<sidHashHex, PendingOp>`.
- `PendingOp = {kind: "touch", expiresAt} | {kind: "replace", token, expectedVersion} | {kind: "delete"}`.
- A delete supersedes everything. A replace supersedes a touch.
- A flusher runs every 1 s ± 0.5 s while the buffer is non-empty.
- An op older than `SESSION_PENDING_MAX_AGE_S` (600) is dropped with a log line.
- The buffer is capped at 50 000 entries; when full, touches are dropped first.
- Read-your-writes: `read()` overlays a pending `replace` or `delete` from the same replica.

### 3.5 Failover-safe reads: no logout on a DB blip

Mechanism 1 is a per-replica **stale-read cache** (L1).
- It is an LRU of `sid_hash → {StoredSession, fetchedAtMs}` with at most `SESSION_L1_MAX` (20 000) entries.
- It is written on every successful `read`, `create` and `commit`.
- It is **consulted only when the DB read fails** with `StoreUnavailableError`. Then it serves the entry if `now - fetchedAtMs ≤ SESSION_STALE_MAX_S` (600).
- A healthy DB is always read, so a logout on replica A takes effect on replica B immediately.

Mechanism 2: if the DB read fails and there is no usable L1 entry, `read` retries with jittered backoff (100, 300, 700 ms; budget `SESSION_READ_BUDGET_MS` = 1500) and then throws `StoreUnavailableError`.

Mechanism 3 is the **marker token, so Auth.js never sees a failure** (the core of this section).
- `decode` catches `isStoreUnavailable(e)` and returns a non-null marker: `{ sid, error: "SessionStoreUnavailable" }`.
- Auth.js therefore takes the success path and **does not clear the cookie**.
- The `jwt` callback returns a marker unchanged as its first statement (no refresh attempt).
- `encode` returns `token.sid` for a marker without writing anything.
- The `session` callback copies `error`. It exposes no `accessToken`.

The type changes are additive:

```ts
// auth.ts module augmentation
interface JWT     { error?: "RefreshAccessTokenError" | "SessionStoreUnavailable"; }
interface Session { error?: "RefreshAccessTokenError" | "SessionStoreUnavailable"; }
```

Mechanism 4 is how the HTTP surface maps the marker:
- `app/api/auth/[...nextauth]/route.ts` wraps `GET`.
  - For `/api/auth/session`, if the JSON body has `error === "SessionStoreUnavailable"`, it returns **503** `{"error":"session_store_unavailable"}` with `Retry-After: 2` and `Cache-Control: no-store`, and copies **no** `Set-Cookie`.
  - Every other Auth.js path passes through.
  - `lib/api.ts` `fetchSession` already maps a non-OK response to `SESSION_FETCH_FAILED` (`:214`). It also gets a defensive check: a 200 body with `error === "SessionStoreUnavailable"` also counts as `SESSION_FETCH_FAILED`.
- New `lib/server-auth.ts` (Node only) is used by every server caller in §2.2:

```ts
export type ServerAuth =
  | { kind: "session"; session: Session }        // usable; may still carry RefreshAccessTokenError
  | { kind: "none" }                             // no session → /login
  | { kind: "unavailable" };                     // store or key down → never redirect, never clear cookies
export async function readServerAuth(): Promise<ServerAuth>;
export class SessionUnavailableError extends Error {}   // thrown by apiServer() for "unavailable"
```

Per caller:
- `(platform)/layout.tsx`: `unavailable` renders `<SessionUnavailable />`, a full-page "Mate is briefly unavailable, retrying…" with a client component that calls `router.refresh()` with backoff (2, 4, 8, max 15 s). It does **not** redirect.
- `(auth)/login/page.tsx`: the same component, without the login CTA (the CTA goes through `/login/start`, which wipes cookies and would turn a blip into a real logout).
- `not-found.tsx`: `unavailable` renders the normal 404.
- `lib/api-server.ts`: `unavailable` throws `SessionUnavailableError`. The nearest `error.tsx` shows the retry UI.
- `sign-in-methods` route handlers: `unavailable` returns 503 `Retry-After: 2`.
- `logout/route.ts`: reads through the store (L1 fallback), deletes (buffered on failure), and always expires cookies.
- `attachAuth` and `sessionAfter401` in `lib/api.ts`: `SessionStoreUnavailable` is treated like `SESSION_FETCH_FAILED`, never `logoutToLogin()`.
- `ServerStateSync`: a transient `status: "unauthenticated"` followed by the same `userKey` must **not** re-hydrate over local edits. This needs a guard: re-hydrate only when the userKey changes between two **non-null** values, or on the first non-null value.

Expected failover behaviour, with a 30 s primary gap and 2 replicas:
- Requests whose sid is in the serving replica's L1 (anything that replica served within 10 min) keep working normally, refresh included (§3.6 degraded path).
- Other requests get 503 on `/api/auth/session` (the client treats it as auth unknown) or the retry page on RSC navigations, for at most the gap.
- In both cases the cookie is untouched and the session resumes without user action.
- The api is in the same failover, so api calls fail in that window anyway. The goal is **no logout**, not no errors.

**Writes during failover:**
- `create` (sign-in callback) throws, so Auth.js redirects to `/login?error=…`, which shows "try again". Keycloak shares the Patroni cluster, so sign-in cannot succeed in that window anyway.
- `touch` and `delete` are buffered.
- Refresh follows §3.6.

### 3.6 Cross-replica token refresh

The in-process single-flight is re-keyed from refresh token to **sid** (`Map<sid, Promise<JWT>>`). Then:

```
refreshAccessToken(sid, seen):                       // seen = token from decode (expired or nearly)
  try:
    return store.withRefreshLock(sid, async (cur, commit) => {
      if cur == null:                    return {...seen, error: "RefreshAccessTokenError"}   // logged out elsewhere
      t = cur.token
      if t.error == "RefreshAccessTokenError": return t
      if t.expiresAt && now < t.expiresAt - 30: return t      // another replica already refreshed → adopt
      r = keycloakRefresh(t.refreshToken, timeout = KEYCLOAK_REFRESH_TIMEOUT_MS)   // uses the ROW's RT, not seen's
      switch r.kind:
        "ok":        next = {...t, accessToken, refreshToken: r.refresh ?? t.refreshToken, expiresAt, error: undefined}
                     await commit(next)                       // CAS on cur.version inside the same tx
                     return next
        "rejected":  next = {...t, error: "RefreshAccessTokenError"}; await commit(next); return next
        "transient": return t                                 // keep the expired token; no error flag
    })
  catch isStoreUnavailable:                                    // degraded: DB down (or failed mid-tx)
    base = L1 entry or seen;  r = keycloakRefresh(base.refreshToken)
    "ok"        → next = ...; store.bufferReplace(sid, next, base.version, ttl); return next
    "rejected"  → return base   // unverifiable while the row is unreadable: another replica may have rotated
    "transient" → return base
```

**Keycloak result classification** (`keycloakRefresh`):
- `rejected`: HTTP 400 or 401 with `error ∈ {invalid_grant, invalid_client, unauthorized_client}`.
- `transient`: everything else, i.e. network error, timeout (`KEYCLOAK_REFRESH_TIMEOUT_MS`, 5000), 5xx, 429, a non-JSON body, or 400 with any other error.
- After a transient result, the next refresh attempt for that sid on that replica is suppressed for 2 s, which avoids a hot loop. The browser keeps retrying through its 5 s minimum session TTL (`lib/api.ts:179`) and 401 replay.

**Failure modes:**
- *Patroni failover while the lock is held.* The transaction aborts and the lock is released. If Keycloak had already rotated the token, `commit` throws `StoreUnavailable`, so control drops to the degraded branch. That branch reuses the **already-obtained** `next`: `withRefreshLock` throws `RefreshCommitError(next, cur.version)`, so Keycloak is not called a second time. It buffers `next` with `expectedVersion = cur.version`.
- *Other replicas during that window.* They still hold the old refresh token. Keycloak's `refreshTokenMaxReuse ≥ 1` lets them redeem it. When the buffer flushes, CAS keeps whichever write wins first. Both token sets are valid.
- *Primary gone without a RST (black hole), or the connection lost while Keycloak answers.* No server-side timeout can fire, so the whole refresh transaction has a client-side deadline (`SESSION_READ_BUDGET_MS` + the 8 s lock timeout + `KEYCLOAK_REFRESH_TIMEOUT_MS` + 2 s). Past it, or when the connection drops, `withRefreshLock` waits for the body's Keycloak outcome: a token Keycloak issued comes back as `RefreshCommitError` and is buffered; plain `StoreUnavailable` only when no grant was obtained. The stuck connection is terminated and nothing is written on it afterwards.
- *Pod killed mid-refresh.* The transaction rolls back and the row still has the old refresh token. If Keycloak rotated it, the old one is still reusable (`maxReuse`). The next refresh works.
- *Mixed old/new web versions.* All versions from W2 onward use the same row lock. Pre-W2 code (in-process lock, file store) never shares a table with W2+ code.
- *The connection is held during the Keycloak call* (≤ 5 s): at most 1 connection per refreshing session per replica. Pool max 5 per replica: a burst over 5 waits in the pool up to `connect_timeout` and then degrades. Sizing: 2 refreshes/h per active session.

**Realm requirement** (Keycloak track): `revokeRefreshToken=true`, `refreshTokenMaxReuse=3`, `accessTokenLifespan=900`, `ssoSessionMaxLifespan=86400`, `ssoSessionIdleTimeout ≥ 1800`.

### 3.7 Hostname-agnostic build and image

**API base.**
- `lib/api.ts:29` becomes `PUBLIC_BASE = process.env.NEXT_PUBLIC_API_URL ?? ""`.
- The Dockerfile drops the `NEXT_PUBLIC_API_URL` ARG and ENV.
- `docker-compose.prod.yml` drops `:87,:89`.
- Dev, lite and compose-dev keep setting it explicitly (§2.4), so nothing changes there.
- Production depends on the Istio VirtualService routing `/api/v1/*`, `/health`, `/mcp*` and `/.well-known/oauth-protected-resource` to api on the **same host** (§4.5). CORS is then unused in prod.

**Dockerfile (rewritten):**
- Bases: `node:22.18.0-alpine@sha256:<digest>`, pulled through the Harbor proxy cache (`ARG NODE_IMAGE`).
- Install pnpm with `npm i -g pnpm@10.<x>.<y>`, the exact version that wrote the lockfile, recorded in the root `package.json` as `"packageManager": "pnpm@10.x.y"`.
- `deps` stage: `COPY pnpm-lock.yaml pnpm-workspace.yaml package.json` plus the workspace `package.json` files, then `pnpm install --frozen-lockfile --filter "@mate/web..."`.
- `builder` stage takes `ARG GIT_SHA`, with `ENV NEXT_DEPLOYMENT_ID=$GIT_SHA NEXT_TELEMETRY_DISABLED=1 OUTPUT_FILE_TRACING_ROOT=/repo`. It runs `pnpm run build:next` (new script = `next build`; `build` stays `bundle-modules && next build` for local use). The web image no longer produces panel bundles.
- Static carry-over (§3.8): `COPY apps/web/.static-carry/ /carry/`, then `node scripts/carry-static.mjs --carry /carry --into .next/static --sha $GIT_SHA --keep 5`.
- `runner` stage:
  - `apk add --no-cache tini`.
  - `COPY --chown=0:0` of standalone, `static` and `public`. Files are root-owned and read-only for uid 10001.
  - `ENV NODE_ENV=production HOSTNAME=0.0.0.0 PORT=3000 NEXT_TELEMETRY_DISABLED=1 NEXT_MANUAL_SIG_HANDLE=true`.
  - `USER 10001:10001` (same uid as api, spec 07 §3.4.1).
  - `ENTRYPOINT ["/sbin/tini","--"]`, `CMD ["node","apps/web/server.js"]`.
  - No `HEALTHCHECK`.
  - Label `org.opencontainers.image.revision=$GIT_SHA`.
- A separate target `bundler` keeps today's `/opt/ff-bundler` logic for **VM compose only** (a one-shot `module-bundler` service in `docker-compose.yml`) until the VM runs the api image with baked bundles.

**Writable paths:**
- `emptyDir` at `/app/apps/web/.next/cache` (sizeLimit 256Mi) and `/tmp` (sizeLimit 64Mi). Nothing else is written.
- `NODE_OPTIONS=--max-old-space-size=768` for a 1Gi limit.
- Verify with `docker run --read-only --user 10001:10001 --cap-drop ALL --tmpfs /tmp --tmpfs /app/apps/web/.next/cache`.

**Pod security context** (meets Gatekeeper hardened_default): `runAsNonRoot: true`, `runAsUser: 10001`, `runAsGroup: 10001`, `fsGroup: 10001`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`.

### 3.8 Static-asset version skew

1. **Reproducible chunks.** Frozen lockfile and pinned pnpm (§3.7). `generateBuildId: () => process.env.NEXT_DEPLOYMENT_ID ?? null` in `next.config.ts`. Rebuilding one commit then gives byte-identical `.next/static`; CI checks this by comparing the manifest hash.
2. **`deploymentId: process.env.NEXT_DEPLOYMENT_ID`** in `next.config.ts`. Asset URLs get `?dpl=<sha>`. Next's client router sends `x-deployment-id` on RSC fetches. W6 verifies what Next 15.3.9 does on a mismatch. If it does nothing, items 3–5 are still sufficient.
3. **Union of static files (carry-over).**
   - The CI job extracts `/app/apps/web/.next/static` from the web images currently deployed to staging and prod (the digests in `deploy/components/images/kustomization.yaml` on `main` and on `deploy/prod`, via pinned `crane export`) into `apps/web/.static-carry/`. Because each of those images already carries its predecessors, the union reaches back up to 5 releases on each line.
   - `carry-static.mjs` copies every carried file that is missing from the new build. Content-hashed names never collide, and `/<buildId>/` directories are per build.
   - It writes `.next/static/.releases.json`: `{"releases":[{"sha":"…","files":["chunks/…", …]}, …]}`, newest first.
   - It keeps the **last 5 releases** and deletes files referenced only by older ones. It never deletes a file of the current release.
   - Carrying from the prod digest too means a lagging prod is always covered (§7 risk 6 is closed).
4. **Istio 404 retry on `/_next/static/`** as a safety net for a release outside the carry window: `retries: {attempts: 2, retryOn: "retriable-status-codes", perTryTimeout: 5s}` with `x-envoy-retriable-status-codes: "404"` and the default previous-hosts predicate. Infra track, §4.5.
5. **Client recovery.**
   - A one-shot reload on chunk failure. An inline script in `app/layout.tsx` (next to the existing SW-cleanup script at `:30-47`) listens to `error` and `unhandledrejection`.
   - It matches `ChunkLoadError`, `/Loading (CSS )?chunk .* failed/` and `/Failed to fetch dynamically imported module/`.
   - If `sessionStorage["__ff_chunk_reload_at"]` is unset or older than 60 s, it sets the key and calls `location.reload()`.
   - `app/global-error.tsx` and `app/error.tsx` apply the same check before showing their UI.
6. **HTML is never cached** (`Cache-Control: no-store` on documents, §3.9), so a reload always fetches current HTML.
7. **Cutover.** The last VM release before cutover runs the **Harbor-built image of the same SHA** as the cluster, pulled rather than built on the VM. Chunks are identical across the proxy repoint.
8. **Panel ABI across web/api skew.**
   - `lib/runtime-externals.json` is **additive-only** across adjacent releases.
   - The CI check is spec 06 I8 `scripts/ci/check_externals_growth.py`: it compares with the prod release's source SHA and fails on a removed key unless that key was listed in `runtime-externals.deprecated.json` one release earlier (deprecate, then remove). There is no separate `check_externals_additive.py`.
   - Both images record `GIT_SHA`. `/healthz` reports it.
9. **Server Actions** (demo only): set `NEXT_SERVER_ACTIONS_ENCRYPTION_KEY` from the secret so all replicas agree.

### 3.9 Headers moved from Caddy into Next

`next.config.ts` `headers()`:
```ts
[{ source: "/:path*", headers: [
   { key: "X-Content-Type-Options", value: "nosniff" },
   { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
   { key: "X-Frame-Options", value: "SAMEORIGIN" },
   { key: "Content-Security-Policy-Report-Only", value: CSP_REPORT_ONLY /* byte-identical to Caddyfile:132 */ },
 ]},
 { source: "/((?!_next/static|_next/image).*)", headers: [{ key: "Cache-Control", value: "no-store" }] }]
```

- Next can override `Cache-Control` on page responses. That is acceptable only if what it emits contains `no-store`; dynamic pages already do (`private, no-cache, no-store, …`). `/_next/static/*` must keep `public, max-age=31536000, immutable`.
- The image smoke test (§5 W6) asserts the exact header set per path class: document, `/api/auth/session`, `/logout`, `/healthz`, a `/_next/static` chunk, and `/favicon.ico`.
- HSTS and compression move to the Istio Gateway (infra track). Next's built-in gzip (`compress: true`, the default) stays on as a fallback.
- `X-Forwarded-Proto` pinning is replaced by `AUTH_URL`-pinned `useSecureCookies` (`auth.ts:132`), which already exists, plus the Gateway setting `X-Forwarded-Proto: https`.

### 3.10 Probes, graceful shutdown, deployment

**Probe routes** (Node runtime, `dynamic = "force-dynamic"`, added to `PUBLIC_PATHS` in `middleware.ts`):
- `GET /healthz`: liveness. Always 200 `{"status":"ok","build":"<sha>"}`. No DB, no api.
- `GET /readyz`: 200 when `instrumentation.register()` has finished (config valid, pool object created, **no** DB round trip) and the pod is not draining. 503 otherwise.

**Shutdown** (`instrumentation.ts`, nodejs runtime, `NEXT_MANUAL_SIG_HANDLE=true`). On SIGTERM:
1. Set `draining = true`, so `/readyz` returns 503.
2. Keep serving for `WEB_SHUTDOWN_DELAY_S` (default 10) so endpoints and Envoy drop the pod.
3. Stop the sweep timer.
4. `store.close(5000)`, which flushes the pending buffer.
5. `process.exit(0)`.

`terminationGracePeriodSeconds: 30`, **no** preStop hook (the app's own `WEB_SHUTDOWN_DELAY_S` replaces it; spec 07
uses the same values). A second SIGTERM or SIGINT exits immediately.

**Deployment** (`deploy/base/web/`, manifests owned by spec 07 K10 with these values):
- `replicas: 2` (prod overlay may set 3).
- `strategy: RollingUpdate {maxSurge: 1, maxUnavailable: 0}`, `minReadySeconds: 5`.
- `topologySpreadConstraints` on `kubernetes.io/hostname`, `maxSkew: 1`, `ScheduleAnyway`.
- PDB `minAvailable: 1`.
- Probes: startupProbe `/healthz` (period 2, failureThreshold 30); livenessProbe `/healthz` (period 10, timeout 2, failureThreshold 3); readinessProbe `/readyz` (period 5, timeout 2, failureThreshold 2).
- Resources: requests `cpu 250m, memory 512Mi`; limits `cpu 1, memory 1Gi`.
- If Istio injects sidecars, `proxy.istio.io/config: {holdApplicationUntilProxyStarts: true}`.
- **No** session affinity is needed. If someone adds Istio `consistentHash.httpCookie`, it must **not** set `ttl`: with a ttl, Envoy would mint a cookie under the Auth.js session cookie name.

**VM before cutover (session continuity).**
- The VM compose switches to `SESSION_STORE=pg`, pointing at the VM's own Postgres (prod is already Postgres) with the same `SESSION_ENCRYPTION_KEYS` and `AUTH_SECRET` as the cluster.
- A temporary legacy import: when `SESSION_STORE_LEGACY_DIR` is set and pg has no row for a sid, the store reads `<dir>/<sid>.json`, `create`s the row, and unlinks the file. This is removed in the release after 24 h.
- Sessions then travel inside the DB dump or replication. During the cutover write freeze, web writes fail and are buffered, so nobody is logged out (§3.5).

### 3.11 Failure-mode matrix

| Scenario | What happens | Logout? |
|---|---|---|
| Patroni switchover (≤ 30 s) | Reads fall back to L1, otherwise 503 or the retry page. Touches, deletes and refreshes are buffered (§3.5, §3.6). The pool reconnects to the new primary via the primary Service. A `25006` from the old primary counts as unavailable. | No |
| Async-replication rollback of recent commits | A just-created session row can be lost, so the next request finds no session: one re-login for users who signed in during the last seconds before an unplanned failover. A lost refresh write is recovered because the old refresh token is still reusable (`maxReuse`). | Rare, bounded |
| Web pod SIGKILL | The pending buffer is lost (at most 10 min of touches; see the bounds below). | No |
| Web rolling deploy | Readiness drains, static carry plus 404 retry plus reload-once cover chunks. The shared table means no session moves between pods. | No |
| Keycloak restart during a refresh | `transient` → old token kept → retried after 2 s. | No |
| New pod missing a decryption key | `SessionKeyUnavailableError` → marker → 503. Readiness is still OK (deliberate, because the key list is config); the error log and the W7 drill catch it. | No |
| `web_sessions` table missing (migration not run) | `42P01` → 500 and logs. Not masked as a logout. | No (outage) |

Bounds on losing the pending buffer:
- Touches: `expires_at` lags by up to 5 min. Harmless.
- A buffered `replace`: the row keeps an older but still reusable refresh token. Harmless.
- A buffered `delete`: the row survives until expiry, but the cookie is gone and Keycloak's SSO session has ended, so its refresh token is dead.

---

## 4. Public interfaces other tracks depend on

### 4.1 Migration (owner: spec 01 step F3)
- Exact DDL in §3.2. It is part of `0019_ha_foundation` (down_revision `0018_hub_datasets`), together with the
  `WebSession` ORM class. W1 ships no migration.
- ORM `class WebSession(Base)` in `apps/api/src/mate/api/db/models.py` (spec 01 F3), with `__tablename__ = "web_sessions"`, columns as in §3.2, and both indexes declared.
- Expand/contract rule for this table: new columns must be nullable or have a default, and web always uses explicit column lists.

### 4.2 Hook for the api track (optional but specified)
In `services/user_deletion.py:delete_user_and_all_data`, inside the user's deletion transaction, add:
```sql
DELETE FROM web_sessions WHERE user_sub = :sub
```
It is portable SQL, and the table exists on SQLite too. Effect: a deleted user's open browser sessions die within one request.
Admin "sign out everywhere" uses the same statement.

### 4.3 Environment variables (web container)

| Var | Mode | Default | Source |
|---|---|---|---|
| `SESSION_STORE` | all | derived (§3.1) | ConfigMap: `pg` |
| `WEB_SESSION_DATABASE_URL` | pg | – (required) | ExternalSecret. `postgres://mate_web:<pw>@mate-pg:5432/mate?sslmode=<infra>&application_name=mate-web` |
| `WEB_SESSION_DB_POOL_MAX` | pg | `5` | ConfigMap |
| `SESSION_ENCRYPTION_KEYS` | pg (file: optional) | – (required in pg) | ExternalSecret. `kid:base64(32B)[,…]` |
| `SESSION_STALE_MAX_S` | pg | `600` | – |
| `SESSION_READ_BUDGET_MS` | pg | `1500` | – |
| `SESSION_TOUCH_INTERVAL_S` | file, pg | `300` | – |
| `SESSION_PENDING_MAX_AGE_S` | pg | `600` | – |
| `SESSION_SWEEP_INTERVAL_S` | pg | `600` (`0` disables) | – |
| `SESSION_L1_MAX` | pg | `20000` | – |
| `SESSION_STORE_LEGACY_DIR` | pg | unset | VM compose only, temporary |
| `SESSION_STORE_DIR` | file | unset | VM compose (legacy) |
| `KEYCLOAK_REFRESH_TIMEOUT_MS` | all | `5000` | – |
| `WEB_SHUTDOWN_DELAY_S` | all | `10` | ConfigMap |
| `NEXT_DEPLOYMENT_ID` | build arg | – | CI: `$CI_COMMIT_SHA` |
| `NEXT_SERVER_ACTIONS_ENCRYPTION_KEY` | all | unset | ExternalSecret |
| `NEXT_MANUAL_SIG_HANDLE` | image | `true` | Dockerfile |
| `HOSTNAME` | image | `0.0.0.0` | Dockerfile |

Unchanged: `AUTH_SECRET` (must be identical on all replicas and on the VM during the overlap), `AUTH_URL`, `KEYCLOAK_ISSUER`, `KEYCLOAK_INTERNAL_URL`, `KEYCLOAK_CLIENT_ID`, `KEYCLOAK_CLIENT_SECRET`, `KEYCLOAK_IDP_HINT`, `KEYCLOAK_SOCIAL_IDPS`, `INTERNAL_API_URL`.
`NEXT_PUBLIC_API_URL` is **not set** in k8s builds.

### 4.4 From infra and Patroni
- The Service `mate-pg` (Patroni primary only, spec 07 §4.1.1), reachable from web pods on 5432.
- Role `mate_web` (§3.2; created by spec 07's `pg-sync-roles` Job) and its password in Vault at `kv/mate/<env>/web` with keys `WEB_SESSION_DATABASE_URL`, `SESSION_ENCRYPTION_KEYS`, `AUTH_SECRET`, `KEYCLOAK_CLIENT_SECRET`, `NEXT_SERVER_ACTIONS_ENCRYPTION_KEY`, synced by an ExternalSecret through SecretStore `vault-backend`.
- `max_connections` budget: web needs `(replicas + surge) × WEB_SESSION_DB_POOL_MAX`, which is 20 for 3+1. Role connection limit 30.
- Cilium egress for web: api:8000, keycloak:8080, the Patroni primary on 5432, kube-dns on 53. **No** external egress.
- Ingress to web: the Istio gateway only.

### 4.5 From the Istio/ingress track
- Same-host routes: `/api/v1/*`, `/health`, `/mcp`, `/mcp/*` and `/.well-known/oauth-protected-resource` go to api. `/auth/*` goes to keycloak, with the existing admin/master blocks. Landing paths go to landing. Everything else, including `/_next/*`, `/api/auth/*`, `/logout`, `/healthz` and `/readyz`, goes to web:3000.
- The web route sets `X-Forwarded-Proto: https`.
- A `/_next/static/` route with a 404 retry (§3.8 item 4). No retries on other web routes; Auth.js POSTs are not idempotent.
- HSTS `max-age=31536000` and compression at the Gateway.
- `/healthz` and `/readyz` are **not** exposed publicly (exact-match deny on the Gateway).

### 4.6 From the events/bus track (non-goal here)
- `lib/ws.ts` must stay additive-only, because it is a module-SDK alias.
- Web's only requirement: reconnect jitter, so that 2+ web-hosted tabs do not stampede a draining api pod.

### 4.7 From the Keycloak track
- The realm settings in §3.6.
- The client `flows-funds-web` keeps the redirect URIs `<AUTH_URL>/api/auth/callback/keycloak` for both hostnames.
- `KEYCLOAK_INTERNAL_URL=http://keycloak.<ns>.svc:8080/auth/realms/flows-funds`.

### 4.8 From the CI/images track
- The `pg` lane of spec 01 (F1): `make ci-pg` starts `postgres:16` via `scripts/ci/pg_up.sh` and exports
  `MATE_TEST_PG_URL`. W1 adds a node setup step and `pnpm --filter @mate/web test:pg` to that lane; the web PG
  tests create their own database from the migrated template (spec 01 §3.2).
- In the zivgitlab web image job (spec 06 I7/I10): `GIT_SHA` build arg, extraction of the static files of the
  two currently deployed web images (the digests in `deploy/components/images/kustomization.yaml` on `main`
  for staging and on `deploy/prod` for prod) into `apps/web/.static-carry/`, the smoke test (W6), and push to
  Harbor. `apps/web/Dockerfile` itself is owned by spec 06 I7, built to the contract in §3.7.
- The api image bakes `modules/*/.dist`, which web stops producing.

---

## 5. Work breakdown (ordered, PR-sized)

Each PR runs `make check-changed`. Changes under `apps/web/**` select the `web` lane. W1 adds the planner rule that sends `apps/web/lib/session/**` to the PG lane.

**W0. Web unit-test harness and an Auth.js contract probe**
- Files:
  - `apps/web/package.json`: `vitest` pinned exactly as a devDependency; scripts `test` and `test:pg`.
  - `apps/web/vitest.config.ts` with alias `@` → `apps/web`.
  - `Makefile` `ci-web`: add `cd apps/web && pnpm test`.
  - `scripts/ci/plan.py`: no change.
  - `apps/web/lib/session/authjs-contract.test.ts`.
- Test `authjs_clears_cookie_on_null_decode_and_keeps_it_on_marker`: builds a real `NextAuth({...})` with a stub `jwt.encode`/`decode` and calls `handlers.GET` on `/api/auth/session`. It asserts that a null decode emits a clearing `Set-Cookie`, and that a non-null marker token emits **no** clearing cookie and returns the marker's error.
- This pins the behaviour from §2.1 that this design relies on. It fails if an Auth.js upgrade changes the behaviour.
- Verify: `make ci-web`. Measure lane time before and after (CLAUDE.md CI rule).

**W1. Session module and the pg/file stores (no wiring yet)**
- Files:
  - `apps/web/lib/session/{types,errors,crypto,file-store,pg-store,pending,l1,index}.ts`.
  - `postgres` pinned in `apps/web/package.json` and the lockfile.
  - Planner (`scripts/ci/plan.py`, `scripts/ci/test_plan.py`): `apps/web/lib/session/**` and `apps/web/auth.ts` → web lane plus the `pg` lane; `scripts/ci/run_lanes.py` (`pg` lane gains the node setup and `pnpm --filter @mate/web test:pg`).
  - No migration or ORM change: `web_sessions` and `WebSession` ship in spec 01 F3.
- Tests:
  - `crypto.test.ts`: round trip; rejects a ciphertext moved to another sid (AAD); unknown kid raises `SessionKeyUnavailableError`, not null; a tampered tag returns null.
  - `pg-store.pg.test.ts`, against real PG:
    - an expired row reads as null;
    - `touch` never changes `token_ct` and never re-creates a deleted row;
    - a CAS `commit` with a stale version is rejected;
    - `touch` on a row locked by a refresh skips rather than blocks;
    - the sweep deletes only rows older than 1 h past expiry.
  - `pg-store.failover.pg.test.ts`: a local TCP proxy in the test sits between the pool and PG and is cut. Asserts:
    - an L1 hit is served while PG is unreachable;
    - with no L1 entry, the store throws `StoreUnavailableError` within the 1.5 s budget;
    - a buffered touch, delete or replace is flushed after reconnect;
    - a buffered delete wins over a buffered touch.
  - `file-store.test.ts`: a legacy plaintext file is read once and re-sealed.
  - API side: none (F3's `test_0019_roundtrip` and `test_0019_pg_storage_params_and_grant` cover the table and the grant).
- Verify: `make check-changed`, plus `pnpm test:pg` against a local `postgres:16` container.

**W2. Wire Auth.js to the store: marker, refresh coordinator, server-auth helper** (shared-contract change: list callers in the commit)
- Files:
  - `apps/web/auth.ts`: encode/decode per §3.4–3.5; `refreshAccessToken` per §3.6; Keycloak timeout; transient vs rejected.
  - `apps/web/lib/session/refresh.ts`.
  - `apps/web/lib/server-auth.ts`.
  - `apps/web/app/api/auth/[...nextauth]/route.ts` (503 wrapper).
  - `apps/web/app/(platform)/layout.tsx`, `app/(auth)/login/page.tsx`, `app/not-found.tsx`.
  - `lib/api-server.ts`, `lib/api.ts` (`attachAuth`, `sessionAfter401`, `fetchSession`).
  - `app/api/account/sign-in-methods/**`.
  - `app/logout/route.ts`.
  - `components/session-unavailable.tsx` (new).
  - `components/server-state-sync.tsx` (null-transition guard).
  - Delete `lib/session-store.ts`.
- Callers: every file in §2.2.
- Tests:
  - `refresh.pg.test.ts`: two independent store instances, i.e. two pools, act as 2 replicas, against a fake Keycloak (node `http` server enforcing single-use refresh tokens). Asserts:
    - concurrent refresh from both makes exactly one Keycloak call and both return the same `accessToken`;
    - a Keycloak 503 or timeout yields no `RefreshAccessTokenError`;
    - `invalid_grant` is persisted only when the row was not refreshed meanwhile;
    - a DB cut after a Keycloak success buffers the new token and does not call Keycloak a second time.
  - `session-route.test.ts`: real `NextAuth` with the pg store and a PG cut. Asserts:
    - `/api/auth/session` returns 503 with no `Set-Cookie`;
    - once PG is back, the same cookie returns the session.
  - `server-auth.test.ts`: `readServerAuth()` returns `unavailable`, not `none`, when the store is down.
  - `api.test.ts` (browser wrapper, jsdom): a `SessionStoreUnavailable` body never calls `logoutToLogin`.
- Verify:
  - `make lite` (cookie mode, unchanged login).
  - A local `SESSION_STORE=pg` run against compose Postgres: log in, `docker pause` Postgres for 30 s while clicking around, unpause. The session is still alive.
  - Safari login in pg mode, because the cookie stays at 64 bytes.

**W3. Hostname-agnostic base and hardened image**
- Files: `apps/web/lib/api.ts:29`, root `package.json` (`packageManager`), `apps/web/package.json` (`build:next`). `apps/web/Dockerfile` and the compose web/`module-bundler` services are spec 06 I7, built to §3.7 (I7 runs two waves after W3, 00-overview §5, and is reviewed by the web owner). Also: `docker-compose.prod.yml` (drop `NEXT_PUBLIC_API_URL`), `docs/DEPLOY.md`, `README.md:345`, `AGENT.md:88` (the browser calls the API same-origin in prod).
- Tests: no new unit test. Behaviour is protected by the W6 smoke test and by e2e running with `NEXT_PUBLIC_API_URL` unset behind a same-origin proxy.
- Verify:
  - `docker build`, then `docker run --read-only --user 10001:10001 --cap-drop ALL --tmpfs …`.
  - Log in, open a module panel, upload a log; SSE progress arrives.
  - Building twice gives an identical `.next/static` manifest hash.

**W4. Probes, graceful shutdown, instrumentation**
- Files: `apps/web/instrumentation.ts`, `apps/web/lib/lifecycle.ts`, `apps/web/app/healthz/route.ts`, `apps/web/app/readyz/route.ts`, `apps/web/middleware.ts` (`PUBLIC_PATHS`).
- Tests: `lifecycle.test.ts`. After a simulated SIGTERM, `/readyz` returns 503, requests are still served during the delay, and `store.close` runs before exit. Config validation: pg mode with no keys means register throws.
- Verify: `kill -TERM` against the standalone server. Readiness flips within 1 s, the process exits 0 at about 10–12 s, and the pending buffer is flushed (check the PG row's `expires_at`).

**W5. Headers in Next**
- Files: `apps/web/next.config.ts` (`headers()`, `deploymentId`, `generateBuildId`), `infra/caddy/Caddyfile` (remove the duplicated web headers once the VM runs this release; keep HSTS and compression).
- Tests: header assertions live in the W6 smoke test, which runs against the real standalone server. No unit test, which would only restate the config.
- Verify: `curl -I` against each path class (§3.9).

**W6. Skew protection and the image smoke test**
- Files: `apps/web/scripts/carry-static.mjs`, `apps/web/scripts/smoke-image.mjs`, `apps/web/app/layout.tsx` (reload-once script), `app/global-error.tsx`, `app/error.tsx`, `apps/web/.static-carry/.keep` (gitignored contents). Not here: the externals checker (spec 06 I8, `check_externals_growth.py`) and the `.gitlab-ci.yml` web job (spec 06 I10, which calls `carry-static.mjs` and `smoke-image.mjs`).
- Tests:
  - `carry-static.test.ts`: the union keeps every file of the last 5 releases, never deletes a current-release file, and prunes the 6th.
- Smoke test (CI, image job): runs the built image read-only as uid 10001 and asserts:
  - `/healthz` returns 200 with the SHA;
  - the per-path-class header table (§3.9);
  - a chunk from the previous release is served with 200;
  - the server exits 0 on SIGTERM within `WEB_SHUTDOWN_DELAY_S + 5` s.
- Verify on staging: a Playwright loop clicks through pages during `kubectl rollout restart deploy/web`, with zero failed chunk requests and zero reloads beyond the one-shot.

**W7. Web HA e2e spec, staging drill, VM pg switch** (code in wave 12 with K16; the drill runs in wave 17, 00-overview §5)
- Files: `docker-compose.prod.yml` (`SESSION_STORE=pg`, `SESSION_STORE_LEGACY_DIR`), `apps/web/e2e/ha-session.spec.ts`, `docs/k8s/runbooks/web.md`. The `deploy/base/web/*` manifests and overlay patches are spec 07 K10, using the values in §3.10 and §4.3.
- Tests: `ha-session.spec.ts`, run against staging (env-gated; not in the PR lane). Keeps a logged-in page polling and navigating while each of these is triggered:
  - `kubectl rollout restart deploy/web`;
  - `kubectl delete pod` (web);
  - `patronictl switchover`;
  - deleting the primary pod;
  - `kubectl rollout restart` Keycloak.

  For each it asserts that the cookie was never cleared, there was no `/login` navigation, and at most a transient 503 or the retry page appeared.
- Manual checklist: Safari login; university, `?local=1` and social logins; logout ends Keycloak SSO; a 15-minute token boundary with 3 tabs.
- Verify: the drill report is attached to the go/no-go.

**W8. Cleanup** (one release after VM pg plus 24 h)
- Remove `SESSION_STORE_LEGACY_DIR` support and the `bundler` Dockerfile target (once the VM runs the api image with baked bundles).
- Remove the file mode, or keep it only for compose without Postgres. Decide in W8.

---

## 6. SQLite / lite-mode behaviour

- The web app never talks to SQLite. `make dev`, `make lite`, e2e and the API test suite run with `SESSION_STORE` unset, so they stay in **cookie mode**, exactly as today. `scripts/lite.sh` still exports `NEXT_PUBLIC_API_URL`, so the relative base default is not used there.
- The pg store is a **Postgres-only feature**. Documented fallbacks: `cookie` for dev and lite, `file` for single-host compose.
- The Alembic revision creates `web_sessions` on SQLite too, for schema parity and for the §4.2 `DELETE … WHERE user_sub` hook, which is portable SQL. The `fillfactor` and `GRANT` statements run only on Postgres.
- `migrate_to_postgres.py` copies the (empty) table harmlessly.
- Web unit tests that need no PG run in the normal web lane. `*.pg.test.ts` run only in the PG lane, under `MATE_TEST_PG_URL`. They **fail** when `CI=true` and the variable is unset (no silent skip), and they skip with a printed reason locally.

---

## 7. Risks & open questions

**Risks**
1. *The Auth.js internals are recalled, not read* (`node_modules` absent). W0's contract test is the gate: if the marker approach does not keep the cookie, the fallback is a custom wrapper that strips the clearing `Set-Cookie` when an AsyncLocalStorage flag is set. That fallback cannot work for `auth()` inside route handlers, which write cookies directly, so those callers would need `readServerAuth()` to run with its own decode.
2. *Next 15.3.9 specifics are unverified*: `NEXT_MANUAL_SIG_HANDLE`, `deploymentId` skew handling, and whether `Cache-Control` from `headers()` is honoured. W4 and W6 verify them. The design does not depend on `deploymentId`.
3. *`next-auth/react` turns a 503 into `null`* (`status: "unauthenticated"`) for up to one 4-minute poll. Mitigated by the `ServerStateSync` guard. The user menu may briefly show its loading or empty state.
4. *A new direct DB dependency and credential for web.* Mitigated by a table-scoped role, hashed keys and AEAD rows. The alternative, an api-internal session endpoint, would couple every page render to api rollouts and was rejected.
5. *Unplanned failover with async replication* can drop sessions created or refreshed in the last moments (§3.11). Bounded to a re-login for very recent sign-ins. Patroni runs `synchronous_mode: true` (decided), so this remains only while the sync standby is down.
6. *Static carry window (5 releases).* If prod lags staging by more than 5 main builds, the cutover or prod deploy relies on the 404 retry and reload-once. Closed: CI carries from both the staging and the prod digest (§3.8).
7. *Externals ABI between independently rolled api and web images.* The additive-only check covers removals, not prop/semantic changes of an externalised `@/components/*`. Such changes need a stop-the-world deploy.

**Open questions**
1. Is the Istio sidecar injected in `mate` and `mate-staging`? This affects `holdApplicationUntilProxyStarts` and drain timing.
2. Resolved: one primary Service `mate-pg` (spec 07); no multi-host DSN.
3. Is `sslmode` required inside the cluster (CIT policy)?
4. Can the realm keep `refreshTokenMaxReuse=3` in the fresh staging and prod realms? The degraded refresh path and the failover-mid-refresh path depend on it being at least 1.
5. Where is CSP finally enforced (report-only today)? It stays in Next; enforcement is a separate change.
6. Is `vitest` acceptable as a new web-lane dependency? The alternative, `node --test` with type stripping, cannot resolve `@/` aliases without extra tooling.
7. Resolved: spec 01 owns the `pg` lane and `MATE_TEST_PG_URL`.
