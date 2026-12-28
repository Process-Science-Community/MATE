"use client";

import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { CHART_CHROME, CHART_TOOLTIP_STYLE, ChartFrame, LegendDot, seriesColor } from "@/components/dashboards/kit";

import { AXIS, periodTick, useEvolution, type Granularity } from "../panel/queries";

/**
 * Cases started vs. completed per period. When arrivals run above completions
 * the backlog is growing; when they cross the other way it's draining. Pick the
 * calendar period with `config.granularity`.
 */
export default function ArrivalsCompletions({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  const granularity = (typeof config?.granularity === "string"
    ? config.granularity
    : "auto") as Granularity;
  const { data, isLoading, isError } = useEvolution(logId, granularity);

  const points = (data?.periods ?? []).map((label, i) => ({
    label,
    arrivals: data?.arrivals[i] ?? 0,
    completions: data?.completions[i] ?? 0,
  }));

  return (
    <ChartFrame
      loading={isLoading}
      error={isError && !data}
      empty={points.length === 0}
      emptyText="No time series for this log yet."
      legend={
        <>
          <LegendDot color={seriesColor(0)} label="Arrivals" />
          <LegendDot color={seriesColor(1)} label="Completions" />
        </>
      }
    >
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
        <LineChart data={points} margin={{ left: 0, right: 8, top: 4, bottom: 4 }}>
          <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />
          <XAxis
            dataKey="label"
            tickFormatter={periodTick}
            interval="preserveStartEnd"
            minTickGap={24}
            {...AXIS}
          />
          <YAxis width={40} allowDecimals={false} {...AXIS} />
          <Tooltip contentStyle={CHART_TOOLTIP_STYLE} />
          <Line
            type="monotone"
            dataKey="arrivals"
            name="Arrivals"
            stroke={seriesColor(0)}
            strokeWidth={2}
            dot={false}
            isAnimationActive={false}
          />
          <Line
            type="monotone"
            dataKey="completions"
            name="Completions"
            stroke={seriesColor(1)}
            strokeWidth={2}
            dot={false}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
    </ChartFrame>
  );
}
