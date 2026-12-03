/**
 * Web probes and graceful shutdown (docs/k8s/ha/05-web.md §3.10, step W4).
 *
 * Runs under plain Node until the web test harness (W0) lands:
 *   node --test --experimental-strip-types apps/web/lib/lifecycle.test.ts
 * Node's type stripping needs the `.ts` extension, which the bundler tsconfig
 * rejects in a static import, hence the typed dynamic import below.
 */
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { test } from "node:test";

type LifecycleModule = typeof import("./lifecycle");
const lifecycleUrl = new URL("./lifecycle.ts", import.meta.url).href;
const load = (): Promise<LifecycleModule> => import(lifecycleUrl) as Promise<LifecycleModule>;

const quiet = { info: () => {}, error: () => {} };

function deferred(): { promise: Promise<void>; resolve: () => void } {
  let resolve!: () => void;
  const promise = new Promise<void>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

test("SIGTERM drops readiness at once, keeps serving through the delay, closes the store, then exits 0", async () => {
  const { Lifecycle, registerWebLifecycle, readyzResponse, healthzResponse } = await load();
  const lifecycle = new Lifecycle();
  const signals = new EventEmitter();
  const events: string[] = [];
  const delay = deferred();
  const sleptFor: number[] = [];
  const exited = deferred();
  const budgets: number[] = [];

  lifecycle.onShutdown("session-sweep", () => {
    events.push("sweep-stopped");
  });
  lifecycle.onShutdown("session-store", async (budgetMs) => {
    budgets.push(budgetMs);
    await Promise.resolve();
    events.push("store-closed");
  });
  registerWebLifecycle(
    { NEXT_MANUAL_SIG_HANDLE: "true", WEB_SHUTDOWN_DELAY_S: "10", MATE_BUILD_SHA: "abc123" },
    lifecycle,
    {
      signals,
      sleep: (ms) => {
        sleptFor.push(ms);
        return delay.promise;
      },
      exit: (code) => {
        events.push(`exit:${code}`);
        exited.resolve();
      },
      log: quiet,
    },
  );
  assert.equal(readyzResponse(lifecycle).status, 200);

  signals.emit("SIGTERM");

  const draining = readyzResponse(lifecycle);
  assert.equal(draining.status, 503);
  assert.deepEqual(await draining.json(), { status: "draining" });
  assert.deepEqual(sleptFor, [10_000]);
  // Within the delay the process is still up and answering.
  const live = healthzResponse({ MATE_BUILD_SHA: "abc123" });
  assert.equal(live.status, 200);
  assert.deepEqual(await live.json(), { status: "ok", build: "abc123" });
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(events, [], "nothing closes or exits before the delay ends");

  delay.resolve();
  await exited.promise;
  assert.deepEqual(events, ["sweep-stopped", "store-closed", "exit:0"]);
  assert.equal(budgets.length, 1);
  assert.ok(budgets[0] > 0 && budgets[0] <= 5000, `store.close budget ${budgets[0]}`);
});

test("a hung store.close cannot hold the process past the hook budget", async () => {
  const { Lifecycle } = await load();
  const lifecycle = new Lifecycle();
  const signals = new EventEmitter();
  const exited = deferred();
  const codes: number[] = [];
  lifecycle.onShutdown("session-store", () => new Promise<void>(() => {}));
  lifecycle.markRegistered();
  lifecycle.installSignalHandlers({
    signals,
    delayMs: 0,
    hookBudgetMs: 50,
    exit: (code) => {
      codes.push(code);
      exited.resolve();
    },
    log: quiet,
  });

  signals.emit("SIGTERM");
  await exited.promise;
  assert.deepEqual(codes, [0]);
});

test("a second signal during the drain exits immediately without running the hooks", async () => {
  const { Lifecycle } = await load();
  const lifecycle = new Lifecycle();
  const signals = new EventEmitter();
  const codes: number[] = [];
  let closed = false;
  lifecycle.onShutdown("session-store", () => {
    closed = true;
  });
  lifecycle.markRegistered();
  lifecycle.installSignalHandlers({
    signals,
    delayMs: 10_000,
    sleep: () => new Promise<void>(() => {}),
    exit: (code) => codes.push(code),
    log: quiet,
  });

  signals.emit("SIGTERM");
  signals.emit("SIGINT");
  assert.deepEqual(codes, [1]);
  assert.equal(closed, false);
});

test("pg mode without encryption keys makes register throw, so readiness never turns 200", async () => {
  const { Lifecycle, registerWebLifecycle, readyzResponse } = await load();
  const lifecycle = new Lifecycle();
  const signals = new EventEmitter();

  assert.equal(readyzResponse(lifecycle).status, 503, "not ready before register");
  assert.throws(
    () =>
      registerWebLifecycle(
        {
          SESSION_STORE: "pg",
          WEB_SESSION_DATABASE_URL: "postgres://web@db/mate",
          NEXT_MANUAL_SIG_HANDLE: "true",
        },
        lifecycle,
        { signals, exit: () => assert.fail("must not exit"), log: quiet },
      ),
    /SESSION_ENCRYPTION_KEYS/,
  );
  const response = readyzResponse(lifecycle);
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { status: "starting" });
  assert.equal(signals.listenerCount("SIGTERM"), 0, "no handlers from a failed register");
});
