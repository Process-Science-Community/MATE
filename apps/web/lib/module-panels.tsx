"use client";

import { Component, useEffect, useState, type ComponentType, type ReactNode } from "react";

import { ErrorState } from "@/components/error-state";
import { PanelBodySkeleton } from "@/components/skeletons";
import { rawFetch } from "@/lib/api";
import { CORE_EXTERNALS, installModuleRuntime, scanBundleExternals } from "@/lib/module-runtime";
import { runBundle } from "@/lib/run-bundle";
import { isDevMode, useOnDevFocus } from "@/lib/dev-queries";

export interface ModulePanelProps {
  logId: string;
  moduleId: string;
}

/**
 * Dynamic per-module panel loader (§5.4).
 *
 * Each module ships a CJS bundle at `modules/<id>/.dist/panel.js`, produced
 * by `apps/web/scripts/bundle-modules.mjs` with every runtime dependency
 * marked external. The bundle is served by FastAPI at
 * `/api/v1/modules/{id}/assets/panel.js`. We fetch the text, execute it via
 * `lib/run-bundle.ts`, and intercept each `require()` to read from `window.__FF_RUNTIME__` so React, shadcn, etc.
 * resolve to the host's single instances.
 *
 * Panel discovery: prefer `module.exports.Panel`, then `.default`, then the
 * first React-component-looking named export. Authors should add
 * `export default Panel` or `export const Panel = ...` going forward – the
 * fallback exists to keep current `DiscoveryPanel` / `PerformancePanel` /
 * `Cv4cddPanel` / `ComplexityPanel` named exports working.
 */

type AnyComponent = ComponentType<ModulePanelProps>;

declare global {
  interface Window {
    __FF_RUNTIME__?: Record<string, unknown>;
  }
}

const _panelCache = new Map<string, AnyComponent>();
const _inflight = new Map<string, Promise<AnyComponent>>();
const _panelSources = new Map<string, string>();

function ffRequire(specifier: string): unknown {
  const runtime = (typeof window !== "undefined" ? window.__FF_RUNTIME__ : undefined) ?? {};
  const entry = runtime[specifier];
  if (entry === undefined) {
    throw new Error(
      `Module panel required "${specifier}" which is not in the runtime. ` +
        `Add it to apps/web/lib/runtime-externals.json and lib/module-runtime.ts.`,
    );
  }
  return entry;
}

function pickPanel(exports: Record<string, unknown>): AnyComponent | null {
  const named = exports.Panel;
  if (typeof named === "function") return named as AnyComponent;
  const def = exports.default;
  if (typeof def === "function") return def as AnyComponent;
  // Fallback: first export whose name ends in "Panel".
  for (const [key, val] of Object.entries(exports)) {
    if (key === "__esModule") continue;
    if (key.endsWith("Panel") && typeof val === "function") return val as AnyComponent;
  }
  // Last resort: first function export.
  for (const [key, val] of Object.entries(exports)) {
    if (key === "__esModule") continue;
    if (typeof val === "function") return val as AnyComponent;
  }
  return null;
}

function assetUrl(moduleId: string, file: string): string {
  return `/api/v1/modules/${encodeURIComponent(moduleId)}/assets/${file}`;
}

function panelUrl(moduleId: string): string {
  return assetUrl(moduleId, "panel.js");
}

/**
 * The `require` a panel gets. `require.chunk` fetches a part of the panel that it imports on
 * demand (`splitPanel` in `scripts/bundle-modules.mjs`); the chunk exports its module factory.
 */
function panelRequire(moduleId: string) {
  const chunk = async (file: string) => {
    try {
      const res = await rawFetch(assetUrl(moduleId, file));
      if (!res.ok) throw new Error(`Failed to load a part of ${moduleId} (HTTP ${res.status}).`);
      const source = await res.text();
      await installModuleRuntime(scanBundleExternals(source));
      return runBundle(source, ffRequire);
    } catch (err) {
      // React.lazy keeps a failure for good, so "Try again" needs the panel evaluated anew.
      _panelCache.delete(moduleId);
      throw err;
    }
  };
  return Object.assign((id: string) => ffRequire(id), { chunk });
}

async function evaluatePanel(
  moduleId: string,
  source: string,
  core: Promise<unknown>,
): Promise<AnyComponent> {
  // Runtime must be complete before the bundle's require() shim fires.
  await Promise.all([core, installModuleRuntime(scanBundleExternals(source))]);
  const exportsOut = runBundle(source, panelRequire(moduleId));
  const Panel = pickPanel(exportsOut);
  if (!Panel) {
    throw new Error(
      `Module ${moduleId} did not export a panel component (expected default, "Panel", or a *Panel named export).`,
    );
  }
  _panelCache.set(moduleId, Panel);
  // Kept only in dev, for the hot-reload comparison below.
  void isDevMode().then((dev) => dev && _panelSources.set(moduleId, source));
  return Panel;
}

/** Dev hot reload: refetch the bundle (an ETag revalidation, so a cheap 304
 * when unchanged) and re-evaluate it only if its source changed. */
async function reloadPanelIfChanged(moduleId: string): Promise<AnyComponent | null> {
  // No previous source = the first load failed; try again rather than give up.
  const prev = _panelSources.get(moduleId);
  const res = await rawFetch(panelUrl(moduleId));
  if (!res.ok) return null;
  const source = await res.text();
  // Unchanged (or reverted to the last good build): hand back the cached panel so an error clears.
  if (source === prev) return _panelCache.get(moduleId) ?? null;
  return evaluatePanel(moduleId, source, installModuleRuntime(CORE_EXTERNALS));
}

async function loadPanel(moduleId: string): Promise<AnyComponent> {
  const cached = _panelCache.get(moduleId);
  if (cached) return cached;
  const pending = _inflight.get(moduleId);
  if (pending) return pending;

  const promise = (async () => {
    // The core externals are needed by every bundle, so start them now and let
    // them stream in parallel with the bundle fetch instead of gating it. The
    // rest is installed from the bundle's own require() calls below - the two
    // used to be one eager all-externals install ahead of the fetch, which
    // both serialised the two big transfers and pulled in ~650 KB gzip of
    // dependencies the panel never touches.
    const core = installModuleRuntime(CORE_EXTERNALS);
    const res = await rawFetch(panelUrl(moduleId));
    if (!res.ok) {
      throw new Error(`Failed to load module panel ${moduleId} (HTTP ${res.status}).`);
    }
    return evaluatePanel(moduleId, await res.text(), core);
  })();
  _inflight.set(moduleId, promise);
  try {
    return await promise;
  } finally {
    _inflight.delete(moduleId);
  }
}

/**
 * Fire-and-forget warm-up for a panel bundle (hover/focus intent on module
 * links). Dedup comes free from `_panelCache`/`_inflight`; failures are
 * swallowed – the real navigation retries and surfaces the error UI.
 */
export function prefetchModulePanel(moduleId: string): void {
  if (typeof window === "undefined") return;
  void loadPanel(moduleId).catch(() => {});
}

/** Async React component that resolves the dynamic bundle on mount. */
function DynamicModulePanel({ logId, moduleId }: ModulePanelProps) {
  const [Panel, setPanel] = useState<AnyComponent | null>(() => _panelCache.get(moduleId) ?? null);
  const [error, setError] = useState<Error | null>(null);

  useEffect(() => {
    if (Panel || error) return;
    let cancelled = false;
    loadPanel(moduleId).then(
      (P) => {
        if (!cancelled) setPanel(() => P);
      },
      (err: Error) => {
        if (!cancelled) setError(err);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [moduleId, Panel, error]);

  // Dev: pick up a watch rebuild when the author returns to the browser.
  useOnDevFocus(() => {
    reloadPanelIfChanged(moduleId).then(
      (P) => {
        if (!P) return;
        setError(null);
        setPanel(() => P);
      },
      (err: Error) => setError(err),
    );
  });

  // Clearing the error runs the effect above again.
  if (error) return <PanelFailure error={error} onRetry={() => setError(null)} />;
  if (!Panel) return <PanelBodySkeleton />;
  return <Panel logId={logId} moduleId={moduleId} />;
}

export function getModulePanel(
  _moduleId: string,
  options: { hasFrontend?: boolean } = {},
): AnyComponent | null {
  // Modules without a `frontend.panel` in their manifest have no bundle on
  // disk; returning null lets callers render their own placeholder rather
  // than triggering a 404 fetch on every paint. The dynamic loader is the
  // same wrapper for every module that does declare a frontend.
  if (options.hasFrontend === false) return null;
  return DynamicModulePanel;
}

/**
 * Contains a panel that throws while rendering, so the page around it (top bar,
 * filter, tabs, origin line) stays usable. "Try again" mounts the panel afresh.
 */
export class PanelErrorBoundary extends Component<
  { onRetry?: () => void; children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: unknown) {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <PanelFailure
        error={error}
        onRetry={() => {
          this.props.onRetry?.();
          this.setState({ error: null });
        }}
      />
    );
  }
}

function PanelFailure({ error, onRetry }: { error: Error; onRetry: () => void }) {
  return (
    <div className="rounded-xl border border-border bg-card/40 px-4 pb-6">
      <ErrorState error={error} what="this module" onRetry={onRetry} back={null} />
      <details className="mx-auto max-w-md text-center text-xs text-muted-foreground">
        <summary className="cursor-pointer">Technical details</summary>
        <p className="mt-2 break-words font-mono">{error.message}</p>
      </details>
    </div>
  );
}
