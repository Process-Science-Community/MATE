/**
 * Public TS SDK for module frontends.
 *
 * Module panels and widgets are bundled with these specifiers marked
 * **external** by `apps/web/scripts/bundle-modules.mjs`. At runtime, the
 * host's `window.__FF_RUNTIME__` resolves them to the platform's single
 * instances (see `apps/web/lib/module-runtime.ts`), so a module's
 * `<Button>` is byte-identical to the host's and React hook context flows
 * across module boundaries.
 *
 * Authors should import from this package rather than reaching into the
 * host's `@/` aliases directly – the indirection lets the platform evolve
 * its internal layout without breaking installed modules.
 */

// Cross-module widget loader (§7.7).
export { useWidget } from "@/lib/module-widgets";
export type { WidgetProps } from "@/lib/module-widgets";

// The shared widget kit — build cards from these rather than a private
// `_kit.tsx`, so every module's cards read as one product (§7 Widgets).
export {
  CardShell,
  CardEmpty,
  CardError,
  CardSection,
  KpiTile,
  KpiGrid,
  ChartFrame,
  LegendDot,
  InfoHint,
  WidgetHelpBody,
  hasHelp,
  SERIES_SLOTS,
  SERIES_COLORS,
  SEQUENTIAL_STEPS,
  CHART_CHROME,
  CHART_TOOLTIP_STYLE,
  seriesColor,
  sequentialScale,
  divergingScale,
  statusColor,
  type StatusRole,
} from "@/components/dashboards/kit";

// The frame of a module page: body, toolbar, fields, sections, and its loading, error and
// job states.
export {
  PanelBody,
  PanelToolbar,
  PanelField,
  SelectField,
  NumberField,
  SwitchField,
  MultiSelectField,
  PanelSection,
  PanelSplit,
  PanelLoading,
  PanelError,
  PanelNotice,
  PanelProgress,
  usePanelJob,
  type PanelJob,
  type PanelOption,
} from "@/components/module-panel";

// The whole panel, and the dashboard card, of a "metrics over time" module.
export {
  MetricsOverTime,
  MetricTrend,
  type OverTimeMetric,
} from "@/components/module-panel/metrics-over-time";
export { EmptyState } from "@/components/empty-state";
export { AiGuidanceCard } from "@/components/ai/ai-guidance-card";

// The primitives below the frame, for what its fields do not cover.
export * from "@/components/ui/alert-dialog";
export * from "@/components/ui/badge";
export * from "@/components/ui/button";
export * from "@/components/ui/card";
export * from "@/components/ui/input";
export * from "@/components/ui/label";
export * from "@/components/ui/radio-group";
export * from "@/components/ui/scroll-area";
export * from "@/components/ui/select";
export * from "@/components/ui/separator";
export * from "@/components/ui/skeleton";
export * from "@/components/ui/slider";
export * from "@/components/ui/switch";
export * from "@/components/ui/table";
export * from "@/components/ui/tabs";
export * from "@/components/ui/tooltip";

// Node-link diagrams: the canvas, the layout (`useElkGraph`, in a worker), its edges
// (`ElkEdge`) and the toolbar. `canvas-controls` also has the zoom helpers for bpmn-js.
export * from "@/components/visualizations/canvases/shared/canvas-shell";
export * from "@/components/visualizations/canvases/shared/canvas-controls";
export * from "@/components/visualizations/canvases/shared/canvas-toolbar";
export * from "@/components/visualizations/canvases/shared/canvas-skeleton";
export {
  useVizSettings,
  selectDfg,
  selectPetri,
  selectProcessTree,
  selectHeuristics,
  selectNodePositions,
} from "@/lib/stores/visualization-settings";

// The platform's log filter: column filters and the time range.
export { DashboardFilterBar } from "@/components/dashboards/dashboard-filter-bar";
export { DashboardTimeRange } from "@/components/dashboards/dashboard-time-range";
export { useEventColumns, useTimeBounds } from "@/lib/dashboard-queries";

// Explanations written by the language model an administrator configured.
export { useModuleGuidance, useRegenerateModuleGuidance } from "@/lib/ai-guidance";
export { useAiConfig } from "@/lib/ai-queries";

// The page of a module that runs third-party plugins: form, runs, results.
export {
  PluginWorkspace,
  usePluginRuns,
  RunButton,
  ConfirmButton,
  UploadButton,
  SearchSelect,
  type PluginOutput,
  type PluginRun,
  type PluginRuns,
  type PluginViewData,
  type SearchOption,
} from "@/components/module-panel/plugin-workspace";

// Drill-down: navigating from a card to the page behind a number.
// `variantHref`/`activityHref` are the canonical entity views — link variants
// and activities there (with `next/link`) wherever a module renders them.
export {
  DRILL_PARAMS,
  resolveDrillHref,
  drillLabel,
  modulePath,
  variantHref,
  activityHref,
  useDrillParams,
} from "@/lib/dashboards/drill";
export type { DrillTarget, DrillHandler } from "@/lib/dashboards/drill";

// Which settings bucket a rendered visualization reads/writes. A widget that
// builds its own settings provider should resolve its scope as
// `props.scope ?? useCardScope() ?? panelScope(moduleId)` so the same component
// works both on a dashboard card and inside the module's panel.
export {
  useCardScope,
  cardScope,
  panelScope,
  isCardScope,
} from "@/lib/dashboards/card-scope";

// HTTP and event stream (SSE) client primitives.
export { api, rawFetch, ApiError } from "@/lib/api";
export { subscribeBus, subscribeJob } from "@/lib/ws";

// Formatting + class-name helpers.
export { cn } from "@/lib/cn";
export {
  formatNumber,
  formatDuration,
  formatDurationShort,
  formatRelative,
  // Times of a log have no zone: these read and show them as the file says.
  parseLogTime,
  formatLogTime,
} from "@/lib/format";

export const SDK_VERSION = "0.2.0";
