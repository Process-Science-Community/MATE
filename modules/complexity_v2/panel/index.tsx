"use client";

import Link from "next/link";

import { seriesColor } from "@/components/dashboards/kit";
import {
  PanelBody,
  PanelError,
  PanelLoading,
  PanelSection,
} from "@/components/module-panel";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { activityHref } from "@/lib/dashboards/drill";
import { formatNumber } from "@/lib/format";

import { MetricInfoHint } from "./metric-info";
import {
  formatMetric,
  useComplexityV2,
  useTransitionMatrix,
  type ComplexityV2Payload,
  type MetricGroup,
  type TransitionMatrix,
} from "./queries";

export default function ComplexityV2Panel({ logId }: { logId: string; moduleId: string }) {
  const q = useComplexityV2(logId);

  if (q.isLoading) return <PanelLoading />;
  if (!q.data) {
    return (
      <PanelError error={q.error} what="the complexity metrics" onRetry={() => void q.refetch()} />
    );
  }

  const data = q.data;
  return (
    <PanelBody>
      <div className="grid items-start gap-4 xl:grid-cols-2">
        {data.groups.map((group) => (
          <MetricTable key={group.category} group={group} data={data} />
        ))}
      </div>
      <TransitionHeatmap logId={logId} />
    </PanelBody>
  );
}

/** What the reader has to know about a whole category before trusting its values. */
function groupNote(group: MetricGroup, data: ComplexityV2Payload): string | null {
  if (group.category === "Enriched Entropy" && !data.enriched_supported) {
    return "XES standard attributes missing";
  }
  if (group.category === "Distance" && data.downsampled) {
    return `The edit distance and the structural variety use the ${formatNumber(data.distance_variants_used)} most frequent of ${formatNumber(data.n_variants)} variants.`;
  }
  return null;
}

function MetricTable({ group, data }: { group: MetricGroup; data: ComplexityV2Payload }) {
  const sources = new Set(group.items.map((i) => i.source));
  const sharedSource = sources.size === 1 ? group.items[0].source : null;

  return (
    <PanelSection
      // An odd last card takes the whole row instead of leaving half of it empty.
      className="xl:last:odd:col-span-2"
      title={group.category}
      description={[sharedSource, groupNote(group, data)].filter(Boolean).join(" · ") || undefined}
    >
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="pl-0">Metric</TableHead>
            <TableHead className="pr-0 text-right">Value</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {group.items.map((item) => (
            <TableRow key={item.key}>
              <TableCell className="w-full pl-0 whitespace-normal">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span>
                    {item.name} <MetricInfoHint metricKey={item.key} className="align-middle" />
                  </span>
                  <code className="rounded bg-muted px-1.5 py-0.5 text-[11px] whitespace-nowrap">
                    {item.label}
                  </code>
                </div>
                <div className="mt-0.5 text-xs text-muted-foreground">
                  {item.description}
                  {!sharedSource && ` ${item.source}`}
                </div>
              </TableCell>
              <TableCell className="pr-0 text-right align-top tabular-nums">
                {formatMetric(item.key, item.value, data.values)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </PanelSection>
  );
}

// ── prob-act-pairs transition-probability heatmap ─────────────────────────────

function TransitionHeatmap({ logId }: { logId: string }) {
  const q = useTransitionMatrix(logId);
  if (q.isError && !q.data) {
    return (
      <PanelError error={q.error} what="the transition matrix" onRetry={() => void q.refetch()} />
    );
  }
  return (
    <PanelSection
      title={
        <>
          Probability of action pairs
          <code className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-normal whitespace-nowrap">prob-act-pairs</code>
        </>
      }
      hint={<MetricInfoHint metricKey="prob_act_pairs" />}
      description={
        <>
          How often the activity of a column directly follows the activity of a row, in percent of
          all steps out of that row (Grisold et al., 2022).
          {q.data?.truncated ? " Showing the 25 most frequent activities." : ""}
        </>
      }
    >
      {!q.data ? (
        <Skeleton className="h-72 w-full" />
      ) : q.data.activities.length === 0 ? (
        <p className="text-sm text-muted-foreground">No transitions to display.</p>
      ) : (
        <HeatmapGrid logId={logId} matrix={q.data} />
      )}
    </PanelSection>
  );
}

function HeatmapGrid({ logId, matrix }: { logId: string; matrix: TransitionMatrix }) {
  const { activities, matrix: rows } = matrix;
  return (
    <Table className="w-auto border-separate border-spacing-px text-[11px]">
      <TableHeader>
        <tr>
          <td />
          {activities.map((act) => (
            <th
              key={act}
              scope="col"
              title={act}
              className="h-36 min-w-7 align-bottom font-normal text-muted-foreground"
            >
              {/* The row labels carry the full name too, so a cut one is not lost. */}
              <span className="inline-block max-h-34 rotate-180 truncate [writing-mode:vertical-rl]">
                {act}
              </span>
            </th>
          ))}
        </tr>
      </TableHeader>
      <tbody>
        {activities.map((act, i) => (
          <tr key={act}>
            <th scope="row" title={act} className="sticky left-0 max-w-28 truncate bg-card pr-2 text-right font-normal sm:max-w-56">
              <Link
                href={activityHref(logId, act)}
                className="rounded-sm text-muted-foreground outline-none hover:text-foreground hover:underline focus-visible:ring-2 focus-visible:ring-ring/50"
              >
                {act}
              </Link>
            </th>
            {rows[i].map((p, j) => (
              <td
                key={j}
                className="h-7 w-10 rounded-[3px] text-center tabular-nums"
                style={{ backgroundColor: cellColor(p) }}
                title={`${act} → ${activities[j]}: ${(p * 100).toFixed(1)} %`}
              >
                {p > 0 && (p < 0.01 ? "<1" : Math.round(p * 100))}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

/** One hue, kept pale enough that the number in the cell stays readable in both themes. */
function cellColor(p: number): string {
  if (!(p > 0)) return "var(--muted)";
  // Eased, so small values stay visible.
  const share = Math.round(8 + 47 * Math.sqrt(Math.min(1, p)));
  return `color-mix(in oklab, ${seriesColor(0)} ${share}%, transparent)`;
}
