/**
 * Web probes and graceful shutdown (docs/k8s/ha/05-web.md §3.10, step W4).
 */
import { EventEmitter } from "node:events";
import { expect, test } from "vitest";
import { Lifecycle, healthzResponse, readyzResponse, registerWebLifecycle } from "./lifecycle";

const quiet = { info: () => {}, error: () => {} };

function deferred(): { promise: Promise<void>; resolve: () => void } {
  let resolve!: () => void;
  const promise = new Promise<void>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

test("SIGTERM drops readiness at once, keeps serving through the delay, closes the store, then exits 0", async () => {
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
  expect(readyzResponse(lifecycle).status).toBe(200);

  signals.emit("SIGTERM");

  const draining = readyzResponse(lifecycle);
  expect(draining.status).toBe(503);
  expect(await draining.json()).toEqual({ status: "draining" });
  expect(sleptFor).toEqual([10_000]);
  // Within the delay the process is still up and answering.
  const live = healthzResponse({ MATE_BUILD_SHA: "abc123" });
  expect(live.status).toBe(200);
  expect(await live.json()).toEqual({ status: "ok", build: "abc123" });
  await new Promise((r) => setImmediate(r));
  expect(events, "nothing closes or exits before the delay ends").toEqual([]);

  delay.resolve();
  await exited.promise;
  expect(events).toEqual(["sweep-stopped", "store-closed", "exit:0"]);
  expect(budgets).toHaveLength(1);
  expect(budgets[0]).toBeGreaterThan(0);
  expect(budgets[0]).toBeLessThanOrEqual(5000);
});

test("a hung store.close cannot hold the process past the hook budget", async () => {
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
  expect(codes).toEqual([0]);
});

test("a second signal during the drain exits immediately without running the hooks", () => {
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
  expect(codes).toEqual([1]);
  expect(closed).toBe(false);
});

test("pg mode without encryption keys makes register throw, so readiness never turns 200", async () => {
  const lifecycle = new Lifecycle();
  const signals = new EventEmitter();

  expect(readyzResponse(lifecycle).status, "not ready before register").toBe(503);
  expect(() =>
    registerWebLifecycle(
      {
        SESSION_STORE: "pg",
        WEB_SESSION_DATABASE_URL: "postgres://web@db/mate",
        NEXT_MANUAL_SIG_HANDLE: "true",
      },
      lifecycle,
      { signals, exit: () => expect.fail("must not exit"), log: quiet },
    ),
  ).toThrow(/SESSION_ENCRYPTION_KEYS/);
  const response = readyzResponse(lifecycle);
  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ status: "starting" });
  expect(signals.listenerCount("SIGTERM"), "no handlers from a failed register").toBe(0);
});
