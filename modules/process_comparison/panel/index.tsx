"use client";

import { lazy, Suspense, useEffect, useMemo, useState, type ReactNode } from "react";
import Link from "next/link";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip as RTooltip,
  XAxis,
  YAxis,
} from "recharts";
import { ArrowDown, ArrowLeftRight, ArrowUp, GitCompareArrows, Minus } from "lucide-react";
import type { UseQueryResult } from "@tanstack/react-query";

import {
  CHART_CHROME,
  CHART_TOOLTIP_STYLE,
  ChartFrame,
  KpiGrid,
  KpiTile,
  LegendDot,
} from "@/components/dashboards/kit";
import { EmptyState } from "@/components/empty-state";
import {
  PanelBody,
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelSection,
} from "@/components/module-panel";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  CanvasSettings,
  CanvasSettingsSegmented,
} from "@/components/visualizations/canvases/shared/canvas-toolbar";
import { cn } from "@/lib/cn";
import { useTimeBounds, type TimeBounds } from "@/lib/dashboard-queries";
import type { FilterEntry } from "@/lib/api-types";
import { formatDuration, formatNumber, parseLogTime, toNaiveUtcString } from "@/lib/format";

import { DELTA_COLOR, DiffDfgCanvas, STATUS_COLOR, type DfgColorMode } from "./DiffDfgCanvas";
import { SideBySideDfg } from "./SideBySideDfg";
import { SidePicker, newSide, sideLabel, toSide, type SideState } from "./SidePicker";
import {
  sidesReady,
  useActivityDeltas,
  useBpmnDiff,
  useComparisonLogs,
  useDfgOverlay,
  useSimilarity,
  useSummaryDelta,
  useVariantDiff,
} from "./queries";
import type { DfgDiffNode, MetricKey, Side, SummaryKpi } from "./types";

// bpmn-js is most of this bundle; it is only evaluated once the BPMN tab is open.
const ComparisonBpmnCanvas = lazy(() => import("./ComparisonBpmnCanvas"));

/** A is index 0, B index 1, in every chart, table and map. */
const SIDE_COLORS = [STATUS_COLOR.only_a, STATUS_COLOR.only_b];

export function ProcessComparisonPanel({ logId }: { logId: string; moduleId: string }) {
  const logsQuery = useComparisonLogs();
  const logs = useMemo(() => logsQuery.data ?? [], [logsQuery.data]);

  // A defaults to the log the panel was opened on; B to the first other log,
  // falling back to the same log (a same-log A/B is legal - the two filters are
  // what make it a comparison).
  const [sideA, setSideA] = useState<SideState>(() => newSide(logId));
  const [sideB, setSideB] = useState<SideState | null>(null);
  const { data: bounds } = useTimeBounds(sideA.log);
  const other = logs.find((l) => l.id !== logId);

  useEffect(() => {
    if (!sideB && logs.length > 0) setSideB(newSide(other?.id ?? logId));
  }, [logs, logId, other, sideB]);

  const sides: Side[] = useMemo(() => (sideB ? [toSide(sideA), toSide(sideB)] : []), [sideA, sideB]);

  if (logsQuery.isError && !logsQuery.data) {
    return (
      <PanelError
        error={logsQuery.error}
        what="your event logs"
        onRetry={() => void logsQuery.refetch()}
      />
    );
  }
  if (logsQuery.isLoading || !sideB) {
    if (logsQuery.isSuccess && logs.length === 0) {
      return (
        <EmptyState
          icon={GitCompareArrows}
          title="No comparable logs"
          description="A comparison needs a case-centric event log that has finished importing."
          primaryAction={<ImportLink />}
        />
      );
    }
    return <PanelLoading toolbar />;
  }

  const labels = [sideLabel("A", sideA, logs), sideLabel("B", sideB, logs)];
  // Both offered while the sides are identical, so they show the same log.
  const another = logs.find((l) => l.id !== sideA.log);
  const halves = splitByTime(bounds, sideA.timeFilters);

  return (
    <PanelBody>
      <div className="grid items-center gap-3 lg:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]">
        <SidePicker
          key={sideA.id}
          letter="A · baseline"
          swatch={SIDE_COLORS[0]}
          logs={logs}
          value={sideA}
          onChange={setSideA}
        />
        <Button
          key="swap"
          type="button"
          variant="outline"
          size="sm"
          className="justify-self-center"
          onClick={() => {
            setSideA(sideB);
            setSideB(sideA);
          }}
          title="Swap A and B"
        >
          <ArrowLeftRight aria-hidden />
          Swap
        </Button>
        <SidePicker
          key={sideB.id}
          letter="B · comparison"
          swatch={SIDE_COLORS[1]}
          logs={logs}
          value={sideB}
          onChange={setSideB}
        />
      </div>

      {!sideA.seeded || !sideB.seeded ? (
        <PanelLoading />
      ) : !sidesReady(sides) ? (
        <EmptyState
          icon={GitCompareArrows}
          title="Both sides are identical"
          description="A and B are the same log with the same filter. Choose another log for one side, or give a side its own filter to compare two groups of cases. Comparing the two halves of the time range cuts the cases that run across the middle."
          primaryAction={
            another ? (
              <Button onClick={() => setSideB(newSide(another.id))}>
                <span className="max-w-56 truncate">Compare with {another.name}</span>
              </Button>
            ) : (
              <ImportLink />
            )
          }
          secondaryAction={
            halves && (
              <Button
                variant="outline"
                onClick={() => {
                  const { log, columnFilters } = sideA;
                  setSideA({ ...newSide(log, halves[0]), columnFilters });
                  setSideB({ ...newSide(log, halves[1]), columnFilters });
                }}
              >
                Compare its two halves
              </Button>
            )
          }
        />
      ) : (
        <Tabs defaultValue="summary" className="min-w-0 gap-3">
          {/* Six tabs are wider than a phone: the list scrolls, not the page. */}
          <div className="max-w-full overflow-x-auto">
            <TabsList>
              <TabsTrigger value="summary">Summary</TabsTrigger>
              <TabsTrigger value="similarity">Similarity</TabsTrigger>
              <TabsTrigger value="map">Process map</TabsTrigger>
              <TabsTrigger value="bpmn">BPMN</TabsTrigger>
              <TabsTrigger value="variants">Variants</TabsTrigger>
              <TabsTrigger value="activities">Activity deltas</TabsTrigger>
            </TabsList>
          </div>
          <TabsContent value="summary">
            <SummaryTab logId={logId} sides={sides} labels={labels} />
          </TabsContent>
          <TabsContent value="similarity">
            <SimilarityTab logId={logId} sides={sides} labels={labels} />
          </TabsContent>
          <TabsContent value="map">
            <ProcessMapTab logId={logId} sides={sides} labels={labels} />
          </TabsContent>
          <TabsContent value="bpmn">
            <BpmnTab logId={logId} sides={sides} labels={labels} />
          </TabsContent>
          <TabsContent value="variants">
            <VariantsTab logId={logId} sides={sides} labels={labels} />
          </TabsContent>
          <TabsContent value="activities">
            <ActivityDeltasTab logId={logId} sides={sides} labels={labels} />
          </TabsContent>
        </Tabs>
      )}
    </PanelBody>
  );
}

export default ProcessComparisonPanel;

function ImportLink() {
  return (
    <Button asChild>
      <Link href="/processes/import">Import another log</Link>
    </Button>
  );
}

/** The time filters of the first and the second half of a log, or of the part of it that `window`
 *  leaves, without an event in both. */
function splitByTime(bounds: TimeBounds | undefined, window: FilterEntry[]) {
  if (!bounds?.field || !bounds.min_ts || !bounds.max_ts) return null;
  const limits = (op: "gte" | "lte") =>
    window.filter((f) => f.op === op).map((f) => parseLogTime(f.value));
  const min = Math.max(Date.parse(bounds.min_ts), ...limits("gte"));
  const max = Math.min(Date.parse(bounds.max_ts), ...limits("lte"));
  // Filters are exact to the second.
  if (!(max - min >= 2000)) return null;
  const middle = (min + max) / 2;
  const field = bounds.field;
  return [
    [
      ...window.filter((f) => f.op === "gte"),
      { field, op: "lte" as const, value: toNaiveUtcString(middle - 1000) },
    ],
    [
      { field, op: "gte" as const, value: toNaiveUtcString(middle) },
      ...window.filter((f) => f.op === "lte"),
    ],
  ];
}

// --------------------------------------------------------------------------
// Shared helpers
// --------------------------------------------------------------------------

/** Every tab renders the same two things: the compared sides and their labels.
 *  Labels are indexed by side (not by log id) because both sides may be the
 *  same log under different filters. */
interface TabProps {
  /** The log the panel was opened on - the route scope that binds ctx.cache. */
  logId: string;
  sides: Side[];
  labels: string[];
}

/** Loading and failure of a tab; `children` gets the data. */
function TabResult<T>({
  query,
  what,
  loading,
  children,
}: {
  query: UseQueryResult<T>;
  what: string;
  /** Said while waiting, for a view that takes long. */
  loading?: string;
  children: (data: T) => ReactNode;
}) {
  // Also after a refresh in the background has failed: what is there stays.
  if (query.data) return children(query.data);
  if (query.isLoading) {
    return (
      <div className="space-y-3">
        {loading && <PanelNotice busy>{loading}</PanelNotice>}
        <PanelLoading />
      </div>
    );
  }
  return <PanelError error={query.error} what={what} onRetry={() => void query.refetch()} />;
}

function pct(v: number): string {
  return `${(v * 100).toFixed(1)}%`;
}

function SideName({ side, label }: { side: 0 | 1; label: string }) {
  return (
    <span className="inline-flex min-w-0 items-center gap-1.5 text-xs font-medium">
      <span
        className="size-2.5 shrink-0 rounded-sm"
        style={{ background: SIDE_COLORS[side] }}
        aria-hidden
      />
      <span className="truncate" title={label}>
        {label}
      </span>
    </span>
  );
}

function SideHeads({ labels }: { labels: string[] }) {
  return ([0, 1] as const).map((i) => (
    <TableHead key={i} className="max-w-56 text-right">
      <SideName side={i} label={labels[i]} />
    </TableHead>
  ));
}

function MapLegend({ items }: { items: { color: string; label: string }[] }) {
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
      {items.map((it) => (
        <LegendDot key={it.label} {...it} />
      ))}
    </div>
  );
}

/** Two logs of different processes: every difference below is then a name, not behaviour. */
function NothingShared({ activities }: { activities: DfgDiffNode[] }) {
  if (activities.some((a) => a.status === "shared")) return null;
  return (
    <PanelNotice tone="warning">
      A and B have no activity in common. Activities are matched by their exact name, so these are
      two different processes, or the same one with other names.
    </PanelNotice>
  );
}

// --------------------------------------------------------------------------
// Summary – headline KPI deltas (A vs B)
// --------------------------------------------------------------------------

function SummaryTab({ logId, sides, labels }: TabProps) {
  const query = useSummaryDelta(logId, sides);
  return (
    <TabResult query={query} what="the summary">
      {(data) => (
        <PanelSection
          title="Key figures"
          description={
            <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <SideName side={0} label={labels[0]} />
              <span aria-label="compared with">→</span>
              <SideName side={1} label={labels[1]} />
            </span>
          }
        >
          <KpiGrid minTileWidth={190}>
            {data.kpis.map((k) => (
              <DeltaTile key={k.key} kpi={k} />
            ))}
          </KpiGrid>
        </PanelSection>
      )}
    </TabResult>
  );
}

/** Not a `KpiTile`: its arrow says good or bad, this one more or less. Only a figure with a
 * better side is coloured: more cases or variants are neither good nor bad. */
function DeltaTile({ kpi }: { kpi: SummaryKpi }) {
  const fmt = (v: number) => (kpi.unit === "seconds" ? formatDuration(v) : formatNumber(v));
  // Darker than the map's DELTA_COLOR: this is small text, which needs more contrast.
  const color =
    kpi.delta === 0 || !kpi.lower_is_better
      ? "text-muted-foreground"
      : kpi.delta < 0
        ? "text-green-700 dark:text-green-400"
        : "text-red-700 dark:text-red-400";
  const Arrow = kpi.delta > 0 ? ArrowUp : kpi.delta < 0 ? ArrowDown : Minus;
  const sign = kpi.delta > 0 ? "+" : kpi.delta < 0 ? "-" : "";

  return (
    <div className="min-w-0 rounded-md border border-border/60 bg-muted/20 px-3 py-2">
      <div className="truncate text-[11px] tracking-wide text-muted-foreground uppercase">
        {kpi.label}
      </div>
      <div className="mt-0.5 flex flex-wrap items-baseline gap-x-1.5">
        <span className="text-xs text-muted-foreground">{fmt(kpi.value_a)}</span>
        <span className="text-muted-foreground">→</span>
        <span className="text-lg font-semibold tracking-tight">{fmt(kpi.value_b)}</span>
      </div>
      <div className={cn("mt-0.5 flex items-center gap-1 text-[11px]", color)}>
        <Arrow className="size-3 shrink-0" aria-hidden />
        <span>
          {sign}
          {fmt(Math.abs(kpi.delta)).replace("~", "")}
          {kpi.pct_delta !== null && ` (${pct(kpi.pct_delta)})`}
        </span>
      </div>
      {kpi.lower_is_better && (
        <div className="mt-0.5 text-[11px] text-muted-foreground">
          time per case, shorter is better
        </div>
      )}
    </div>
  );
}

// --------------------------------------------------------------------------
// Similarity
// --------------------------------------------------------------------------

const METRICS: { key: MetricKey; label: string; info: string }[] = [
  {
    key: "emd",
    label: "Earth Mover's Distance",
    info: "The effort of turning the variants of one side into those of the other, with their shares. 0 means identical behaviour, higher means more different.",
  },
  {
    key: "footprints_similarity",
    label: "Footprints similarity",
    info: "The share of behavioural relations both sides have: follows, parallel, start and end.",
  },
  {
    key: "variant_overlap",
    label: "Variant overlap",
    info: "The share of all variants that occur on both sides.",
  },
  {
    key: "edge_overlap",
    label: "Edge overlap",
    info: "The share of all directly-follows connections that occur on both sides.",
  },
  {
    key: "activity_overlap",
    label: "Activity overlap",
    info: "The share of all activities that occur on both sides.",
  },
];

function SimilarityTab({ logId, sides, labels }: TabProps) {
  const query = useSimilarity(logId, sides);
  return (
    <TabResult query={query} what="the similarity scores">
      {({ metrics }) => (
        <PanelSection title="How similar are the sides?" description={labels.join(" and ")}>
          <KpiGrid minTileWidth={200}>
            {METRICS.map((m) => {
              const value = metrics[m.key][0][1];
              return (
                <KpiTile
                  key={m.key}
                  label={m.label}
                  value={m.key === "emd" ? value.toFixed(3) : pct(value)}
                  hint={m.key === "emd" ? "0 = identical" : "100% = identical"}
                  info={m.info}
                />
              );
            })}
          </KpiGrid>
        </PanelSection>
      )}
    </TabResult>
  );
}

// --------------------------------------------------------------------------
// Process map diff (A vs B)
// --------------------------------------------------------------------------

const PRESENCE_LEGEND = [
  { color: STATUS_COLOR.shared, label: "Shared" },
  { color: STATUS_COLOR.only_a, label: "A only" },
  { color: STATUS_COLOR.only_b, label: "B only" },
];
const DELTA_LEGEND = [
  { color: DELTA_COLOR.up, label: "More / added" },
  { color: DELTA_COLOR.down, label: "Less / removed" },
  { color: DELTA_COLOR.same, label: "Unchanged" },
];

function ProcessMapTab({ logId, sides, labels }: TabProps) {
  const [colorMode, setColorMode] = useState<DfgColorMode>("delta");
  const [layout, setLayout] = useState<"overlay" | "side">("overlay");
  const query = useDfgOverlay(logId, sides);

  // One settings body, rendered in every pane's control cluster – the layout
  // switch has to be reachable from whichever canvas the user is looking at.
  const settings = (
    <CanvasSettings>
      <CanvasSettingsSegmented
        label="Layout"
        value={layout}
        onChange={setLayout}
        options={[
          { value: "overlay", label: "Overlay" },
          { value: "side", label: "Side by side" },
        ]}
      />
      {layout === "overlay" && (
        <CanvasSettingsSegmented
          label="Colour"
          value={colorMode}
          onChange={setColorMode}
          options={[
            { value: "delta", label: "Δ change" },
            { value: "presence", label: "Presence" },
          ]}
        />
      )}
    </CanvasSettings>
  );

  return (
    <TabResult query={query} what="the process map">
      {(data) => (
        <div className="space-y-3">
          <NothingShared activities={data.activities} />
          <PanelSection
            title="Process map"
            description={`${formatNumber(data.counts.shared_edges)} shared connections · ${formatNumber(data.counts.only_a_edges)} only in A · ${formatNumber(data.counts.only_b_edges)} only in B`}
            actions={
              layout === "overlay" && (
                <MapLegend items={colorMode === "presence" ? PRESENCE_LEGEND : DELTA_LEGEND} />
              )
            }
          >
            {layout === "side" ? (
              <div className="grid gap-3 lg:grid-cols-2">
                {(["a", "b"] as const).map((side, i) => (
                  <div key={side} className="min-w-0 space-y-1.5">
                    <SideName side={i as 0 | 1} label={labels[i]} />
                    <SideBySideDfg data={data} side={side} settings={settings} />
                  </div>
                ))}
              </div>
            ) : (
              <DiffDfgCanvas data={data} mode={colorMode} settings={settings} />
            )}
          </PanelSection>
        </div>
      )}
    </TabResult>
  );
}

// --------------------------------------------------------------------------
// BPMN diff (one inductive-miner BPMN per side, side by side, delta-highlighted)
// --------------------------------------------------------------------------

function BpmnTab({ logId, sides, labels }: TabProps) {
  // "Stacked" drops the 2-column grid so each BPMN spans the full width. A large
  // model is otherwise squeezed into half the panel; each pane also keeps its own
  // fullscreen button (canvas control cluster) for an even bigger, isolated view.
  const [layout, setLayout] = useState<"side" | "single">("side");
  const query = useBpmnDiff(logId, sides);
  // Re-mount key: the canvas ignores xml updates after mount, so it must change
  // whenever EITHER side's log or filter changes - not just the log.
  const sideKey = JSON.stringify(sides);

  const settings = (
    <CanvasSettings>
      <CanvasSettingsSegmented
        label="Layout"
        value={layout}
        onChange={setLayout}
        options={[
          { value: "side", label: "Side by side" },
          { value: "single", label: "Stacked" },
        ]}
      />
    </CanvasSettings>
  );

  return (
    <TabResult
      query={query}
      what="the BPMN diagrams"
      loading="Mining a BPMN model for each side. This can take a moment on large logs."
    >
      {(data) => (
        <div className="space-y-3">
          <NothingShared activities={data.activities} />
          <PanelSection
            title="BPMN diagrams"
            actions={
              <MapLegend
                items={[
                  { color: DELTA_COLOR.up, label: "Added / grew" },
                  { color: DELTA_COLOR.down, label: "Removed / shrank" },
                ]}
              />
            }
          >
            <div className={cn("grid gap-3", layout === "side" && "lg:grid-cols-2")}>
              {[data.xml_a, data.xml_b].map((xml, i) => (
                <div key={i} className="min-w-0 space-y-1.5">
                  <SideName side={i as 0 | 1} label={labels[i]} />
                  <div className="h-[min(560px,70vh)] w-full overflow-hidden rounded-xl border bg-card">
                    <Suspense fallback={<Skeleton className="h-full w-full" />}>
                      <ComparisonBpmnCanvas
                        key={sideKey}
                        xml={xml}
                        activities={data.activities}
                        refitKey={layout}
                        settings={settings}
                      />
                    </Suspense>
                  </div>
                </div>
              ))}
            </div>
          </PanelSection>
        </div>
      )}
    </TabResult>
  );
}

// --------------------------------------------------------------------------
// Variant diff matrix
// --------------------------------------------------------------------------

function VariantsTab({ logId, sides, labels }: TabProps) {
  const query = useVariantDiff(logId, sides);
  return (
    <TabResult query={query} what="the variants">
      {(data) => (
        <PanelSection
          title="Variants"
          description={`${formatNumber(data.total_variants)} distinct variants across both sides · showing the ${data.variants.length} that diverge most from A (share of cases).`}
        >
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="text-xs">Variant</TableHead>
                <SideHeads labels={labels} />
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.variants.map((v) => (
                <TableRow key={v.label}>
                  <TableCell className="min-w-60 whitespace-normal">
                    <span className="line-clamp-3 text-xs break-words" title={v.label}>
                      {v.label}
                    </span>
                  </TableCell>
                  {labels.map((_, i) => (
                    <TableCell key={i} className="text-right text-xs tabular-nums">
                      {v.counts[i] > 0 ? (
                        <>
                          {pct(v.shares[i])}
                          <span className="ml-1 text-muted-foreground">
                            ({formatNumber(v.counts[i])})
                          </span>
                        </>
                      ) : (
                        <span className="text-muted-foreground">–</span>
                      )}
                    </TableCell>
                  ))}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </PanelSection>
      )}
    </TabResult>
  );
}

// --------------------------------------------------------------------------
// Activity frequency / time spent deltas
// --------------------------------------------------------------------------

const TICK = { fontSize: 10, fill: "var(--muted-foreground)" };
const short = (name: string) => (name.length > 16 ? `${name.slice(0, 15)}…` : name);

function ActivityDeltasTab({ logId, sides, labels }: TabProps) {
  const query = useActivityDeltas(logId, sides);
  const activities = query.data?.activities;

  // Series are keyed by side INDEX, not log id: both sides may be the same log,
  // and a duplicated recharts dataKey would collapse the two bars into one.
  const chartData = useMemo(
    () =>
      (activities ?? []).slice(0, 15).map((row) => ({
        activity: row.activity,
        s0: Number((row.freq_shares[0] * 100).toFixed(2)),
        s1: Number((row.freq_shares[1] * 100).toFixed(2)),
      })),
    [activities],
  );

  return (
    <TabResult query={query} what="the activity deltas">
      {(data) => (
        <div className="space-y-4">
          <PanelSection
            title="Share of events per activity"
            description="The 15 activities that diverge most from A."
            contentClassName="h-96"
          >
            <ChartFrame
              legend={labels.map((label, i) => (
                <SideName key={i} side={i as 0 | 1} label={label} />
              ))}
            >
              <ResponsiveContainer
                width="100%"
                height="100%"
                initialDimension={{ width: 1, height: 1 }}
              >
                <BarChart data={chartData} margin={{ top: 8, right: 8, bottom: 8, left: 0 }}>
                  <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />
                  <XAxis
                    dataKey="activity"
                    angle={-35}
                    textAnchor="end"
                    interval={0}
                    height={72}
                    tickFormatter={short}
                    tick={TICK}
                    stroke={CHART_CHROME.axis}
                  />
                  <YAxis
                    width={44}
                    tick={TICK}
                    tickFormatter={(v: number) => `${v}%`}
                    stroke={CHART_CHROME.axis}
                  />
                  <RTooltip
                    isAnimationActive={false}
                    cursor={{ fill: "var(--muted)", fillOpacity: 0.5 }}
                    formatter={(v) => `${v}%`}
                    contentStyle={CHART_TOOLTIP_STYLE}
                    itemStyle={{ color: "var(--foreground)" }}
                  />
                  {labels.map((label, i) => (
                    <Bar
                      key={i}
                      dataKey={`s${i}`}
                      name={label}
                      fill={SIDE_COLORS[i]}
                      isAnimationActive={false}
                    />
                  ))}
                </BarChart>
              </ResponsiveContainer>
            </ChartFrame>
          </PanelSection>

          <PanelSection
            title="Share and time spent"
            description="The share of all events of the side, then the average time spent at the activity: until the next event of the same case. The 40 activities that diverge most from A."
          >
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="text-xs">Activity</TableHead>
                  <SideHeads labels={labels} />
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.activities.slice(0, 40).map((row) => (
                  <TableRow key={row.activity}>
                    <TableCell className="min-w-40 text-xs break-words whitespace-normal">
                      {row.activity}
                    </TableCell>
                    {labels.map((_, i) => (
                      <TableCell key={i} className="text-right text-xs tabular-nums">
                        {pct(row.freq_shares[i])}
                        <span className="ml-1 text-muted-foreground">
                          {row.avg_sojourn_s[i] > 0 ? formatDuration(row.avg_sojourn_s[i]) : "–"}
                        </span>
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </PanelSection>
        </div>
      )}
    </TabResult>
  );
}
