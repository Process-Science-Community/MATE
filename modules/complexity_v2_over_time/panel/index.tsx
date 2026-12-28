"use client";

import { MetricsOverTime } from "@/components/module-panel/metrics-over-time";

import { DEFAULT_METRIC, METRICS } from "./metric-info";

export default function ComplexityV2OverTimePanel({ logId, moduleId }: { logId: string; moduleId: string }) {
  return (
    <MetricsOverTime
      logId={logId}
      moduleId={moduleId}
      metrics={METRICS}
      defaultMetric={DEFAULT_METRIC}
      title="Complexity V2 over time"
    />
  );
}
