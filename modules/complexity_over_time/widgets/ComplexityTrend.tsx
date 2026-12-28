"use client";

import { MetricTrend } from "@/components/module-panel/metrics-over-time";

import { METRICS, TREND_METRIC } from "../panel/metric-info";

/** One metric over equal-duration slices, to spot a trend without opening the module. */
export default function ComplexityTrend({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  return (
    <MetricTrend
      logId={logId}
      moduleId="complexity_over_time"
      metrics={METRICS}
      defaultMetric={TREND_METRIC}
      config={config}
    />
  );
}
