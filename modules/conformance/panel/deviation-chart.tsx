"use client";

import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { CHART_CHROME, CHART_TOOLTIP_STYLE } from "@/components/dashboards/kit";
import { formatNumber } from "@/lib/format";

import { CONF_COLORS } from "./colors";
import type { PerActivityDeviation } from "./types";

const TICK = { fontSize: 10, fill: "var(--muted-foreground)" };
const short = (name: string) => (name.length > 22 ? `${name.slice(0, 21)}…` : name);

/** The `limit` activities with the most deviations. The rows arrive sorted. */
export function worstActivities(rows: PerActivityDeviation[] | undefined, limit: number) {
  return (rows ?? []).filter((a) => a.deviations > 0).slice(0, limit);
}

/** Bars of `worstActivities`, shared by the panel and the dashboard card. */
export function DeviationChart({ rows }: { rows: PerActivityDeviation[] }) {
  return (
    <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
      <BarChart layout="vertical" data={rows} margin={{ left: 8, right: 16, top: 4, bottom: 4 }}>
        <CartesianGrid stroke={CHART_CHROME.grid} horizontal={false} />
        <XAxis
          type="number"
          allowDecimals={false}
          tickFormatter={(v: number) => formatNumber(v)}
          tick={TICK}
          stroke={CHART_CHROME.axis}
        />
        <YAxis
          type="category"
          dataKey="activity"
          // recharts leaves out every other name by default, even with room to spare.
          interval={rows.length <= 12 ? 0 : "preserveStart"}
          width={130}
          tickFormatter={short}
          tick={TICK}
          stroke={CHART_CHROME.axis}
        />
        <Tooltip
          isAnimationActive={false}
          cursor={{ fill: "var(--muted)", fillOpacity: 0.5 }}
          formatter={(v) => [formatNumber(Number(v)), "Deviations"]}
          contentStyle={CHART_TOOLTIP_STYLE}
          itemStyle={{ color: "var(--foreground)" }}
        />
        <Bar
          dataKey="deviations"
          fill={CONF_COLORS.chart}
          fillOpacity={0.8}
          radius={[0, 3, 3, 0]}
          isAnimationActive={false}
        />
      </BarChart>
    </ResponsiveContainer>
  );
}
