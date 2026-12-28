"use client";

import { useMemo } from "react";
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

import { useAgentSimResults } from "../panel/queries";
import { CardShell, COLORS, LegendDots } from "./_kit";
import { oneUnit } from "./duration-bins";

/** Case-duration distribution: real (held-out test) vs simulated, per-run avg. */
export default function CycleTimeComparison({
  logId,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  const { data, isLoading, isError, isFetching } = useAgentSimResults(logId);
  const bins = useMemo(() => oneUnit(data?.cycle_time?.bins ?? []), [data]);

  return (
    <CardShell
      logId={logId}
      loading={isLoading}
      error={isError && !data}
      empty={bins.length === 0}
      refreshing={isFetching}
    >
      <div className="flex h-full min-h-0 flex-col gap-1">
        <LegendDots />
        <div className="min-h-0 flex-1">
          <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
            <BarChart data={bins} margin={{ left: 0, right: 8, top: 4, bottom: 0 }}>
              <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />
              <XAxis
                dataKey="label"
                interval="preserveStartEnd"
                tick={{ fontSize: 9 }}
                stroke="currentColor"
                className="text-muted-foreground"
              />
              <YAxis
                tick={{ fontSize: 10 }}
                stroke="currentColor"
                className="text-muted-foreground"
                allowDecimals={false}
              />
              <Tooltip contentStyle={CHART_TOOLTIP_STYLE} cursor={{ fillOpacity: 0.08 }} />
              <Bar dataKey="real" name="Real" fill={COLORS.real} radius={[2, 2, 0, 0]} isAnimationActive={false} />
              <Bar dataKey="sim" name="Simulated" fill={COLORS.sim} radius={[2, 2, 0, 0]} isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
    </CardShell>
  );
}
