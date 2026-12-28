"use client";

import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { CHART_CHROME, CHART_TOOLTIP_STYLE, ChartFrame, seriesColor } from "@/components/dashboards/kit";

import { AXIS, periodTick, useEvolution, type Granularity } from "../panel/queries";

/**
 * Work-in-progress: open cases (started but not yet finished) at the end of each
 * period. Sustained peaks flag periods where the process carried a heavy backlog.
 */
export default function ActiveCases({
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
    active: data?.active[i] ?? 0,
  }));

  return (
    <ChartFrame
      loading={isLoading}
      error={isError && !data}
      empty={points.length === 0}
      emptyText="No time series for this log yet."
    >
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
        <AreaChart data={points} margin={{ left: 0, right: 8, top: 4, bottom: 4 }}>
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
          <Area
            type="monotone"
            dataKey="active"
            name="Active cases"
            stroke={seriesColor(0)}
            strokeWidth={2}
            fill={seriesColor(0)}
            fillOpacity={0.2}
            isAnimationActive={false}
          />
        </AreaChart>
      </ResponsiveContainer>
    </ChartFrame>
  );
}
