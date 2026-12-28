"use client";

import { KpiGrid } from "@/components/dashboards/kit";

import { useAgentSimResults, METRIC_ORDER } from "../panel/queries";
import { CardShell, MetricTile } from "./_kit";

/** The five log-distance fidelity measures (lower = closer to the real log). */
export default function FidelityScorecard({
  logId,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  const { data, isLoading, isError, isFetching } = useAgentSimResults(logId);
  const ready = data?.status === "ready" && Boolean(data.metrics);

  return (
    <CardShell logId={logId} loading={isLoading} error={isError && !data} empty={!ready} refreshing={isFetching}>
      <div className="h-full overflow-y-auto">
        <KpiGrid minTileWidth={115} className="min-h-full content-center">
          {METRIC_ORDER.map((k) => (
            <MetricTile key={k} code={k} cell={data?.metrics?.[k]} />
          ))}
        </KpiGrid>
      </div>
    </CardShell>
  );
}
