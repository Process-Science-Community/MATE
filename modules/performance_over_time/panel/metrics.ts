import type { OverTimeMetric } from "@/components/module-panel/metrics-over-time";

export const DEFAULT_METRIC = "avg_cycle_time_s";

/** Every KPI a slice carries, shared by the panel and the dashboard card. */
export const METRICS: Record<string, OverTimeMetric> = {
  avg_cycle_time_s: { label: "Avg cycle time", unit: "duration" },
  median_cycle_time_s: { label: "Median cycle time", unit: "duration" },
  p90_cycle_time_s: { label: "P90 cycle time", unit: "duration" },
  p95_cycle_time_s: { label: "P95 cycle time", unit: "duration" },
  min_cycle_time_s: { label: "Min cycle time", unit: "duration" },
  max_cycle_time_s: { label: "Max cycle time", unit: "duration" },
  throughput_cases_per_day: { label: "Throughput (cases/day)" },
  lead_time_s: { label: "Avg cycle time (lead time)", unit: "duration" },
  cases: { label: "Cases" },
  events: { label: "Events" },
  variants: { label: "Variants" },
};
