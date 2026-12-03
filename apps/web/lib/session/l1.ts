/**
 * Per-replica stale-read cache (docs/k8s/ha/05-web.md §3.5, mechanism 1).
 *
 * Written on every successful read, create and commit; consulted ONLY when the
 * store cannot answer. A healthy store is always read, so a logout on another
 * replica takes effect here immediately. LRU by insertion order of a Map.
 */
import type { StoredSession } from "./types";

interface Entry {
  session: StoredSession;
  fetchedAtMs: number;
}

export class StaleReadCache {
  private readonly entries = new Map<string, Entry>();

  constructor(private readonly max: number) {}

  set(key: string, session: StoredSession, nowMs: number = Date.now()): void {
    this.entries.delete(key);
    this.entries.set(key, { session, fetchedAtMs: nowMs });
    while (this.entries.size > this.max) {
      const oldest = this.entries.keys().next().value;
      if (oldest === undefined) break;
      this.entries.delete(oldest);
    }
  }

  /** The cached session if it was fetched within maxAgeMs and has not expired. */
  get(key: string, maxAgeMs: number, nowMs: number = Date.now()): StoredSession | null {
    const entry = this.entries.get(key);
    if (!entry) return null;
    if (nowMs - entry.fetchedAtMs > maxAgeMs || entry.session.expiresAtMs <= nowMs) {
      this.entries.delete(key);
      return null;
    }
    // Refresh recency, not age: the age bound is about how stale the data is.
    this.entries.delete(key);
    this.entries.set(key, entry);
    return entry.session;
  }

  delete(key: string): void {
    this.entries.delete(key);
  }

  get size(): number {
    return this.entries.size;
  }
}
