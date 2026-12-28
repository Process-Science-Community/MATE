"use client";

import { CardShell } from "@/components/dashboards/kit";

import { MetricInfoHint } from "../panel/metric-info";
import { formatMetric, useComplexityV2 } from "../panel/queries";

/** Every Table 3.3 metric, grouped by category, as a compact label→value list. */
export default function ComplexityCategories({ logId }: { logId: string }) {
  const { data, isLoading, isError } = useComplexityV2(logId);

  return (
    <CardShell scroll loading={isLoading} error={isError && !data} empty={!data}>
      {data && (
        <div className="space-y-3 pr-1">
          {data.groups.map((group) => (
            <div key={group.category}>
              <div className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                {group.category}
              </div>
              <table className="w-full text-xs">
                <tbody>
                  {group.items.map((item) => (
                    <tr key={item.key} className="border-t border-border/50">
                      <td className="py-1 pr-2 text-muted-foreground">
                        {item.name}{" "}
                        <MetricInfoHint metricKey={item.key} className="align-middle" />{" "}
                        <code className="rounded bg-muted px-1 py-0.5 text-[10px] whitespace-nowrap">
                          {item.label}
                        </code>
                      </td>
                      <td className="py-1 text-right align-top whitespace-nowrap tabular-nums">
                        {formatMetric(item.key, item.value, data.values)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ))}
        </div>
      )}
    </CardShell>
  );
}
