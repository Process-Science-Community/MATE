/**
 * Process lifecycle of the web server: startup config check, readiness,
 * graceful shutdown (spec docs/k8s/ha/05-web.md §3.10).
 *
 * - `instrumentation.ts` calls `registerWebLifecycle()` once at server start.
 *   It throws on an invalid config, so `/readyz` never turns 200 and a rollout
 *   stalls instead of serving a half-configured pod.
 * - `/healthz` (liveness/startup) is always 200 with the build SHA; `/readyz`
 *   is 200 only after registration and until SIGTERM.
 * - On SIGTERM (only when `NEXT_MANUAL_SIG_HANDLE` is set, otherwise Next's own
 *   handler exits at once): readiness drops, the server keeps serving for
 *   `WEB_SHUTDOWN_DELAY_S` so endpoints and Envoy stop routing here, then the
 *   shutdown hooks run (session sweep timer, then `store.close`) within a
 *   shared budget, then the process exits 0. A second SIGTERM/SIGINT exits
 *   immediately.
 *
 * Next bundles each route and the instrumentation hook separately, so every
 * bundle gets its own copy of this module. The shared state therefore lives on
 * `globalThis` under a registry symbol, not in module scope.
 *
 * No framework or `@/` imports here: the module must load under plain
 * `node --test` (see lifecycle.test.ts).
 */

export const DEFAULT_SHUTDOWN_DELAY_S = 10;
/** Budget for all shutdown hooks together (`store.close(5000)` in the spec). */
export const SHUTDOWN_HOOK_BUDGET_MS = 5000;

export type SessionStoreMode = "cookie" | "file" | "pg";

export interface WebConfig {
  sessionStore: SessionStoreMode;
  shutdownDelayMs: number;
  manualSignalHandling: boolean;
}

export type Env = Record<string, string | undefined>;

function nonEmpty(value: string | undefined): boolean {
  return value !== undefined && value.trim() !== "";
}

/**
 * Validates the server config that must be right before the pod takes
 * traffic. Throws with every problem listed, never returns a partial config.
 */
export function validateWebConfig(env: Env): WebConfig {
  const problems: string[] = [];

  const rawMode = env.SESSION_STORE?.trim() ?? "";
  let sessionStore: SessionStoreMode;
  if (rawMode === "") {
    sessionStore = nonEmpty(env.SESSION_STORE_DIR) ? "file" : "cookie";
  } else if (rawMode === "cookie" || rawMode === "file" || rawMode === "pg") {
    sessionStore = rawMode;
  } else {
    problems.push(`SESSION_STORE=${JSON.stringify(rawMode)} is not one of cookie, file, pg`);
    sessionStore = "cookie";
  }
  if (sessionStore === "pg") {
    if (!nonEmpty(env.WEB_SESSION_DATABASE_URL)) {
      problems.push("SESSION_STORE=pg needs WEB_SESSION_DATABASE_URL");
    }
    if (!nonEmpty(env.SESSION_ENCRYPTION_KEYS)) {
      problems.push("SESSION_STORE=pg needs SESSION_ENCRYPTION_KEYS");
    }
  }
  if (sessionStore === "file" && !nonEmpty(env.SESSION_STORE_DIR)) {
    problems.push("SESSION_STORE=file needs SESSION_STORE_DIR");
  }

  let shutdownDelayMs = DEFAULT_SHUTDOWN_DELAY_S * 1000;
  const rawDelay = env.WEB_SHUTDOWN_DELAY_S?.trim() ?? "";
  if (rawDelay !== "") {
    const seconds = Number(rawDelay);
    if (!Number.isFinite(seconds) || seconds < 0) {
      problems.push(`WEB_SHUTDOWN_DELAY_S=${JSON.stringify(rawDelay)} is not a non-negative number`);
    } else {
      shutdownDelayMs = Math.round(seconds * 1000);
    }
  }

  if (problems.length > 0) {
    throw new Error(`Invalid web server configuration: ${problems.join("; ")}`);
  }
  return {
    sessionStore,
    shutdownDelayMs,
    manualSignalHandling: nonEmpty(env.NEXT_MANUAL_SIG_HANDLE),
  };
}

/** The build the server runs, baked into the image as `MATE_BUILD_SHA`. */
export function buildSha(env: Env): string {
  return nonEmpty(env.MATE_BUILD_SHA) ? (env.MATE_BUILD_SHA as string).trim() : "dev";
}

/** A shutdown step. Gets the remaining hook budget; must not outlive it. */
export type ShutdownHook = (budgetMs: number) => void | Promise<void>;

/** What the signal handlers need from the process; injectable for tests. */
export interface ShutdownDeps {
  signals: { on(event: "SIGTERM" | "SIGINT", listener: () => void): unknown };
  exit: (code: number) => void;
  delayMs: number;
  /** Resolves after `ms`; the default is a plain (ref'd) timer. */
  sleep?: (ms: number) => Promise<void>;
  hookBudgetMs?: number;
  log?: Pick<Console, "info" | "error">;
}

const realSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** Resolves to "timeout" if `work` has not settled within `ms`. */
async function within(work: Promise<void>, ms: number): Promise<"done" | "timeout"> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<"timeout">((resolve) => {
    timer = setTimeout(() => resolve("timeout"), ms);
  });
  try {
    return await Promise.race([work.then(() => "done" as const), timeout]);
  } finally {
    clearTimeout(timer);
  }
}

export class Lifecycle {
  private registered = false;
  private draining = false;
  private signalsInstalled = false;
  private readonly hooks: { name: string; hook: ShutdownHook }[] = [];

  /** Startup finished: config valid, store objects created (no DB round trip). */
  markRegistered(): void {
    this.registered = true;
  }

  isDraining(): boolean {
    return this.draining;
  }

  isReady(): boolean {
    return this.registered && !this.draining;
  }

  /**
   * Adds a shutdown step. Steps run in registration order after the drain
   * delay, so a timer that writes to the store (the session sweep) registers
   * before the store's own `close`.
   */
  onShutdown(name: string, hook: ShutdownHook): void {
    this.hooks.push({ name, hook });
  }

  /** Installs the SIGTERM/SIGINT handlers once. */
  installSignalHandlers(deps: ShutdownDeps): void {
    if (this.signalsInstalled) return;
    this.signalsInstalled = true;
    const handler = () => {
      if (this.draining) {
        (deps.log ?? console).info("[lifecycle] second signal: exiting without drain");
        deps.exit(1);
        return;
      }
      void this.drainAndExit(deps);
    };
    deps.signals.on("SIGTERM", handler);
    deps.signals.on("SIGINT", handler);
  }

  private async drainAndExit(deps: ShutdownDeps): Promise<void> {
    const log = deps.log ?? console;
    const sleep = deps.sleep ?? realSleep;
    this.draining = true;
    log.info(`[lifecycle] draining: /readyz is 503, serving for ${deps.delayMs} ms before shutdown`);
    await sleep(deps.delayMs);

    const deadline = Date.now() + (deps.hookBudgetMs ?? SHUTDOWN_HOOK_BUDGET_MS);
    for (const { name, hook } of this.hooks) {
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        log.error(`[lifecycle] shutdown budget spent; skipping ${name}`);
        continue;
      }
      try {
        const outcome = await within(Promise.resolve().then(() => hook(remaining)), remaining);
        if (outcome === "timeout") log.error(`[lifecycle] shutdown step ${name} timed out`);
      } catch (err) {
        log.error(`[lifecycle] shutdown step ${name} failed`, err);
      }
    }
    log.info("[lifecycle] shutdown complete");
    deps.exit(0);
  }
}

const REGISTRY_KEY = Symbol.for("mate.web.lifecycle");

/** The process-wide lifecycle shared by every Next bundle. */
export function getLifecycle(): Lifecycle {
  const registry = globalThis as { [REGISTRY_KEY]?: Lifecycle };
  registry[REGISTRY_KEY] ??= new Lifecycle();
  return registry[REGISTRY_KEY];
}

/**
 * Server-start entry point (called from `instrumentation.ts`, nodejs runtime).
 * Throws on an invalid config before anything is marked ready.
 */
export function registerWebLifecycle(
  env: Env = process.env,
  lifecycle: Lifecycle = getLifecycle(),
  deps: Partial<ShutdownDeps> = {},
): WebConfig {
  const config = validateWebConfig(env);
  if (config.manualSignalHandling) {
    lifecycle.installSignalHandlers({
      signals: deps.signals ?? process,
      exit: deps.exit ?? ((code) => process.exit(code)),
      delayMs: config.shutdownDelayMs,
      sleep: deps.sleep,
      hookBudgetMs: deps.hookBudgetMs,
      log: deps.log,
    });
  } else if (env.NODE_ENV === "production") {
    // Next's own handler exits at once on SIGTERM: no drain window.
    (deps.log ?? console).info(
      "[lifecycle] NEXT_MANUAL_SIG_HANDLE is unset: SIGTERM exits without the readiness drain",
    );
  }
  lifecycle.markRegistered();
  return config;
}

const NO_STORE = { "Cache-Control": "no-store" };

/** `GET /healthz`: liveness and startup. No DB, no api. */
export function healthzResponse(env: Env = process.env): Response {
  return Response.json({ status: "ok", build: buildSha(env) }, { headers: NO_STORE });
}

/** `GET /readyz`: 200 once registered and until draining; 503 otherwise. */
export function readyzResponse(lifecycle: Lifecycle = getLifecycle()): Response {
  if (lifecycle.isReady()) {
    return Response.json({ status: "ready" }, { headers: NO_STORE });
  }
  const status = lifecycle.isDraining() ? "draining" : "starting";
  return Response.json({ status }, { status: 503, headers: NO_STORE });
}
