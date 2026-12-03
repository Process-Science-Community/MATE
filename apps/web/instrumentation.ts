/**
 * Next.js server-start hook (runs once per server process, before the first
 * request). The web lifecycle (config check, readiness, SIGTERM drain) lives in
 * `lib/lifecycle.ts`; see docs/k8s/ha/05-web.md §3.10.
 *
 * A throw here is deliberate: an invalid config (e.g. `SESSION_STORE=pg` with
 * no keys) must keep `/readyz` from ever turning 200, so the rollout stalls.
 */
export async function register(): Promise<void> {
  // The Edge runtime (middleware) has no process signals and no session store.
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const { registerWebLifecycle } = await import("./lib/lifecycle");
  registerWebLifecycle();
}
