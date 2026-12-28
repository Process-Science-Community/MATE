"use client";

import { MetricTrend } from "@/components/module-panel/metrics-over-time";

import { DEFAULT_METRIC, METRICS } from "../panel/metric-info";

/** One metric over equal-duration slices, to spot a trend without opening the module. */
export default function ComplexityV2Trend({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  return (
    <MetricTrend
      logId={logId}
      moduleId="complexity_v2_over_time"
      metrics={METRICS}
      defaultMetric={DEFAULT_METRIC}
      config={config}
    />
  );
}
