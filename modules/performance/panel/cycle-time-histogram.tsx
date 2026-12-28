"use client";

import {
  Bar,
  BarChart,
  CartesianGrid,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { CHART_CHROME, CHART_TOOLTIP_STYLE, ChartFrame, seriesColor } from "@/components/dashboards/kit";
import { formatDuration, formatNumber } from "@/lib/format";

import { type CycleTimeDistribution } from "./queries";

const AXIS = {
  stroke: CHART_CHROME.axis,
  tick: { fontSize: 10, fill: CHART_CHROME.muted },
} as const;

/** `data` is missing while it loads. */
export function CycleTimeHistogram({ data }: { data?: CycleTimeDistribution }) {
  if (!data) return <ChartFrame loading>{null}</ChartFrame>;

  const chartData = data.buckets.map((b) => ({
    midpoint: (b.bucket_min + b.bucket_max) / 2,
    count: b.count,
  }));

  // The first bar at or above the value; a value past the last bar's middle belongs to that bar.
  const barAt = (threshold: number): number | undefined =>
    (chartData.find((d) => d.midpoint >= threshold) ?? chartData.at(-1))?.midpoint;

  // Percentiles that fall into the same bucket land on the same x position, so
  // their reference lines and labels would be drawn on top of each other.
  // Collapse them into a single line with a merged label.
  const referenceLines = new Map<number, string[]>();
  for (const [name, value] of [
    ["median", data.stats.median_cycle_time_s],
    ["p90", data.stats.p90_cycle_time_s],
    ["p95", data.stats.p95_cycle_time_s],
  ] as const) {
    const at = barAt(value);
    if (at !== undefined) referenceLines.set(at, [...(referenceLines.get(at) ?? []), name]);
  }

  return (
    <ChartFrame empty={chartData.length === 0}>
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
        {/* top margin leaves room for the ReferenceLine labels, which render above the plot area */}
        <BarChart data={chartData} margin={{ top: 20, right: 16, left: 0, bottom: 4 }}>
          <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />
          <XAxis
            dataKey="midpoint"
            tickFormatter={formatDuration}
            interval="preserveStartEnd"
            {...AXIS}
          />
          <YAxis allowDecimals={false} width={44} {...AXIS} />
          <Tooltip
            cursor={{ fill: "var(--muted)" }}
            contentStyle={CHART_TOOLTIP_STYLE}
            labelFormatter={(midpoint) => formatDuration(Number(midpoint))}
            formatter={(value) => [formatNumber(Number(value)), "cases"]}
          />
          <Bar
            dataKey="count"
            fill={seriesColor(0)}
            radius={[3, 3, 0, 0]}
            isAnimationActive={false}
          />
          {[...referenceLines].map(([at, names], i, lines) => (
            <ReferenceLine
              key={at}
              x={at}
              stroke="var(--foreground)"
              strokeDasharray="3 3"
              // The last label starts at its line, the others end there: p90 and p95 are often close.
              label={({ viewBox }: { viewBox?: { x?: number; y?: number } }) => (
                <text
                  x={viewBox?.x}
                  y={(viewBox?.y ?? 0) - 6}
                  textAnchor={i === lines.length - 1 ? "start" : "end"}
                  fontSize={10}
                  fill="var(--foreground)"
                >
                  {names.join(" · ")}
                </text>
              )}
            />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </ChartFrame>
  );
}
