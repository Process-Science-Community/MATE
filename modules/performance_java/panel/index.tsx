"use client";

import { useState } from "react";
import type { ReactNode } from "react";
import Link from "next/link";
import { Clock } from "lucide-react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip as ChartTooltip,
  XAxis,
  YAxis,
} from "recharts";

import {
  CHART_CHROME,
  CHART_TOOLTIP_STYLE,
  ChartFrame,
  InfoHint,
  KpiGrid,
  KpiTile,
  seriesColor,
} from "@/components/dashboards/kit";
import { EmptyState } from "@/components/empty-state";
import {
  PanelBody,
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelSection,
} from "@/components/module-panel";
import { Skeleton } from "@/components/ui/skeleton";
import { Slider } from "@/components/ui/slider";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { activityHref } from "@/lib/dashboards/drill";
import { formatDuration, formatNumber } from "@/lib/format";

import {
  usePerformanceActivities,
  usePerformanceKpis,
  usePerformanceTransitions,
} from "./queries";
import type { ActivityRow, PerformanceKpis, TransitionRow } from "./queries";

// Bars are ranked by total time, so the top of the list is where the process
// actually loses time. More than ~25 rows stops being a ranking and starts
// being the table below it.
const MIN_ROWS = 5;
const MAX_ROWS = 25;
const ROW_HEIGHT = 28;
const AXIS = {
  stroke: CHART_CHROME.axis,
  tick: { fontSize: 10, fill: CHART_CHROME.muted },
} as const;

function pct(share: number | undefined): string {
  return share === undefined ? "-" : `${(share * 100).toFixed(1)}%`;
}

function seconds(value: number | undefined): string {
  return value === undefined ? "-" : formatDuration(value);
}

function count(value: number | undefined): string {
  return value === undefined ? "-" : formatNumber(value);
}

export function Panel({ logId }: { logId: string; moduleId: string }) {
  const kpis = usePerformanceKpis(logId);
  const activities = usePerformanceActivities(logId);
  const transitions = usePerformanceTransitions(logId);
  const [tab, setTab] = useState("activities");
  const [topN, setTopN] = useState(10);

  const activityRows = (activities.data?.activities ?? []).slice(0, topN);
  const transitionRows = (transitions.data?.transitions ?? []).slice(0, topN);

  return (
    <PanelBody>
      {kpis.isError && !kpis.data ? (
        <PanelError
          error={kpis.error}
          what="the performance figures"
          onRetry={() => void kpis.refetch()}
        />
      ) : (
        <KpiStrip data={kpis.data} />
      )}

      <Tabs value={tab} onValueChange={setTab} className="gap-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <TabsList>
            <TabsTrigger value="activities">Activities</TabsTrigger>
            <TabsTrigger value="handoffs">Hand-offs</TabsTrigger>
          </TabsList>
          <div className="flex items-center gap-3">
            <span className="w-12 text-xs tabular-nums text-muted-foreground">Top {topN}</span>
            <Slider
              className="w-40"
              value={[topN]}
              min={MIN_ROWS}
              max={MAX_ROWS}
              step={5}
              aria-label="How many rows to rank"
              onValueChange={(next: number[]) => setTopN(next[0] ?? topN)}
            />
          </div>
        </div>

        <TabsContent value="activities">
          <Ranking
            query={activities}
            title="Where cases spend the most time"
            hint={
              <InfoHint label="What is time spent?">
                Time spent is the wall-clock gap from an event until the case&apos;s next event -
                the wait plus the work. A case&apos;s last event has no gap and is left out of the
                averages.
              </InfoHint>
            }
            what="the activity ranking"
            emptyText="No activity timings for this log."
            valueLabel="Total time spent"
            bars={activityRows.map((r) => ({
              label: r.activity,
              value: r.total_dwell_seconds ?? 0,
            }))}
            kept={activities.data?.activities.length ?? 0}
          >
            <ActivityTable logId={logId} rows={activityRows} />
          </Ranking>
        </TabsContent>

        <TabsContent value="handoffs">
          <Ranking
            query={transitions}
            title="Hand-offs with the longest wait"
            hint={
              <InfoHint label="What is a hand-off's wait?">
                The wall-clock gap from the first activity&apos;s event to the next event of the
                same case. It still contains the first activity&apos;s own work.
              </InfoHint>
            }
            what="the hand-off ranking"
            emptyText="No hand-offs for this log."
            valueLabel="Total wait"
            bars={transitionRows.map((r) => ({
              label: `${r.from_activity} → ${r.to_activity}`,
              value: r.total_wait_seconds ?? 0,
            }))}
            kept={transitions.data?.transitions.length ?? 0}
          >
            <TransitionTable logId={logId} rows={transitionRows} />
          </Ranking>
        </TabsContent>
      </Tabs>
    </PanelBody>
  );
}

/** One tab: the ranked bars, and the table with the same rows. */
function Ranking({
  query,
  title,
  hint,
  what,
  emptyText,
  valueLabel,
  bars,
  kept,
  children,
}: {
  query: {
    data?: { truncated: boolean };
    isError: boolean;
    error: unknown;
    refetch: () => unknown;
  };
  title: string;
  hint: ReactNode;
  what: string;
  emptyText: string;
  valueLabel: string;
  bars: { label: string; value: number }[];
  /** Rows the worker sent. */
  kept: number;
  children: ReactNode;
}) {
  if (query.isError && !query.data) {
    return <PanelError error={query.error} what={what} onRetry={() => void query.refetch()} />;
  }
  if (!query.data) return <PanelLoading />;
  return (
    <PanelSection title={title} hint={hint} contentClassName="space-y-4">
      {bars.length === 0 ? (
        <EmptyState icon={Clock} title={emptyText} className="py-8" />
      ) : (
        <>
          <RankChart rows={bars} valueLabel={valueLabel} />
          {children}
        </>
      )}
      {/* The worker caps its output; say so rather than letting the tail vanish. */}
      {query.data.truncated && (
        <PanelNotice>
          Ranking capped at {formatNumber(kept)} rows - filter the log to see the rest.
        </PanelNotice>
      )}
    </PanelSection>
  );
}

/** Headline figures. Tiles for metrics the log can't support are omitted, not
 * rendered empty - the Java worker leaves those keys out entirely. */
function KpiStrip({ data }: { data: PerformanceKpis | undefined }) {
  if (!data) {
    return (
      <div role="status" aria-label="Loading">
        <KpiGrid>
          {[0, 1, 2, 3, 4, 5, 6].map((i) => (
            <Skeleton key={i} className="h-20 w-full" />
          ))}
        </KpiGrid>
      </div>
    );
  }

  return (
    <KpiGrid>
      <KpiTile
        label="Cases"
        value={count(data.cases)}
        hint={data.events !== undefined ? `${formatNumber(data.events)} events` : undefined}
      />
      <KpiTile
        label="Variants"
        value={count(data.variants)}
        hint={
          data.events_per_case !== undefined
            ? `${data.events_per_case.toFixed(1)} events per case`
            : undefined
        }
        info="Distinct paths cases take through the process. Many variants means little standardisation."
      />
      <KpiTile
        label="Avg cycle time"
        value={seconds(data.cycle_time_avg_seconds)}
        hint="first → last event"
        info="Wall-clock duration of a case, averaged. It includes waiting, so a few very slow cases pull it up."
      />
      <KpiTile
        label="Median cycle time"
        value={seconds(data.cycle_time_median_seconds)}
        hint="half of cases are faster"
      />
      <KpiTile
        label="P90 cycle time"
        value={seconds(data.cycle_time_p90_seconds)}
        hint="the slowest 10% take longer"
      />
      <KpiTile
        label="Throughput"
        value={
          data.throughput_cases_per_day === undefined
            ? "-"
            : `${data.throughput_cases_per_day.toFixed(1)} cases/day`
        }
        hint="over the log's time span"
        info="Cases divided by the calendar span of the log - the volume the process sustained, not its speed."
      />
      {data.processing_time_avg_seconds !== undefined && (
        <KpiTile
          label="Avg processing time"
          value={seconds(data.processing_time_avg_seconds)}
          hint="work per case"
          info="Sum of the events' own durations (start → end_timestamp) per case. Only available when the log records an end timestamp."
        />
      )}
      {data.waiting_time_share !== undefined && (
        <KpiTile
          label="Waiting share"
          value={pct(data.waiting_time_share)}
          hint="of cycle time"
          info="How much of a case's duration is neither work nor recorded - queueing between steps."
        />
      )}
      {data.resources !== undefined && (
        <KpiTile label="Resources" value={count(data.resources)} hint="distinct actors" />
      )}
    </KpiGrid>
  );
}

/** One series, one colour, ranked bars - the length already encodes the value,
 * so hue stays free (kit convention, same as the dashboard cards). */
function RankChart({
  rows,
  valueLabel,
}: {
  rows: { label: string; value: number }[];
  valueLabel: string;
}) {
  // On a phone the names get less width, so they wrap onto up to four lines.
  const narrow = window.innerWidth < 640;
  return (
    <div style={{ height: rows.length * (narrow ? 44 : ROW_HEIGHT) + 32 }}>
      <ChartFrame>
        <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
          <BarChart layout="vertical" data={rows} margin={{ left: 0, right: 24, top: 4, bottom: 4 }}>
            <CartesianGrid stroke={CHART_CHROME.grid} horizontal={false} />
            <XAxis type="number" tickFormatter={formatDuration} minTickGap={16} {...AXIS} />
            <YAxis
              type="category"
              dataKey="label"
              width={narrow ? 110 : 170}
              // Every bar keeps its name; recharts drops every other one by default.
              interval={0}
              // What fits next to a bar; the table below has the full name.
              tickFormatter={(name: string) => (name.length > 40 ? `${name.slice(0, 39)}…` : name)}
              {...AXIS}
            />
            <ChartTooltip
              // recharts types the value as `ValueType` (string | number | array);
              // the series is seconds, so narrow it here rather than at the axis.
              formatter={(value) =>
                [formatDuration(Number(value)), valueLabel] as [string, string]
              }
              contentStyle={CHART_TOOLTIP_STYLE}
            />
            <Bar
              dataKey="value"
              radius={[0, 3, 3, 0]}
              fill={seriesColor(0)}
              isAnimationActive={false}
            />
          </BarChart>
        </ResponsiveContainer>
      </ChartFrame>
    </div>
  );
}

function ActivityTable({ logId, rows }: { logId: string; rows: ActivityRow[] }) {
  const withProcessing = rows.some((r) => r.avg_processing_seconds !== undefined);
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Activity</TableHead>
          <TableHead className="text-right">Total time spent</TableHead>
          <TableHead className="text-right">Share</TableHead>
          <TableHead className="text-right">Median time spent</TableHead>
          <TableHead className="text-right">P90 time spent</TableHead>
          {withProcessing && <TableHead className="text-right">Avg processing</TableHead>}
          <TableHead className="text-right">Occurrences</TableHead>
          <TableHead className="text-right">Cases</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.activity}>
            <TableCell className="max-w-48 truncate sm:max-w-xs font-medium" title={row.activity}>
              {/* The activity entity view is the canonical place an activity
                  name goes - same target the dashboard cards drill to. */}
              <Link href={activityHref(logId, row.activity)} className="hover:underline">
                {row.activity}
              </Link>
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {seconds(row.total_dwell_seconds)}
            </TableCell>
            <TableCell className="text-right tabular-nums">{pct(row.dwell_share)}</TableCell>
            <TableCell className="text-right tabular-nums">
              {seconds(row.median_dwell_seconds)}
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {seconds(row.p90_dwell_seconds)}
            </TableCell>
            {withProcessing && (
              <TableCell className="text-right tabular-nums">
                {seconds(row.avg_processing_seconds)}
              </TableCell>
            )}
            <TableCell className="text-right tabular-nums">{count(row.occurrences)}</TableCell>
            <TableCell className="text-right tabular-nums">{count(row.cases)}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function TransitionTable({ logId, rows }: { logId: string; rows: TransitionRow[] }) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Hand-off</TableHead>
          <TableHead className="text-right">Total wait</TableHead>
          <TableHead className="text-right">Share</TableHead>
          <TableHead className="text-right">Median wait</TableHead>
          <TableHead className="text-right">P90 wait</TableHead>
          <TableHead className="text-right">Occurrences</TableHead>
          <TableHead className="text-right">Cases</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={`${row.from_activity}→${row.to_activity}`}>
            {/* Wraps on a phone: cut off, the second activity would be missing there. */}
            <TableCell
              className="max-w-48 whitespace-normal font-medium sm:max-w-xs sm:truncate"
              title={`${row.from_activity} → ${row.to_activity}`}
            >
              <Link href={activityHref(logId, row.from_activity)} className="hover:underline">
                {row.from_activity}
              </Link>
              <span className="px-1 text-muted-foreground">→</span>
              <Link href={activityHref(logId, row.to_activity)} className="hover:underline">
                {row.to_activity}
              </Link>
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {seconds(row.total_wait_seconds)}
            </TableCell>
            <TableCell className="text-right tabular-nums">{pct(row.wait_share)}</TableCell>
            <TableCell className="text-right tabular-nums">
              {seconds(row.median_wait_seconds)}
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {seconds(row.p90_wait_seconds)}
            </TableCell>
            <TableCell className="text-right tabular-nums">{count(row.occurrences)}</TableCell>
            <TableCell className="text-right tabular-nums">{count(row.cases)}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

export default Panel;
