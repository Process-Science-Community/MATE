"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { Ban, Loader2, Power } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import type { AddStarterRef } from "@/lib/dashboards/add-starter";
import { EmptyState } from "@/components/empty-state";
import { CardGridSkeleton, PanelBodySkeleton } from "@/components/skeletons";
import { LogFilterProvider } from "@/components/processes/log-filter";
import { ResourceNotice } from "@/components/modules/module-about";
import { ModuleOriginLine } from "@/components/modules/module-origin";
import { ModuleRunGate } from "@/components/processes/module-run-gate";
import { PageParamsProvider } from "@/lib/module-layout/page-params";
import { getModulePanel, PanelErrorBoundary } from "@/lib/module-panels";
import { DEFAULT_CANVAS_SETTINGS, type DashboardItem } from "@/lib/dashboard-queries";
import { useIsDev, type LayoutTab, type ModuleLayout } from "@/lib/dev-queries";
import type { ModuleSummary as ModuleInfo } from "@/lib/api-types";
import { queryKeys, useModuleConfig, useUpdateModuleConfig } from "@/lib/queries";
import { toastError } from "@/lib/toast";

// Most modules show their own panel: only one with a layout.json needs the card canvas.
const DashboardCanvas = dynamic(
  () => import("@/components/dashboards/dashboard-canvas").then((m) => m.DashboardCanvas),
  { ssr: false, loading: () => <CardGridSkeleton /> },
);

/** Implicit single tab of a layout without `tabs`, named only when a Panel tab
 * sits next to it. */
const MAIN_TAB: LayoutTab = { id: "main", title: "Overview" };
export const PANEL_TAB = "panel";

const NOOP_ADD_REF = { current: null };
const NOOP = () => {};

export interface ModuleLayoutEdit {
  items: DashboardItem[];
  /** Receives ALL items: the shell merges the active tab's edits and stamps `tab`. */
  onItemsChange: (all: DashboardItem[]) => void;
  selectedIds: string[];
  onSelectionChange: (ids: string[]) => void;
  startAddRef: AddStarterRef;
  zoom: number;
  activeTab: string;
  onActiveTabChange: (id: string) => void;
}

/**
 * The module page body, top to bottom: the notice on resources, the log filter,
 * the tabs, the layout canvas or the module's TSX panel, and where the result
 * comes from. Until the results exist the run gate stands in for all but the
 * notice. The module page and both Studio modes render exactly this, so what the
 * Studio shows is what the page shows.
 */
export function ModuleLayoutPage({
  logId,
  mod,
  layout,
  edit,
}: {
  logId: string;
  mod: ModuleInfo;
  layout: ModuleLayout | null;
  edit?: ModuleLayoutEdit;
}) {
  // Deep links can reach a module the grid renders grayed-out (disabled, or the
  // log doesn't meet its manifest requirements). Mounting the panel would just
  // fail on its first query - explain instead.
  if (mod.enabled === false) return <DisabledModule logId={logId} mod={mod} />;
  if ((mod.availability?.status ?? "available") === "unavailable") {
    return (
      <EmptyState
        icon={Ban}
        title="Not available for this process"
        description={
          mod.availability?.reasons?.join(" ") || "This process doesn't meet the module's requirements."
        }
        primaryAction={
          <Button asChild variant="outline">
            <Link href={`/processes/${logId}`}>Back to the process</Link>
          </Button>
        }
      />
    );
  }
  const body = (
    // Log-scoped filter bar; re-scopes every query below through the
    // `X-FF-Event-Filter` header. Modules opt out via `frontend.log_filter`.
    <LogFilterProvider logId={logId} enabled={mod.supports_log_filter}>
      <PageParamsProvider>
        <PageBody logId={logId} mod={mod} layout={layout} edit={edit} />
        {!edit && <ModuleOriginLine logId={logId} mod={mod} />}
      </PageParamsProvider>
    </LogFilterProvider>
  );
  // Editing is never gated: a running or failed compute must not lock the
  // layout (data cards still gate themselves through CardRunGate).
  if (edit) return body;
  return (
    // Modules compute lazily: opening one starts its job if the log has no
    // results for it yet, shows live progress, and mounts the body only once
    // they exist. It sits *outside* the filter provider on purpose: the provider
    // owns the body's isolated QueryClient, which is therefore created fresh
    // after each run instead of carrying a stale miss.
    <div className="flex min-w-0 flex-col gap-4">
      {/* Above the gate: it is about whether to run the module at all. */}
      {mod.evaluates_resources && <ResourceNotice />}
      <ModuleRunGate
        logId={logId}
        moduleId={mod.id}
        deps={mod.precompute_deps ?? []}
        skeleton={<PanelBodySkeleton filterBar={mod.supports_log_filter} />}
      >
        {body}
      </ModuleRunGate>
    </div>
  );
}

function DisabledModule({ logId, mod }: { logId: string; mod: ModuleInfo }) {
  const qc = useQueryClient();
  // The PUT replaces the stored settings, so they are read first and sent back unchanged.
  const { data: cfg, isError } = useModuleConfig(mod.id);
  const failed = isError && !cfg;
  const update = useUpdateModuleConfig();
  const locked = cfg?.controlled_by_admin === true;

  // Not optimistic: showing the module starts its requests, and the API refuses them
  // until it is enabled there.
  const enable = async () => {
    if (!cfg) return;
    try {
      await update.mutateAsync({ id: mod.id, config: cfg.config, enabled: true });
      qc.setQueryData<ModuleInfo[]>(queryKeys.modules(logId), (list) =>
        list?.map((m) => (m.id === mod.id ? { ...m, enabled: true } : m)),
      );
      // The module lists of the other pages show the switch too.
      void qc.invalidateQueries({
        predicate: ({ queryKey }) => queryKey[0] === "modules" && queryKey.length === 2,
      });
    } catch (e) {
      toastError(`Could not enable ${mod.name}: ${(e as Error).message}`);
    }
  };

  return (
    <EmptyState
      icon={Power}
      title={`${mod.name} is disabled`}
      description={
        locked
          ? "An administrator manages this module. Ask them to enable it."
          : failed
            ? "Its settings could not be loaded. Enable it in the module settings."
            : "Enable it to open it here. Its settings stay as they are."
      }
      primaryAction={
        !locked &&
        !failed && (
          <Button onClick={() => void enable()} disabled={!cfg || update.isPending}>
            {update.isPending && <Loader2 className="h-4 w-4 animate-spin" />}
            Enable
          </Button>
        )
      }
      secondaryAction={
        <Button asChild variant="outline">
          <Link href={`/modules/${mod.id}`}>Module settings</Link>
        </Button>
      }
    />
  );
}

function PageBody({
  logId,
  mod,
  layout,
  edit,
}: {
  logId: string;
  mod: ModuleInfo;
  layout: ModuleLayout | null;
  edit?: ModuleLayoutEdit;
}) {
  const isDev = useIsDev();
  const Panel = getModulePanel(mod.id, { hasFrontend: mod.has_frontend });
  const hasLayout = !!layout || !!edit;
  const pageTabs = !hasLayout ? [] : layout?.tabs?.length ? layout.tabs : [MAIN_TAB];
  const allTabs = Panel ? [...pageTabs, { id: PANEL_TAB, title: "Panel" }] : pageTabs;

  // In the URL, so a reload or a shared link opens the same tab.
  const urlTab = useSearchParams().get("tab");
  const qc = useQueryClient();
  const wanted = edit ? edit.activeTab : urlTab;
  const active = allTabs.some((t) => t.id === wanted) ? wanted! : allTabs[0]?.id;
  const setActive = edit
    ? edit.onActiveTabChange
    : (id: string) => {
        const url = new URL(window.location.href);
        url.searchParams.set("tab", id);
        // No server round trip; `useSearchParams` follows it.
        window.history.replaceState(null, "", url);
      };

  if (!active) {
    return (
      <div className="rounded-xl border border-dashed border-border bg-card/40 px-6 py-16 text-center">
        <p className="text-sm text-muted-foreground">
          This module has no frontend panel or layout yet. The platform mounts its API at{" "}
          <code className="rounded bg-muted px-1 text-[11px]">/api/v1/modules/{mod.id}/…</code>.
        </p>
        {isDev && (
          <Button asChild size="sm" variant="outline" className="mt-4">
            <Link href={`/dev/studio/${encodeURIComponent(mod.id)}?log=${encodeURIComponent(logId)}`}>
              Build a layout in the Studio
            </Link>
          </Button>
        )}
      </div>
    );
  }

  const firstTab = pageTabs[0]?.id;
  const hasTabs = !!layout?.tabs?.length;
  const all = edit ? edit.items : (layout?.items ?? []);
  const onTab = (it: DashboardItem) => (it.tab ?? firstTab) === active;

  const content =
    active === PANEL_TAB && Panel ? (
      <Panel logId={logId} moduleId={mod.id} />
    ) : (
      <DashboardCanvas
        items={all.filter(onTab)}
        logId={logId}
        editing={!!edit}
        startAddRef={edit?.startAddRef ?? NOOP_ADD_REF}
        settings={DEFAULT_CANVAS_SETTINGS}
        zoom={edit?.zoom ?? 1}
        selectedIds={edit?.selectedIds}
        onSelectionChange={edit?.onSelectionChange}
        onItemsChange={
          edit
            ? (next) =>
                edit.onItemsChange([
                  ...all.filter((it) => !onTab(it)),
                  // Cards on the first tab keep `tab` unset (the implicit default).
                  ...next.map((it) =>
                    hasTabs && active !== firstTab && it.tab !== active ? { ...it, tab: active } : it,
                  ),
                ])
            : NOOP
        }
      />
    );

  const body = (
    // `resetQueries`: a panel that threw on a cached response would throw again.
    <PanelErrorBoundary key={active} onRetry={() => void qc.resetQueries()}>
      {content}
    </PanelErrorBoundary>
  );

  if (allTabs.length < 2) return body;
  return (
    <Tabs value={active} onValueChange={setActive} className="min-w-0 gap-4">
      <TabsList className="max-w-full justify-start overflow-x-auto">
        {allTabs.map((t) => (
          <TabsTrigger key={t.id} value={t.id}>
            {t.title}
          </TabsTrigger>
        ))}
      </TabsList>
      {body}
    </Tabs>
  );
}
