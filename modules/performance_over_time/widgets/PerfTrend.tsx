"use client";

import { MetricTrend } from "@/components/module-panel/metrics-over-time";

import { DEFAULT_METRIC, METRICS } from "../panel/metrics";

/** One metric over equal-duration slices, to spot a trend without opening the module. */
export default function PerfTrend({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  return (
    <MetricTrend
      logId={logId}
      moduleId="performance_over_time"
      metrics={METRICS}
      defaultMetric={DEFAULT_METRIC}
      config={config}
    />
  );
}
