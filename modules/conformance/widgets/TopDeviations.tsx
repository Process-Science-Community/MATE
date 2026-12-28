"use client";

import { CardShell } from "@/components/dashboards/kit";

import { DeviationChart, worstActivities } from "../panel/deviation-chart";
import { useConformanceResultsAuto } from "../panel/queries";

/** Activities with the most conformance deviations. */
export default function TopDeviations({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  const { data, isLoading, isError } = useConformanceResultsAuto(logId);
  const rows = worstActivities(
    data?.per_activity,
    typeof config?.top_n === "number" ? config.top_n : 10,
  );

  return (
    <CardShell
      loading={isLoading}
      error={isError && !data}
      empty={!data?.ran || rows.length === 0}
      emptyText={data?.ran ? "No deviations – the log fits the model." : "Run a conformance check first."}
    >
      <DeviationChart rows={rows} />
    </CardShell>
  );
}
