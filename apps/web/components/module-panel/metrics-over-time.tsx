"use client";

import { useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceArea,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { LineChart as LineChartIcon } from "lucide-react";

import { EmptyState } from "@/components/empty-state";
import {
  MultiSelectField,
  NumberField,
  PanelBody,
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelSection,
  PanelToolbar,
  SelectField,
  SwitchField,
} from "@/components/module-panel";
import { driftBands, shadedRange, type Band, type Drift } from "@/components/module-panel/drift-bands";
import { ChartFrame, LegendDot } from "@/components/dashboards/kit/chart-frame";
import { CHART_CHROME, SERIES_SLOTS, seriesColor } from "@/components/dashboards/kit/palette";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import { formatDuration, formatLogTime, formatNumber, parseLogTime } from "@/lib/format";

/**
 * The whole panel of a "metrics over time" module: slice the log along the timeline,
 * pick metrics, read them on one chart, with the drifts CV4CDD found shaded behind.
 * `MetricTrend` is the same series as a dashboard card with one metric.
 *
 * Both expect `GET /api/v1/modules/{moduleId}/timeseries` to answer with
 * `{ mode, metric_keys, slices: [{ label, start, end, n_cases, n_events, metrics }] }` for
 * `mode=calendar|absolute|sliding` plus `granularity`, `slices` or `window` + `step`.
 */
export interface OverTimeMetric {
  label: string;
  /** `duration` = seconds, `percent` = 0–100. Default: a plain number. */
  unit?: "duration" | "percent";
  /** An `InfoHint` for the chart title while this is the only metric shown. */
  hint?: ReactNode;
}

type Mode = "calendar" | "absolute" | "sliding";

interface Slice {
  label: string;
  start: string | null;
  end: string | null;
  n_cases: number;
  n_events: number;
  metrics: Record<string, number | null> | null;
}

interface Series {
  mode: Mode;
  metric_keys: string[];
  slices: Slice[];
}

interface Datum {
  index: number;
  slice: Slice;
  raw: Record<string, number | null>;
  shown: Record<string, number | null>;
}

interface PlottedLine extends OverTimeMetric {
  key: string;
  color: string;
}

const MODES = [
  { value: "calendar", label: "Calendar periods" },
  { value: "absolute", label: "Fixed number of slices" },
  { value: "sliding", label: "Sliding window" },
] as const;

const GRANULARITIES = [
  { value: "auto", label: "Auto" },
  { value: "daily", label: "Daily" },
  { value: "weekly", label: "Weekly" },
  { value: "monthly", label: "Monthly" },
  { value: "quarterly", label: "Quarterly" },
  { value: "yearly", label: "Yearly" },
];

// `_MAX_SLICES` of the modules' slicing.py: a sliding window stops there.
const MAX_SLICES = 2000;
// A century; the API cannot represent windows of more than about 290 years.
const MAX_DAYS = 36_500;

// Status-free hues that stay visible as a pale band on the light and the dark surface.
const DRIFT_COLORS: Record<string, string> = {
  sudden: "rgb(220 38 38)",
  gradual: "rgb(30 144 255)",
  incremental: "rgb(217 70 239)",
  recurring: "rgb(6 182 212)",
};

const driftColor = (type: string) => DRIFT_COLORS[type.toLowerCase()] ?? "rgb(202 138 4)";
const capitalize = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

function formatMetric(value: number | null, unit?: OverTimeMetric["unit"]): string {
  if (value === null) return "–";
  if (unit === "duration") return formatDuration(value);
  if (unit === "percent") return `${value.toFixed(2)} %`;
  if (Math.abs(value) >= 1e12) return value.toExponential(2);
  return Number.isInteger(value)
    ? formatNumber(value)
    : value.toLocaleString(undefined, { minimumFractionDigits: 3, maximumFractionDigits: 3 });
}

const count = (n: number, noun: string) => `${formatNumber(n)} ${noun}${n === 1 ? "" : "s"}`;

const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });

function formatTick(value: number, unit?: OverTimeMetric["unit"]): string {
  if (unit === "duration") return formatDuration(value);
  if (unit === "percent") return `${formatNumber(value)} %`;
  if (Math.abs(value) >= 1e15) return value.toExponential(0);
  return Math.abs(value) >= 10_000 ? compact.format(value) : formatNumber(value);
}

/** A slice on the axis. A week is labelled "2024-12-30/2025-01-05"; there is room for its first day. */
function axisLabel(slice: Slice, withTime: boolean): string {
  return withTime
    ? formatLogTime(slice.start, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })
    : slice.label.split("/")[0];
}

/** A slice in full, for the tooltip. */
function sliceTitle({ label, start, end }: Slice, mode: Mode): string {
  if (mode === "calendar" || !start || !end) return label.replace("/", " – ");
  return [start, end]
    .map((t) => formatLogTime(t, { dateStyle: "medium", timeStyle: "short" }))
    .join(" – ");
}

function toData(slices: Slice[], keys: string[], normalize: boolean): Datum[] {
  const value = (s: Slice, key: string) => {
    const v = s.metrics?.[key];
    return typeof v === "number" && Number.isFinite(v) ? v : null;
  };
  const ranges = keys.map((key) => {
    let min = Infinity;
    let max = -Infinity;
    for (const s of slices) {
      const v = value(s, key);
      if (v === null) continue;
      min = Math.min(min, v);
      max = Math.max(max, v);
    }
    return { min, max };
  });
  return slices.map((s, index) => {
    const raw: Datum["raw"] = {};
    const shown: Datum["shown"] = {};
    keys.forEach((key, i) => {
      const v = value(s, key);
      const { min, max } = ranges[i];
      raw[key] = v;
      shown[key] = v === null || !normalize ? v : max > min ? (v - min) / (max - min) : 0.5;
    });
    return { index, slice: s, raw, shown };
  });
}

function useSeries(moduleId: string, logId: string, params: Record<string, string | number>) {
  const query = new URLSearchParams({ log_id: logId });
  for (const [key, value] of Object.entries(params)) query.set(key, String(value));
  return useQuery({
    queryKey: ["modules", moduleId, "timeseries", logId, params],
    queryFn: () => api<Series>(`/api/v1/modules/${moduleId}/timeseries?${query}`),
    staleTime: 30_000,
    // Another slicing of the same log: keep the chart until the new one is there.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[3] === logId ? previous : undefined,
  });
}

function LinesChart({
  mode,
  data,
  lines,
  scaled = false,
  bands = [],
}: {
  mode: Mode;
  data: Datum[];
  lines: PlottedLine[];
  /** Every line runs from 0 to 1. */
  scaled?: boolean;
  bands?: Band[];
}) {
  const units = new Set(lines.map((l) => l.unit));
  const axisUnit = !scaled && units.size === 1 ? lines[0].unit : undefined;
  const axis = { tick: { fill: "var(--muted-foreground)", fontSize: 11 }, stroke: CHART_CHROME.axis };
  // Slices shorter than a day carry the same date: then the axis needs the time too.
  const withTime = data.some((d, i) => i > 0 && d.slice.label === data[i - 1].slice.label);
  // recharts measures every candidate tick, which took seconds for 2,000 slices.
  const every = Math.ceil(data.length / 60);
  return (
    <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
      <LineChart data={data} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
        <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />
        {bands.map((b, i) => {
          const [x1, x2] = shadedRange(b, data.length);
          return (
            <ReferenceArea
              key={i}
              x1={x1}
              x2={x2}
              fill={driftColor(b.type)}
              fillOpacity={0.15}
              stroke={driftColor(b.type)}
              strokeOpacity={0.5}
              ifOverflow="hidden"
            />
          );
        })}
        {/* The position, not the label: labels repeat when a slice is shorter than a day. */}
        <XAxis
          {...axis}
          dataKey="index"
          ticks={data.flatMap((d) => (d.index % every === 0 ? [d.index] : []))}
          tickFormatter={(i: number) => (data[i] ? axisLabel(data[i].slice, withTime) : "")}
          interval="preserveStartEnd"
          minTickGap={24}
        />
        <YAxis
          {...axis}
          width={axisUnit === "duration" ? 88 : 48}
          domain={scaled ? [0, 1] : undefined}
          tickFormatter={(v: number) => formatTick(v, axisUnit)}
        />
        <Tooltip
          isAnimationActive={false}
          content={({ active, payload }) => {
            const d = payload?.[0]?.payload as Datum | undefined;
            if (!active || !d) return null;
            const drifts = new Set(
              bands.filter((b) => b.first <= d.index && d.index <= b.last).map((b) => b.type),
            );
            return (
              <div className="rounded-md border bg-card px-3 py-2 text-xs shadow-sm">
                <div className="mb-1 font-medium">{sliceTitle(d.slice, mode)}</div>
                {lines.map((l) => (
                  <div key={l.key} className="flex items-center gap-4">
                    <LegendDot color={l.color} label={l.label} full />
                    <span className="ml-auto tabular-nums">{formatMetric(d.raw[l.key], l.unit)}</span>
                  </div>
                ))}
                <div className="mt-1 text-muted-foreground tabular-nums">
                  {count(d.slice.n_cases, "case")} · {count(d.slice.n_events, "event")}
                </div>
                {drifts.size > 0 && (
                  <div className="text-muted-foreground">
                    Concept drift: {[...drifts].map(capitalize).join(", ")}
                  </div>
                )}
              </div>
            );
          }}
        />
        {lines.map((l) => (
          <Line
            key={l.key}
            type="monotone"
            dataKey={(d: Datum) => d.shown[l.key]}
            name={l.label}
            stroke={l.color}
            strokeWidth={2}
            // A single value has no line to be seen by.
            dot={data.filter((d) => d.raw[l.key] !== null).length === 1}
            connectNulls
            isAnimationActive={false}
          />
        ))}
      </LineChart>
    </ResponsiveContainer>
  );
}

export function MetricsOverTime({
  logId,
  moduleId,
  metrics,
  defaultMetric,
  title,
}: {
  logId: string;
  moduleId: string;
  /** By metric key. A key the API returns but this misses shows under its own name. */
  metrics: Record<string, OverTimeMetric>;
  defaultMetric: string;
  /** Heading while several metrics are shown, e.g. "Complexity over time". */
  title: string;
}) {
  const [mode, setMode] = useState<Mode>("calendar");
  const [granularity, setGranularity] = useState("auto");
  const [slices, setSlices] = useState(50);
  const [windowDays, setWindowDays] = useState(30);
  const [stepDays, setStepDays] = useState(7);
  // By colour slot: removing a metric leaves a hole, so the others keep their colour.
  const [slots, setSlots] = useState<(string | null)[]>([defaultMetric]);
  const [normalize, setNormalize] = useState(true);

  const series = useSeries(
    moduleId,
    logId,
    mode === "calendar"
      ? { mode, granularity }
      : mode === "absolute"
        ? { mode, slices }
        : { mode, window: windowDays, step: stepDays },
  );
  // CV4CDD may be missing or not have run: then there are simply no bands.
  const drifts = useQuery({
    queryKey: ["modules", "cv4cdd", "results", logId],
    queryFn: () =>
      api<{ drifts: Drift[]; ran?: boolean }>(
        `/api/v1/modules/cv4cdd/results?log_id=${encodeURIComponent(logId)}`,
      ),
    staleTime: 30_000,
    retry: false,
  });

  // Before the first answer, and after a failed one, the controls still work.
  const available = useMemo(
    () => series.data?.metric_keys ?? Object.keys(metrics),
    [series.data, metrics],
  );
  const lines = useMemo(() => {
    const line = (key: string, slot: number): PlottedLine => ({
      ...(metrics[key] ?? { label: key }),
      key,
      color: seriesColor(slot),
    });
    const picked = slots.flatMap((k, slot) => (k && available.includes(k) ? [line(k, slot)] : []));
    if (picked.length || !available.length) return picked;
    return [line(available.includes(defaultMetric) ? defaultMetric : available[0], 0)];
  }, [slots, available, metrics, defaultMetric]);

  const pick = (keys: string[]) => {
    const next = slots.map((k) => (k && keys.includes(k) ? k : null));
    for (const key of keys) {
      if (next.includes(key)) continue;
      const free = next.indexOf(null);
      if (free >= 0) next[free] = key;
      // A ninth line would repeat a colour; the hint below the field says so.
      else if (next.length < SERIES_SLOTS) next.push(key);
    }
    setSlots(next);
  };

  const scaled = normalize && lines.length > 1;
  const data = useMemo(
    () => (series.data ? toData(series.data.slices, lines.map((l) => l.key), scaled) : []),
    [series.data, lines, scaled],
  );
  const bands = useMemo(
    () => driftBands(series.data?.slices ?? [], drifts.data?.drifts ?? []),
    [series.data, drifts.data],
  );
  const driftTypes = [...new Set(bands.map((b) => b.type))];
  const missing = data.filter((d) => lines.some((l) => d.raw[l.key] === null)).length;
  const hasPoints = data.some((d) => lines.some((l) => d.raw[l.key] !== null));
  const scored = series.data?.slices.some((s) => s.metrics);

  return (
    <PanelBody>
      <PanelToolbar>
        <SelectField label="Slice by" value={mode} options={MODES} onChange={setMode} className="w-52" />
        {mode === "calendar" && (
          <SelectField
            label="Period"
            value={granularity}
            options={GRANULARITIES}
            onChange={setGranularity}
            className="w-36"
          />
        )}
        {mode === "absolute" && (
          <NumberField
            label="Slices"
            value={slices}
            min={2}
            max={MAX_SLICES}
            step={1}
            onCommit={(n) => setSlices(Math.round(n))}
          />
        )}
        {mode === "sliding" && (
          <>
            <NumberField
              label="Window (days)"
              value={windowDays}
              min={1}
              max={MAX_DAYS}
              onCommit={setWindowDays}
            />
            <NumberField
              label="Step (days)"
              hint={stepDays > windowDays ? "Larger than the window: days in between are skipped." : undefined}
              value={stepDays}
              min={1}
              max={MAX_DAYS}
              onCommit={setStepDays}
            />
          </>
        )}
        <MultiSelectField
          label="Metrics"
          hint={lines.length >= SERIES_SLOTS ? `${SERIES_SLOTS} metrics is the most one chart can show.` : undefined}
          noun="metrics"
          values={lines.map((l) => l.key)}
          options={available.map((k) => ({ value: k, label: metrics[k]?.label ?? k }))}
          onChange={pick}
        />
        {lines.length > 1 && (
          <SwitchField
            label="Same scale (0–1)"
            hint="Compares metrics of different size. The tooltip keeps the real values."
            checked={normalize}
            onChange={setNormalize}
          />
        )}
      </PanelToolbar>

      {series.isError && series.data && (
        <PanelNotice tone="warning">
          The update failed, so this chart may be out of date.{" "}
          <Button
            variant="link"
            className="h-auto p-0"
            disabled={series.isFetching}
            onClick={() => void series.refetch()}
          >
            Try again
          </Button>
        </PanelNotice>
      )}
      {series.data?.mode === "sliding" && data.length >= MAX_SLICES && (
        <PanelNotice tone="warning">
          Only the first {formatNumber(MAX_SLICES)} windows are shown. Choose a larger step to cover
          the whole log.
        </PanelNotice>
      )}

      {series.isError && !series.data ? (
        <PanelError error={series.error} what="the time series" onRetry={() => void series.refetch()} />
      ) : !series.data ? (
        <PanelLoading className="h-[30rem]" />
      ) : !hasPoints ? (
        <EmptyState
          icon={LineChartIcon}
          title={scored ? "No values for this choice" : "No slice has enough cases"}
          description={
            scored
              ? "This log lacks the data these metrics need. Choose another metric."
              : "Choose longer periods, fewer slices or a wider window."
          }
        />
      ) : (
        <PanelSection
          title={lines.length === 1 ? `${lines[0].label} over time` : title}
          hint={lines.length === 1 ? lines[0].hint : undefined}
          actions={
            <span className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
              <span role="status">{series.isPlaceholderData && "Computing the new slices…"}</span>
              {driftTypes.length > 0 ? (
                <>
                  Concept drift (CV4CDD):
                  {driftTypes.map((type) => (
                    <LegendDot
                      key={type}
                      color={driftColor(type)}
                      label={`${capitalize(type)} ×${bands.filter((b) => b.type === type).length}`}
                    />
                  ))}
                </>
              ) : (
                drifts.data?.ran && "No concept drift detected"
              )}
            </span>
          }
          contentClassName="h-[min(26rem,60vh)] min-h-72"
        >
          <ChartFrame
            className={series.isPlaceholderData ? "opacity-60" : undefined}
            legend={lines.length > 1 ? lines.map((l) => <LegendDot key={l.key} color={l.color} label={l.label} full />) : undefined}
            caption={
              missing > 0
                ? `${formatNumber(missing)} of ${formatNumber(data.length)} slices lack a value; the line runs straight across them.`
                : undefined
            }
          >
            <LinesChart mode={series.data.mode} data={data} lines={lines} scaled={scaled} bands={bands} />
          </ChartFrame>
        </PanelSection>
      )}
    </PanelBody>
  );
}

/** Dashboard card: `config.metric` over `config.slices` slices of equal length. */
export function MetricTrend({
  logId,
  moduleId,
  metrics,
  defaultMetric,
  config,
}: {
  logId: string;
  moduleId: string;
  metrics: Record<string, OverTimeMetric>;
  defaultMetric: string;
  config?: Record<string, unknown>;
}) {
  const key = typeof config?.metric === "string" ? config.metric : defaultMetric;
  const slices = typeof config?.slices === "number" ? config.slices : 12;
  const series = useSeries(moduleId, logId, { mode: "absolute", slices });
  const data = useMemo(
    () => (series.data ? toData(series.data.slices, [key], false) : []),
    [series.data, key],
  );
  const line: PlottedLine = { ...(metrics[key] ?? { label: key }), key, color: seriesColor(0) };
  return (
    <ChartFrame
      loading={series.isLoading}
      error={series.data ? undefined : series.error}
      empty={!data.some((d) => d.raw[key] !== null)}
      emptyText="No time series for this log yet."
      legend={line.label}
    >
      <LinesChart mode="absolute" data={data} lines={[line]} />
    </ChartFrame>
  );
}
