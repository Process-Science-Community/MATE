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

import { CHART_CHROME, CHART_TOOLTIP_STYLE, ChartFrame, seriesColor } from "@/components/dashboards/kit";

import { useComplexityMetrics } from "../panel/queries";

/** Side-by-side of the normalized entropy variants (0..1). */
export default function EntropyComparison({ logId }: { logId: string }) {
  const { data, isLoading, isError } = useComplexityMetrics(logId);
  const m = data?.basic;
  const rows = m
    ? [
        { name: "Variant", value: m.normalized_variant_entropy },
        { name: "Sequence", value: m.normalized_sequence_entropy },
        { name: "Seq. linear", value: m.normalized_sequence_entropy_linear },
        { name: "Seq. exp.", value: m.normalized_sequence_entropy_exponential },
      ]
    : [];

  return (
    <ChartFrame loading={isLoading} error={isError && !data} empty={!m}>
      <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
        <BarChart data={rows} margin={{ left: 0, right: 8, top: 8, bottom: 4 }}>
          <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />
          <XAxis
            dataKey="name"
            tick={{ fill: CHART_CHROME.muted, fontSize: 11 }}
            stroke={CHART_CHROME.axis}
          />
          <YAxis
            domain={[0, 1]}
            tick={{ fill: CHART_CHROME.muted, fontSize: 11 }}
            width={32}
            stroke={CHART_CHROME.axis}
          />
          <Tooltip
            formatter={(v) => [Number(v).toFixed(3), "Normalized entropy"]}
            cursor={{ fill: "var(--muted)" }}
            contentStyle={CHART_TOOLTIP_STYLE}
          />
          <Bar
            dataKey="value"
            fill={seriesColor(0)}
            radius={[3, 3, 0, 0]}
            isAnimationActive={false}
          />
        </BarChart>
      </ResponsiveContainer>
    </ChartFrame>
  );
}
