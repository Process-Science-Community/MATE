"use client";

import { useMemo } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { CHART_CHROME, CHART_TOOLTIP_STYLE, ChartFrame, LegendDot } from "@/components/dashboards/kit";

import {
  activityColor,
  AXIS,
  periodTick,
  useEvolution,
  type Granularity,
  type LogEvolution,
} from "../panel/queries";

const OTHER = "Other";

// Keep the first `topN` activities as their own band and fold the rest (incl.
// the backend's own trailing "Other") into a single "Other" band – so the
// widget's `top_n` stays accurate even though the backend bundles up to 12.
function foldMix(mix: LogEvolution["activity_mix"], periods: string[], topN: number) {
  const named = mix.activities.filter((a) => a !== OTHER);
  const kept = named.slice(0, topN);
  const keptSet = new Set(kept);
  const hasOther = mix.activities.length > kept.length;
  const display = hasOther ? [...kept, OTHER] : kept;

  const rows = periods.map((label, p) => {
    const row: Record<string, string | number> = { label };
    let other = 0;
    mix.activities.forEach((act, ai) => {
      const v = mix.series[ai]?.[p] ?? 0;
      if (keptSet.has(act)) row[act] = v;
      else other += v;
    });
    if (hasOther) row[OTHER] = other;
    return row;
  });

  return { display, rows };
}

/**
 * Stacked event volume per activity over time. `config.top_n` controls how many
 * activities keep their own band before the rest fold into "Other".
 */
export default function ActivityMix({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  const granularity = (typeof config?.granularity === "string"
    ? config.granularity
    : "auto") as Granularity;
  const topN = typeof config?.top_n === "number" ? config.top_n : 8;
  const { data, isLoading, isError } = useEvolution(logId, granularity);

  const { display, rows } = useMemo(() => {
    if (!data) return { display: [] as string[], rows: [] as Record<string, string | number>[] };
    return foldMix(data.activity_mix, data.periods, topN);
  }, [data, topN]);

  return (
    <ChartFrame
      loading={isLoading}
      error={isError && !data}
      empty={rows.length === 0 || display.length === 0}
      emptyText="No activity mix for this log yet."
      legend={display.map((act, i) => (
        <LegendDot key={act} color={activityColor(act, i)} label={act} />
      ))}
    >
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
        <AreaChart data={rows} margin={{ left: 0, right: 8, top: 4, bottom: 4 }}>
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
          {display.map((act, i) => (
            <Area
              key={act}
              type="monotone"
              dataKey={act}
              name={act}
              stackId="mix"
              stroke={activityColor(act, i)}
              fill={activityColor(act, i)}
              fillOpacity={0.5}
              strokeWidth={1}
              isAnimationActive={false}
            />
          ))}
        </AreaChart>
      </ResponsiveContainer>
    </ChartFrame>
  );
}
