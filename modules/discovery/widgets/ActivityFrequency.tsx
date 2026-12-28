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

import { CHART_CHROME, CHART_TOOLTIP_STYLE, CardShell } from "@/components/dashboards/kit";
import { formatNumber } from "@/lib/format";

import { useDiscoveryDfg } from "../panel/queries";

/** Most frequent activities in the discovered process. */
export default function ActivityFrequency({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  const { data, isLoading, isError } = useDiscoveryDfg(logId);
  const topN = typeof config?.top_n === "number" ? config.top_n : 10;
  const rows = [...(data?.activities ?? [])]
    .sort((a, b) => b.frequency - a.frequency)
    .slice(0, topN)
    .map((a) => ({ activity: a.label, frequency: a.frequency }));

  return (
    <CardShell loading={isLoading} error={isError && !data} empty={rows.length === 0}>
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
        <BarChart layout="vertical" data={rows} margin={{ left: 8, right: 16, top: 4, bottom: 4 }}>
          <CartesianGrid stroke={CHART_CHROME.grid} horizontal={false} />
          <XAxis
            type="number"
            tickFormatter={(v) => formatNumber(v)}
            tick={{ fontSize: 10 }}
            stroke="currentColor"
            className="text-muted-foreground"
          />
          <YAxis
            type="category"
            dataKey="activity"
            // recharts leaves out every other name by default, even with room to spare.
            interval={rows.length <= 12 ? 0 : "preserveStart"}
            width={110}
            tick={{ fontSize: 10 }}
            stroke="currentColor"
            className="text-muted-foreground"
          />
          <Tooltip
            isAnimationActive={false}
            cursor={{ fill: "var(--muted)", fillOpacity: 0.5 }}
            formatter={(v) => [formatNumber(Number(v)), "Frequency"]}
            contentStyle={CHART_TOOLTIP_STYLE}
            itemStyle={{ color: "var(--popover-foreground)" }}
          />
          <Bar
            dataKey="frequency"
            className="fill-primary"
            radius={[0, 3, 3, 0]}
            isAnimationActive={false}
          />
        </BarChart>
      </ResponsiveContainer>
    </CardShell>
  );
}
