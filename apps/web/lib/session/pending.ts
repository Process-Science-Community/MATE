/**
 * Per-replica pending-write buffer (docs/k8s/ha/05-web.md §3.4).
 *
 * Writes that hit an unavailable store (touch, delete, the degraded refresh's
 * replace) wait here and are flushed every 1 s ± 0.5 s while the buffer is not
 * empty. One op per session; a delete supersedes everything, a replace supersedes
 * a touch. Ops older than maxAgeMs are dropped (logged). At capacity touches are
 * dropped first. `peek` lets reads overlay this replica's own pending writes.
 */
import type { JWT } from "next-auth/jwt";

export type PendingOp =
  | { kind: "touch"; expiresAtMs: number }
  | { kind: "replace"; token: JWT; expectedVersion: number; ttlSeconds: number }
  | { kind: "delete" };

/** "retry": the store is still unavailable, keep the op. "done": applied or obsolete. */
export type PendingExecutor = (key: string, op: PendingOp) => Promise<"done" | "retry">;

interface Item {
  op: PendingOp;
  queuedAtMs: number;
}

export interface PendingBufferOptions {
  execute: PendingExecutor;
  maxAgeMs: number;
  maxEntries?: number;
  /** Mean flush interval; each tick is jittered by ±50 %. */
  intervalMs?: number;
}

export class PendingBuffer {
  private readonly items = new Map<string, Item>();
  private readonly execute: PendingExecutor;
  private readonly maxAgeMs: number;
  private readonly maxEntries: number;
  private readonly intervalMs: number;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private flushing: Promise<void> | null = null;
  private stopped = false;

  constructor(opts: PendingBufferOptions) {
    this.execute = opts.execute;
    this.maxAgeMs = opts.maxAgeMs;
    this.maxEntries = opts.maxEntries ?? 50_000;
    this.intervalMs = opts.intervalMs ?? 1000;
  }

  get size(): number {
    return this.items.size;
  }

  peek(key: string): PendingOp | undefined {
    return this.items.get(key)?.op;
  }

  touch(key: string, expiresAtMs: number): void {
    const cur = this.items.get(key)?.op;
    if (cur?.kind === "delete" || cur?.kind === "replace") return; // never resurrects; replace extends too
    const at = cur?.kind === "touch" ? Math.max(cur.expiresAtMs, expiresAtMs) : expiresAtMs;
    this.put(key, { kind: "touch", expiresAtMs: at });
  }

  replace(key: string, token: JWT, expectedVersion: number, ttlSeconds: number): void {
    if (this.items.get(key)?.op.kind === "delete") return;
    this.put(key, { kind: "replace", token, expectedVersion, ttlSeconds });
  }

  delete(key: string): void {
    this.put(key, { kind: "delete" });
  }

  private put(key: string, op: PendingOp): void {
    if (!this.items.has(key) && this.items.size >= this.maxEntries && !this.makeRoom(op)) return;
    this.items.delete(key); // re-insert: Map order = age order
    this.items.set(key, { op, queuedAtMs: Date.now() });
    this.schedule();
  }

  private makeRoom(incoming: PendingOp): boolean {
    for (const [key, item] of this.items) {
      if (item.op.kind === "touch") {
        this.items.delete(key);
        return true;
      }
    }
    if (incoming.kind === "touch") return false; // full of deletes/replaces: drop the touch
    const oldest = this.items.keys().next().value;
    if (oldest !== undefined) {
      console.error(`[session] pending buffer full, dropped a ${this.items.get(oldest)?.op.kind}`);
      this.items.delete(oldest);
    }
    return true;
  }

  private schedule(): void {
    if (this.timer || this.stopped || this.items.size === 0) return;
    const delay = this.intervalMs * (0.5 + Math.random());
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.flush().finally(() => this.schedule());
    }, delay);
    this.timer.unref?.();
  }

  /** One pass over the buffer. Concurrent callers share the running pass. */
  flush(): Promise<void> {
    this.flushing ??= this.flushOnce().finally(() => {
      this.flushing = null;
    });
    return this.flushing;
  }

  private async flushOnce(): Promise<void> {
    for (const [key, item] of [...this.items]) {
      if (Date.now() - item.queuedAtMs > this.maxAgeMs) {
        console.warn(`[session] dropped a pending ${item.op.kind} older than ${this.maxAgeMs} ms`);
        if (this.items.get(key) === item) this.items.delete(key);
        continue;
      }
      let outcome: "done" | "retry";
      try {
        outcome = await this.execute(key, item.op);
      } catch (e) {
        console.error(`[session] pending ${item.op.kind} failed, dropped:`, e);
        outcome = "done";
      }
      if (outcome === "retry") return; // store still down: the next tick retries all
      // A newer op for this session may have arrived meanwhile: keep that one.
      if (this.items.get(key) === item) this.items.delete(key);
    }
  }

  /** Stop the timer and flush until empty or timeoutMs, whichever comes first. */
  async drain(timeoutMs: number): Promise<void> {
    this.stopped = true;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    const deadline = Date.now() + timeoutMs;
    const wait = (ms: number) =>
      new Promise<void>((resolve) => setTimeout(resolve, Math.max(0, Math.min(ms, deadline - Date.now()))));
    while (this.items.size > 0 && Date.now() < deadline) {
      const before = this.items.size;
      await Promise.race([this.flush(), wait(Infinity)]);
      // No progress (store down): wait one interval before the next pass.
      if (this.items.size === before && this.items.size > 0) await wait(this.intervalMs);
    }
    if (this.items.size > 0) {
      console.error(`[session] ${this.items.size} pending session writes lost at shutdown`);
    }
  }
}
