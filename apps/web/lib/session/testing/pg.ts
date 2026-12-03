/**
 * Helpers for `*.pg.test.ts`: a per-file database cloned from the migrated template
 * (pg-global-setup.ts) and a TCP proxy whose link to Postgres a test can cut.
 */
import { randomBytes } from "node:crypto";
import net from "node:net";
import postgres from "postgres";
import { inject } from "vitest";
import { databaseUrl } from "./pg-global-setup";

// Serialises CREATE DATABASE ... TEMPLATE across test files (Postgres refuses a
// clone while another session is copying the same template).
const CLONE_LOCK = 0x4d57_0001;

export interface TestDatabase {
  url: string;
  /** Direct (never proxied) connection, for arranging and inspecting rows. */
  sql: postgres.Sql;
  dispose(): Promise<void>;
}

export async function cloneDatabase(): Promise<TestDatabase> {
  const serverUrl = inject("pgServerUrl");
  const template = inject("pgTemplate");
  const name = `mate_web_${randomBytes(6).toString("hex")}`;
  const admin = postgres(serverUrl, { max: 1, onnotice: () => {} });
  await admin`SELECT pg_advisory_lock(${CLONE_LOCK})`;
  try {
    await admin.unsafe(`CREATE DATABASE ${name} TEMPLATE ${template}`);
  } finally {
    await admin`SELECT pg_advisory_unlock(${CLONE_LOCK})`;
  }
  const url = databaseUrl(serverUrl, name);
  const sql = postgres(url, { max: 2, onnotice: () => {} });
  return {
    url,
    sql,
    async dispose() {
      await sql.end({ timeout: 1 });
      await admin.unsafe(`DROP DATABASE IF EXISTS ${name} WITH (FORCE)`);
      await admin.end();
    },
  };
}

/** A local TCP proxy in front of Postgres. `cut()` drops every open connection and
 *  resets new ones (what a failover looks like to the pool); `restore()` heals. */
export class CuttableProxy {
  private readonly server: net.Server;
  private readonly sockets = new Set<net.Socket>();
  private cutOff = false;
  /** Black hole: forward nothing in either direction, close nothing (a primary that
   *  vanished without a RST: the client's socket stays open, its requests unanswered). */
  private silent = false;
  private triggers: Array<{ pattern: string; action: "blackhole" | "reset" }> = [];
  /** Connections reset by a `resetOn` trigger. */
  resets = 0;

  private constructor(private readonly target: { host: string; port: number }) {
    this.server = net.createServer((client) => {
      if (this.cutOff) {
        client.destroy();
        return;
      }
      const upstream = net.connect(this.target);
      for (const s of [client, upstream]) {
        this.sockets.add(s);
        s.on("close", () => this.sockets.delete(s));
        s.on("error", () => {});
      }
      client.on("data", (chunk: Buffer) => {
        const hit = this.triggers.findIndex((t) => chunk.includes(t.pattern));
        if (hit !== -1) {
          const [{ action }] = this.triggers.splice(hit, 1);
          if (action === "reset") {
            this.resets++;
            client.resetAndDestroy(); // the client reads ECONNRESET
            upstream.destroy();
            return;
          }
          this.silent = true;
        }
        if (!this.silent) upstream.write(chunk);
      });
      upstream.on("data", (chunk: Buffer) => {
        if (!this.silent) client.write(chunk);
      });
      client.on("close", () => upstream.destroy());
      // Black-holed, the server ending its side (idle_in_transaction_session_timeout)
      // never reaches the client either.
      upstream.on("close", () => this.silent || client.destroy());
    });
  }

  /** From now on forward nothing and close nothing. */
  blackhole(): void {
    this.silent = true;
  }

  /** Black-hole (once) as soon as the client sends a message containing `pattern`;
   *  that message is swallowed too. */
  blackholeOn(pattern: string): void {
    this.triggers.push({ pattern, action: "blackhole" });
  }

  /** Reset (once) the connection whose client sends a message containing `pattern`. */
  resetOn(pattern: string): void {
    this.triggers.push({ pattern, action: "reset" });
  }

  static async start(dbUrl: string): Promise<{ proxy: CuttableProxy; url: string }> {
    const u = new URL(dbUrl);
    const proxy = new CuttableProxy({ host: u.hostname, port: Number(u.port || 5432) });
    await new Promise<void>((resolve) => proxy.server.listen(0, "127.0.0.1", resolve));
    const { port } = proxy.server.address() as net.AddressInfo;
    u.hostname = "127.0.0.1";
    u.port = String(port);
    return { proxy, url: u.href };
  }

  cut(): void {
    this.cutOff = true;
    for (const s of this.sockets) s.destroy();
  }

  /** Heal: accept connections again. A black-holed connection stays dead (as after a
   *  real failover); new ones work. */
  restore(): void {
    this.cutOff = false;
    this.silent = false;
    this.triggers = [];
    for (const s of this.sockets) s.destroy();
  }

  async close(): Promise<void> {
    this.cut();
    await new Promise<void>((resolve) => this.server.close(() => resolve()));
  }
}

export function testKeys(): string {
  return `1:${randomBytes(32).toString("base64")}`;
}

export function randomSid(): string {
  return randomBytes(32).toString("hex");
}
