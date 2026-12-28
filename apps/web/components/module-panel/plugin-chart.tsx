"use client";

import type { ReactElement } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { CHART_CHROME, CHART_TOOLTIP_STYLE, seriesColor } from "@/components/dashboards/kit/palette";
import {
  barRows,
  hasNumbers,
  keyOf,
  pieSlices,
  pointsOf,
  sizeOf,
  type Row,
} from "@/components/module-panel/plugin-chart-data";
import { SourceText, type PlotlyFigure, type PlotlyTrace } from "@/components/module-panel/plugin-views";
import { foldTail, sliceColor } from "@/components/visualizations/charts/chart-common";

/** Marks one chart draws; each is an SVG element, and thousands of them stall the page. */
const MAX_MARKS = 2_000;

interface AxisTitles {
  x?: string;
  y?: string;
}

/**
 * Plotly figures, drawn with the platform's chart library. Covers the trace
 * types plugins use for analysis charts (bar, histogram, scatter/line, pie);
 * other traces are listed as their data so nothing is silently dropped.
 */
export default function PluginChart({ figure }: { figure: PlotlyFigure }) {
  const layout = figure.layout ?? {};
  const all = figure.data ?? [];
  const total = all.reduce((n, t) => n + sizeOf(t), 0);
  const step = Math.max(1, Math.ceil(total / MAX_MARKS));

  const title = layoutText(layout.title);
  const titles: AxisTitles = {
    x: layoutText((layout.xaxis as Record<string, unknown> | undefined)?.title),
    y: layoutText((layout.yaxis as Record<string, unknown> | undefined)?.title),
  };
  const kinds = [...new Set(all.map((t) => t.type ?? "scatter"))];

  let chart: ReactElement | null = null;
  let notice = step > 1 ? `Too many points to draw (${total.toLocaleString()}): one in ${step} is shown.` : null;
  if (kinds.length === 0 || !all.every(hasNumbers)) chart = null;
  else if (kinds.length === 1 && kinds[0] === "pie") {
    notice = all.length > 1 ? `Only the first of ${all.length} pies is shown.` : null;
    chart = pieChart(all[0]);
  } else if (kinds.every((k) => k === "bar" || k === "histogram")) {
    const stacked = layout.barmode === "stack" || layout.barmode === "relative";
    const { rows, cut } = barRows(all, { step, stacked });
    if (cut) notice = `Too many different values to draw (${cut.of.toLocaleString()}): the ${cut.shown} most frequent are shown.`;
    chart = barChart(rows, all, stacked, titles);
  } else if (kinds.every((k) => k === "scatter" || k === "scattergl")) chart = xyChart(all, step, titles);

  return (
    <div className="space-y-2">
      {title && <h3 className="text-sm font-medium">{title}</h3>}
      {chart ? (
        <figure className="h-[360px] w-full" aria-label={title ?? "Plugin chart"}>
          <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
            {chart}
          </ResponsiveContainer>
        </figure>
      ) : (
        <div className="space-y-2">
          <p className="text-xs text-muted-foreground">
            {kinds.length === 0
              ? "The plugin returned a chart without data."
              : `Chart type ${kinds.join(", ")} cannot be drawn here; its data:`}
          </p>
          {kinds.length > 0 && <SourceText text={JSON.stringify(all, null, 2).slice(0, 100_000)} />}
        </div>
      )}
      {chart && notice && <p className="text-xs text-muted-foreground">{notice}</p>}
    </div>
  );
}

function layoutText(v: unknown): string | undefined {
  if (typeof v === "string") return v;
  if (v && typeof v === "object" && "text" in v) return String((v as { text: unknown }).text ?? "");
  return undefined;
}

const nameOf = (t: PlotlyTrace, i: number) => t.name || `series ${i + 1}`;

const tick = { fontSize: 11, fill: "var(--muted-foreground)" };
const axis = { tick, stroke: CHART_CHROME.axis, tickLine: false } as const;
const tooltip = <Tooltip contentStyle={CHART_TOOLTIP_STYLE} isAnimationActive={false} />;
const barTooltip = (
  <Tooltip contentStyle={CHART_TOOLTIP_STYLE} cursor={{ fill: "var(--muted)", fillOpacity: 0.5 }} isAnimationActive={false} />
);
const grid = <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />;
// On top: at the bottom it covers the title of the x axis.
const legend = <Legend verticalAlign="top" wrapperStyle={{ fontSize: 12, maxHeight: 64, overflowY: "auto" }} />;
const margin = { top: 8, right: 16, bottom: 16, left: 8 };

function barChart(rows: Row[], traces: PlotlyTrace[], stacked: boolean, titles: AxisTitles) {
  const horizontal = traces.every((t) => t.orientation === "h");
  return (
    <BarChart data={rows} layout={horizontal ? "vertical" : "horizontal"} margin={margin}>
      {grid}
      {horizontal ? (
        <>
          <XAxis {...axis} type="number" label={axisLabel(titles.x)} />
          <YAxis {...axis} type="category" dataKey="__x" width={120} label={axisLabel(titles.y, true)} />
        </>
      ) : (
        <>
          <XAxis {...axis} dataKey="__x" label={axisLabel(titles.x)} />
          <YAxis {...axis} label={axisLabel(titles.y, true)} />
        </>
      )}
      {barTooltip}
      {traces.length > 1 && legend}
      {traces.map((t, i) => (
        <Bar key={i} dataKey={keyOf(i)} name={nameOf(t, i)} stackId={stacked ? "s" : undefined} fill={seriesColor(i)} isAnimationActive={false} />
      ))}
    </BarChart>
  );
}

/** Scatter traces: lines when every trace has some, else points. */
function xyChart(traces: PlotlyTrace[], step: number, titles: AxisTitles) {
  const series = traces.map((t, i) => ({ name: nameOf(t, i), points: pointsOf(t, step) }));
  const numericX = series.every((s) => s.points.every((p) => typeof p.x === "number"));
  if (traces.every((t) => (t.mode ?? "lines").includes("lines"))) {
    const rows = new Map<string | number, Row>();
    series.forEach((s, i) => {
      for (const p of s.points) {
        const row = rows.get(p.x) ?? { __x: p.x };
        row[keyOf(i)] = p.y;
        rows.set(p.x, row);
      }
    });
    const data = [...rows.values()];
    // Two series with different x values: in order of arrival the line would run back and forth.
    if (numericX) data.sort((a, b) => (a.__x as number) - (b.__x as number));
    return (
      <LineChart data={data} margin={margin}>
        {grid}
        <XAxis
          {...axis}
          dataKey="__x"
          type={numericX ? "number" : "category"}
          domain={numericX ? ["dataMin", "dataMax"] : undefined}
          label={axisLabel(titles.x)}
        />
        <YAxis {...axis} label={axisLabel(titles.y, true)} />
        {tooltip}
        {series.length > 1 && legend}
        {series.map((s, i) => (
          <Line
            key={i}
            dataKey={keyOf(i)}
            name={s.name}
            stroke={seriesColor(i)}
            // A value between two gaps has no line to be seen by.
            dot={s.points.some((p) => p.y === null) || s.points.length < 20 ? { r: 2 } : false}
            // A row that only another series has is no gap in this one.
            connectNulls={data.some((row) => row[keyOf(i)] === undefined)}
            isAnimationActive={false}
          />
        ))}
      </LineChart>
    );
  }
  return (
    <ScatterChart margin={margin}>
      {grid}
      <XAxis
        {...axis}
        dataKey="x"
        type={numericX ? "number" : "category"}
        label={axisLabel(titles.x)}
        allowDuplicatedCategory={false}
      />
      <YAxis {...axis} dataKey="y" label={axisLabel(titles.y, true)} />
      {tooltip}
      {series.length > 1 && legend}
      {series.map((s, i) => (
        <Scatter key={i} name={s.name} data={s.points.filter((p) => p.y !== null)} fill={seriesColor(i)} isAnimationActive={false} />
      ))}
    </ScatterChart>
  );
}

function pieChart(trace: PlotlyTrace) {
  const data = foldTail(pieSlices(trace));
  return (
    <PieChart>
      {tooltip}
      {legend}
      <Pie data={data} dataKey="value" nameKey="name" outerRadius="80%" isAnimationActive={false}>
        {data.map((d, i) => (
          <Cell key={i} fill={sliceColor(d.name, i)} />
        ))}
      </Pie>
    </PieChart>
  );
}

function axisLabel(text: string | undefined, vertical = false) {
  if (!text) return undefined;
  const style = { fontSize: 11, fill: "var(--muted-foreground)" };
  return vertical
    ? { value: text, angle: -90, position: "insideLeft" as const, style }
    : { value: text, position: "insideBottom" as const, offset: -8, style };
}
