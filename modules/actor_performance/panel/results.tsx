"use client";

/**
 * The decomposition: behavior classes, log-wide mix, per-transition table.
 *
 * Behavior-class colors are fixed identity hues (never re-assigned by rank). Classes
 * are always ALSO named in text (legend, cards, table) - color never carries identity
 * alone.
 */

import { memo, useCallback, useMemo, useState } from "react";
import { ChevronDown } from "lucide-react";

import { CHART_CHROME, KpiGrid, KpiTile, seriesColor } from "@/components/dashboards/kit";
import { PanelNotice, PanelSection } from "@/components/module-panel";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { cn } from "@/lib/cn";
import { formatDuration, formatNumber } from "@/lib/format";

// ── behavior classes (fixed order = stacked-segment order) ──────────────────

const CLASSES = [
  {
    key: "continuation",
    label: "Continuation",
    desc: "Same actor continued directly with the next step.",
  },
  {
    key: "interruption",
    label: "Interruption",
    desc: "Same actor did both steps but worked on something else in between.",
  },
  {
    key: "handover_idle",
    label: "Handover (idle)",
    desc: "Another actor took over after having been idle (or with no earlier work).",
  },
  {
    key: "handover_prioritized",
    label: "Handover (prioritized)",
    desc: "Another actor squeezed the step in while mid another task.",
  },
  {
    key: "handover_deprioritized",
    label: "Handover (deprioritized)",
    desc: "Another actor finished other work first before taking the step.",
  },
  {
    key: "unclassified",
    label: "Unclassified",
    desc: "Transitions the classification did not match (should be rare).",
  },
] as const;

type ClassKey = (typeof CLASSES)[number]["key"];

/** "Unclassified" is a neutral outside the categorical set. */
const classColor = (key: ClassKey) =>
  key === "unclassified"
    ? CHART_CHROME.muted
    : seriesColor(CLASSES.findIndex((c) => c.key === key));

// ── result types (mirror module.py RESULT_SCHEMA = 1) ───────────────────────

interface ClassStats {
  count: number;
  percentage: number;
  mean_hours: number;
  median_hours?: number;
  p90_hours?: number;
}

interface EdgeRow {
  source_activity: string;
  source_lifecycle: string;
  sink_activity: string;
  sink_lifecycle: string;
  count: number;
  behaviors: Record<string, ClassStats>;
}

export interface ApResult {
  status: string;
  generated_at?: string;
  runtime_seconds?: number;
  params?: { edge_min_freq: number; max_edges: number };
  input?: {
    events: number;
    cases: number;
    resources: number;
    dropped_null_resource: number;
    has_lifecycle: boolean;
  };
  graph?: { task_instances: number; df_case_edges: number };
  behavior_totals?: Record<string, ClassStats>;
  edges?: EdgeRow[];
  truncated?: boolean;
}

const hours = (h: number | undefined) => formatDuration(h != null ? h * 3600 : null);
const pct = (p: number | undefined) => `${((p ?? 0) * 100).toFixed(1)}%`;

const present = (stats: Record<string, ClassStats>) =>
  CLASSES.filter((c) => (stats[c.key]?.count ?? 0) > 0);

function Swatch({ of }: { of: ClassKey }) {
  return (
    <span
      aria-hidden
      className="h-2.5 w-2.5 shrink-0 rounded-full"
      style={{ background: classColor(of) }}
    />
  );
}

/** One 100% stacked bar with 2px gaps. */
function MixBar({ stats, className }: { stats: Record<string, ClassStats>; className?: string }) {
  const classes = present(stats);
  const text = (key: ClassKey, label: string) =>
    `${label}: ${pct(stats[key]?.percentage)} · mean ${hours(stats[key]?.mean_hours)}`;
  return (
    <div
      role="img"
      aria-label={classes.map((c) => text(c.key, c.label)).join(", ")}
      className={cn("flex w-full gap-0.5 overflow-hidden rounded-full", className)}
    >
      {classes.map((c) => (
        <div
          key={c.key}
          title={text(c.key, c.label)}
          style={{
            width: `${Math.max((stats[c.key]?.percentage ?? 0) * 100, 1)}%`,
            background: classColor(c.key),
          }}
        />
      ))}
    </div>
  );
}

export function ClassExplainer() {
  return (
    <PanelSection
      title="What the classes mean"
      description="Run the analysis to see how much waiting time each behavior contributes on this log. The graph is cleared after every run - nothing stays in the graph engine."
    >
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        {CLASSES.filter((c) => c.key !== "unclassified").map((c) => (
          <div key={c.key} className="rounded-md border p-2.5 text-xs">
            <div className="flex items-center gap-1.5 font-medium">
              <Swatch of={c.key} />
              {c.label}
            </div>
            <p className="mt-1 text-muted-foreground">{c.desc}</p>
          </div>
        ))}
      </div>
    </PanelSection>
  );
}

export function Results({ data }: { data: ApResult }) {
  const edges = data.edges ?? [];
  const dropped = data.input?.dropped_null_resource ?? 0;
  return (
    <>
      <KpiGrid minTileWidth={115}>
        <KpiTile label="Events" value={formatNumber(data.input?.events)} />
        <KpiTile label="Cases" value={formatNumber(data.input?.cases)} />
        <KpiTile label="Actors" value={formatNumber(data.input?.resources)} />
        <KpiTile label="Task instances" value={formatNumber(data.graph?.task_instances)} />
        <KpiTile
          label="Transitions"
          value={formatNumber(edges.length)}
          hint={data.truncated ? "capped" : undefined}
        />
        <KpiTile label="Runtime" value={formatDuration(data.runtime_seconds)} />
      </KpiGrid>

      {dropped > 0 && (
        <PanelNotice tone="warning">
          {formatNumber(dropped)} events without a resource were excluded - the analysis needs to
          know who performed each step.
        </PanelNotice>
      )}

      <BehaviorMix totals={data.behavior_totals ?? {}} />
      <Transitions edges={edges} truncated={Boolean(data.truncated)} />
    </>
  );
}

function BehaviorMix({ totals }: { totals: Record<string, ClassStats> }) {
  const classes = present(totals);
  const maxMean = Math.max(...classes.map((c) => totals[c.key]?.mean_hours ?? 0), 0);
  return (
    <PanelSection
      title="Behavior mix across the log"
      description="Share of case transitions per behavior, and the mean wait each one carries."
      contentClassName="space-y-4"
    >
      <MixBar stats={totals} className="h-3" />
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        {classes.map((c) => {
          const s = totals[c.key];
          return (
            <div key={c.key} className="space-y-1.5 rounded-md border p-2.5 text-xs" title={c.desc}>
              <ClassHeading of={c.key} label={c.label} stats={s} />
              <div className="flex items-center gap-2">
                <div className="h-1.5 grow overflow-hidden rounded-full bg-muted" aria-hidden>
                  <div
                    className="h-full rounded-full"
                    style={{
                      width: `${maxMean > 0 ? ((s?.mean_hours ?? 0) / maxMean) * 100 : 0}%`,
                      background: classColor(c.key),
                    }}
                  />
                </div>
                <span className="shrink-0 tabular-nums">
                  {hours(s?.mean_hours)} <span className="text-muted-foreground">mean wait</span>
                </span>
              </div>
            </div>
          );
        })}
      </div>
    </PanelSection>
  );
}

function ClassHeading({ of, label, stats }: { of: ClassKey; label: string; stats?: ClassStats }) {
  return (
    <div className="flex items-center justify-between gap-2">
      <span className="inline-flex min-w-0 items-center gap-1.5 font-medium">
        <Swatch of={of} />
        <span className="truncate">{label}</span>
      </span>
      <span className="shrink-0 tabular-nums text-muted-foreground">
        {formatNumber(stats?.count)} · {pct(stats?.percentage)}
      </span>
    </div>
  );
}

const SHOW_LIMIT = 150;

const edgeKey = (e: EdgeRow) =>
  `${e.source_activity}|${e.source_lifecycle}|${e.sink_activity}|${e.sink_lifecycle}`;

function Transitions({ edges, truncated }: { edges: EdgeRow[]; truncated: boolean }) {
  const [filter, setFilter] = useState("");
  const [sort, setSort] = useState<"count" | "mean">("count");
  const [open, setOpen] = useState<string | null>(null);
  const toggle = useCallback((key: string) => setOpen((o) => (o === key ? null : key)), []);

  const rows = useMemo(() => {
    const q = filter.trim().toLowerCase();
    const out = q
      ? edges.filter((e) => `${e.source_activity} ${e.sink_activity}`.toLowerCase().includes(q))
      : edges;
    if (sort === "count") return out;
    return [...out].sort(
      (a, b) => (b.behaviors.all?.mean_hours ?? 0) - (a.behaviors.all?.mean_hours ?? 0),
    );
  }, [edges, filter, sort]);

  return (
    <PanelSection
      title="Transitions"
      description={
        <>
          Waiting time between consecutive steps of a case, decomposed by behavior. Click a row for
          the full breakdown.
          {truncated && " The run was capped at the most frequent transitions."}
        </>
      }
      actions={
        <>
          <input
            type="search"
            aria-label="Filter activities"
            placeholder="Filter activities…"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            className="h-9 w-48 rounded-md border border-input bg-transparent px-3 text-sm outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50"
          />
          <Select value={sort} onValueChange={(v) => setSort(v as "count" | "mean")}>
            <SelectTrigger className="w-40" aria-label="Sort transitions">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="count">Most frequent</SelectItem>
              <SelectItem value="mean">Slowest (mean)</SelectItem>
            </SelectContent>
          </Select>
        </>
      }
    >
      <Table className="text-xs">
        <TableHeader>
          <TableRow>
            <TableHead>Transition</TableHead>
            <TableHead className="w-20 text-right">Count</TableHead>
            <TableHead className="w-24 text-right">Mean wait</TableHead>
            <TableHead className="w-48">Behavior mix</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.slice(0, SHOW_LIMIT).map((e) => {
            const key = edgeKey(e);
            return <EdgeRows key={key} edge={e} open={open === key} onToggle={toggle} />;
          })}
        </TableBody>
      </Table>
      {rows.length > SHOW_LIMIT && (
        <p className="py-2 text-center text-xs text-muted-foreground">
          Showing {SHOW_LIMIT} of {rows.length} transitions - use the filter to narrow down.
        </p>
      )}
      {rows.length === 0 && (
        <p className="py-6 text-center text-xs text-muted-foreground">
          {filter ? "No transition matches the filter." : "No transition occurs often enough."}
        </p>
      )}
    </PanelSection>
  );
}

/** Memoised: typing in the filter must not render 150 unchanged rows again. */
const EdgeRows = memo(function EdgeRows({
  edge,
  open,
  onToggle,
}: {
  edge: EdgeRow;
  open: boolean;
  onToggle: (key: string) => void;
}) {
  return (
    <>
      <TableRow className="cursor-pointer" onClick={() => onToggle(edgeKey(edge))}>
        <TableCell className="min-w-44 whitespace-normal">
          {/* The row takes the mouse, this button the keyboard; its click bubbles to the row. */}
          <button
            type="button"
            aria-expanded={open}
            className="flex w-full items-start gap-1.5 rounded-sm text-left outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
          >
            <ChevronDown
              aria-hidden
              className={cn(
                "mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground transition-transform",
                !open && "-rotate-90",
              )}
            />
            <span className="min-w-0 break-words">
              <Step activity={edge.source_activity} lifecycle={edge.source_lifecycle} />
              <span className="mx-1.5 text-muted-foreground">→</span>
              <Step activity={edge.sink_activity} lifecycle={edge.sink_lifecycle} />
            </span>
          </button>
        </TableCell>
        <TableCell className="text-right tabular-nums">{formatNumber(edge.count)}</TableCell>
        <TableCell className="text-right tabular-nums">
          {hours(edge.behaviors.all?.mean_hours)}
        </TableCell>
        <TableCell className="min-w-32">
          <MixBar stats={edge.behaviors} className="h-2" />
        </TableCell>
      </TableRow>
      {open && (
        <TableRow className="bg-muted/20 hover:bg-muted/20">
          <TableCell colSpan={4} className="whitespace-normal p-3">
            <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
              {present(edge.behaviors).map((c) => {
                const s = edge.behaviors[c.key];
                return (
                  <div key={c.key} className="rounded-md border bg-background p-2.5" title={c.desc}>
                    <ClassHeading of={c.key} label={c.label} stats={s} />
                    <dl className="mt-1.5 grid grid-cols-3 gap-1">
                      <Figure label="mean" value={hours(s?.mean_hours)} />
                      <Figure label="median" value={hours(s?.median_hours)} />
                      <Figure label="p90" value={hours(s?.p90_hours)} />
                    </dl>
                  </div>
                );
              })}
            </div>
          </TableCell>
        </TableRow>
      )}
    </>
  );
});

function Step({ activity, lifecycle }: { activity: string; lifecycle: string }) {
  return (
    <>
      <span className="font-medium">{activity}</span>
      {lifecycle && <span className="ml-1 text-muted-foreground">·{lifecycle}</span>}
    </>
  );
}

function Figure({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="tabular-nums">{value}</dd>
    </div>
  );
}
