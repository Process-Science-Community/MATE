/**
 * File session store: one sealed JSON file per session under SESSION_STORE_DIR.
 * Single host only (the VM compose until it switches to `pg`); the refresh lock is
 * an in-process mutex. Spec: docs/k8s/ha/05-web.md §3.1, §3.3.
 *
 * File format: {"v":2,"key_id":k,"ct":"<base64 nonce||ct||tag>","exp":<epoch ms>}.
 * The legacy format ({"token":{...},"exp":...}, plaintext Keycloak tokens) is still
 * read, and re-sealed on that first read so the plaintext leaves the disk.
 *
 * Node runtime only (node:fs). Never import from middleware.ts.
 */
import { randomBytes } from "node:crypto";
import { promises as fs } from "node:fs";
import path from "node:path";
import type { JWT } from "next-auth/jwt";
import { type KeyRing, open, seal, sidHash } from "./crypto";
import { SessionKeyUnavailableError, StoreUnavailableError } from "./errors";
import type { RefreshCommit, SessionStore, StoredSession } from "./types";
import { isValidSid } from "./types";

interface SealedFile {
  v: 2;
  key_id: number;
  ct: string;
  exp: number;
}
interface LegacyFile {
  token: JWT;
  exp: number;
}

async function exists(p: string): Promise<boolean> {
  try {
    await fs.access(p);
    return true;
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === "ENOENT") return false;
    throw e;
  }
}

export interface FileStoreOptions {
  dir: string;
  keys: KeyRing;
  touchIntervalS?: number;
}

export class FileSessionStore implements SessionStore {
  readonly mode = "file" as const;
  private readonly dir: string;
  private readonly keys: KeyRing;
  private readonly touchIntervalS: number;
  /** Per-sid write serialisation (refresh commit vs touch): the tail of each chain. */
  private readonly locks = new Map<string, Promise<unknown>>();

  constructor(opts: FileStoreOptions) {
    this.dir = opts.dir;
    this.keys = opts.keys;
    this.touchIntervalS = opts.touchIntervalS ?? 300;
  }

  private file(sid: string): string {
    return path.join(this.dir, `${sid}.json`);
  }

  /** Seal and atomically write sid's file. `rewrite` (every write but `create`;
   *  callers hold sid's lock): only replace a file that still exists, so a write
   *  never resurrects a session deleted meanwhile (logout, sweep, expiry). */
  private async write(sid: string, token: JWT, expMs: number, rewrite = true): Promise<void> {
    const { keyId, ct } = seal(this.keys, sidHash(sid), token);
    const body: SealedFile = { v: 2, key_id: keyId, ct: ct.toString("base64"), exp: expMs };
    const target = this.file(sid);
    // Random tmp suffix: concurrent writers never collide on the tmp name; rename is atomic.
    const tmp = `${target}.${randomBytes(8).toString("hex")}.tmp`;
    try {
      await fs.mkdir(this.dir, { recursive: true });
      await fs.writeFile(tmp, JSON.stringify(body), { mode: 0o600 });
      if (rewrite && !(await exists(target))) {
        await fs.unlink(tmp).catch(() => {});
        return;
      }
      await fs.rename(tmp, target);
    } catch (e) {
      await fs.unlink(tmp).catch(() => {});
      throw new StoreUnavailableError(`session file write failed: ${(e as Error).message}`, {
        cause: e,
      });
    }
  }

  /** The decoded file, re-sealing a legacy plaintext one (under sid's lock: never
   *  over a token a concurrent refresh just wrote). null = no usable session. */
  private async load(sid: string, inLock: boolean): Promise<StoredSession | null> {
    let raw: string;
    try {
      raw = await fs.readFile(this.file(sid), "utf8");
    } catch (e) {
      if ((e as NodeJS.ErrnoException).code === "ENOENT") return null;
      throw new StoreUnavailableError(`session file read failed: ${(e as Error).message}`, {
        cause: e,
      });
    }
    let parsed: Partial<SealedFile & LegacyFile>;
    try {
      parsed = JSON.parse(raw) as Partial<SealedFile & LegacyFile>;
    } catch {
      return null;
    }
    if (typeof parsed.exp !== "number" || parsed.exp <= Date.now()) {
      await fs.unlink(this.file(sid)).catch(() => {}); // lazily evict expired
      return null;
    }
    if (typeof parsed.ct !== "string") {
      if (typeof parsed.token !== "object" || parsed.token === null) return null;
      if (!inLock) return this.locked(sid, () => this.load(sid, true));
      await this.write(sid, parsed.token, parsed.exp); // legacy plaintext: seal it now
      return { token: parsed.token, version: 1, expiresAtMs: parsed.exp };
    }
    if (typeof parsed.key_id !== "number") return null;
    let token: JWT | null;
    try {
      token = open(this.keys, parsed.key_id, sidHash(sid), Buffer.from(parsed.ct, "base64"));
    } catch (e) {
      if (e instanceof SessionKeyUnavailableError) {
        console.error(`[session] key_id ${e.keyId} not configured`);
      }
      throw e;
    }
    if (!token) {
      console.warn("[session] session file failed to decrypt; treating it as no session");
      return null;
    }
    return { token, version: 1, expiresAtMs: parsed.exp };
  }

  /** Run fn after every earlier holder of sid's lock (in-process mutex). */
  private locked<T>(sid: string, fn: () => Promise<T>): Promise<T> {
    const prev = this.locks.get(sid) ?? Promise.resolve();
    const run = prev.then(fn, fn);
    const tail = run.catch(() => {});
    this.locks.set(sid, tail);
    void tail.then(() => {
      if (this.locks.get(sid) === tail) this.locks.delete(sid);
    });
    return run;
  }

  async create(sid: string, token: JWT, ttlSeconds: number): Promise<void> {
    if (!isValidSid(sid)) throw new Error("invalid session id");
    await this.write(sid, token, Date.now() + ttlSeconds * 1000, false);
  }

  async read(sid: string): Promise<StoredSession | null> {
    if (!isValidSid(sid)) return null;
    return this.load(sid, false);
  }

  /** No cache: the disk is the only copy, and it is local. */
  staleRead(): StoredSession | null {
    return null;
  }

  async touch(sid: string, ttlSeconds: number): Promise<void> {
    if (!isValidSid(sid) || this.locks.has(sid)) return; // a refresh holds it: skip, never wait
    try {
      await this.locked(sid, async () => {
        const cur = await this.load(sid, true);
        if (!cur) return; // never resurrects a deleted or expired session
        const threshold = Math.max(0, ttlSeconds - this.touchIntervalS) * 1000;
        if (cur.expiresAtMs >= Date.now() + threshold) return;
        await this.write(sid, cur.token, Date.now() + ttlSeconds * 1000);
      });
    } catch (e) {
      console.error("[session] touch failed:", e);
    }
  }

  withRefreshLock<T>(
    sid: string,
    fn: (cur: StoredSession | null, commit: RefreshCommit) => Promise<T>,
    ttlSeconds: number = 24 * 60 * 60,
  ): Promise<T> {
    if (!isValidSid(sid)) return fn(null, () => Promise.reject(new Error("invalid session id")));
    return this.locked(sid, async () => {
      const cur = await this.load(sid, true);
      const commit: RefreshCommit = async (next) => {
        if (!cur) throw new Error("commit without a session");
        await this.write(sid, next, Math.max(cur.expiresAtMs, Date.now() + ttlSeconds * 1000));
      };
      return fn(cur, commit);
    });
  }

  bufferReplace(sid: string, next: JWT, _expectedVersion: number, ttlSeconds: number): void {
    // One host, no DB to wait for: write now, under the same lock as a refresh.
    if (!isValidSid(sid)) return;
    void this.locked(sid, async () => {
      if (await this.load(sid, true)) await this.write(sid, next, Date.now() + ttlSeconds * 1000);
    }).catch((e) => console.error("[session] buffered token write failed:", e));
  }

  /** Under sid's lock: a refresh (or touch) that loaded the session before the
   *  logout finishes its write first, then the file goes; nothing writes it back
   *  afterwards (rewrites only replace an existing file). */
  async delete(sid: string): Promise<void> {
    if (!isValidSid(sid)) return;
    await this.locked(sid, () =>
      fs.unlink(this.file(sid)).catch((e: NodeJS.ErrnoException) => {
        if (e.code !== "ENOENT") console.error("[session] delete failed:", e);
      }),
    );
  }

  async sweepExpired(batch: number, maxBatches: number): Promise<number> {
    let names: string[];
    try {
      names = await fs.readdir(this.dir);
    } catch {
      return 0;
    }
    const cutoff = Date.now() - 60 * 60 * 1000;
    let deleted = 0;
    for (const name of names.slice(0, batch * maxBatches)) {
      if (!name.endsWith(".json") || !isValidSid(name.slice(0, -5))) continue;
      const p = path.join(this.dir, name);
      try {
        const { exp } = JSON.parse(await fs.readFile(p, "utf8")) as { exp?: unknown };
        if (typeof exp === "number" && exp < cutoff) {
          await fs.unlink(p);
          deleted++;
        }
      } catch {
        // vanished or half-written: not ours to judge this pass
      }
    }
    return deleted;
  }

  async close(): Promise<void> {
    await Promise.allSettled([...this.locks.values()]);
  }
}
