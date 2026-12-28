"use client";

import { useState } from "react";
import Link from "next/link";
import { Gauge } from "lucide-react";

import { InfoHint, seriesColor } from "@/components/dashboards/kit";
import { EmptyState } from "@/components/empty-state";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { cn } from "@/lib/cn";
import { activityHref } from "@/lib/dashboards/drill";
import { formatDuration, formatNumber } from "@/lib/format";

import type { BottleneckItem } from "./queries";

/** Rows shown before "Show all": a log with hundreds of activities can flag half of them. */
const FIRST_ROWS = 25;

const COLUMNS = [
  {
    title: "Avg time spent",
    ask: "What does average time spent mean?",
    info: "Average time a case spends at this activity — waiting plus processing — measured from the activity's event until the case moves on to its next step.",
  },
  {
    title: "Frequency",
    ask: "What does frequency mean?",
    info: "How many times this activity occurred across all cases in the log.",
  },
  {
    title: "P90 time spent",
    ask: "What does P90 time spent mean?",
    info: "90% of visits to this activity take less time than this; only the slowest 10% take longer.",
  },
  {
    title: "Share",
    ask: "What does share mean?",
    info: "This activity's share of the total time spent across all activities in the process: the times to the next event of its case, added up. Big shares are where speeding up pays off most.",
  },
  {
    title: "Distribution",
    ask: "What does the distribution show?",
    info: "The spread of time-spent values at this activity: each bar is a duration range, taller bars mean more occurrences in that range.",
  },
];

export function BottleneckTable({
  logId,
  items,
  linkedActivity,
}: {
  logId: string;
  items: BottleneckItem[];
  /** Highlighted on arrival; a click on a row moves or removes the highlight. */
  linkedActivity: string | null;
}) {
  const [selected, setSelected] = useState(linkedActivity);
  const [all, setAll] = useState(
    () => items.findIndex((i) => i.activity === linkedActivity) >= FIRST_ROWS,
  );

  if (!items.length) {
    return (
      <EmptyState
        icon={Gauge}
        title="No bottlenecks detected"
        description="Cases spend a similar amount of time at every activity, so no step stands out as unusually slow."
        className="py-8"
      />
    );
  }
  const rows = all ? items : items.slice(0, FIRST_ROWS);
  return (
    <div className="space-y-3">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="w-12">#</TableHead>
            <TableHead>Activity</TableHead>
            {COLUMNS.map((c) => (
              <TableHead key={c.title} className="text-right">
                <span className="inline-flex items-center gap-1">
                  {c.title}
                  <InfoHint label={c.ask}>{c.info}</InfoHint>
                </span>
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((item) => (
            <TableRow
              key={item.activity}
              className={cn("cursor-pointer", selected === item.activity && "bg-muted")}
              onClick={() => setSelected(selected === item.activity ? null : item.activity)}
            >
              <TableCell className="tabular-nums text-muted-foreground">{item.rank}</TableCell>
              <TableCell className="max-w-48 truncate sm:max-w-xs font-medium">
                <Link
                  href={activityHref(logId, item.activity)}
                  title={item.activity}
                  className="hover:underline"
                  onClick={(e) => e.stopPropagation()}
                >
                  {item.activity}
                </Link>
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatDuration(item.avg_sojourn_s)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatNumber(item.frequency)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatDuration(item.p90_sojourn_s)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {(item.share_of_total_time * 100).toFixed(1)}%
              </TableCell>
              <TableCell>
                <Spark counts={item.histogram.map((h) => h.count)} />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {items.length > FIRST_ROWS && (
        <Button variant="outline" size="sm" onClick={() => setAll(!all)}>
          {all ? `Show the first ${FIRST_ROWS}` : `Show all ${formatNumber(items.length)}`}
        </Button>
      )}
    </div>
  );
}

/** The bars as one path: a chart component per row made long tables slow. */
function Spark({ counts }: { counts: number[] }) {
  const max = Math.max(1, ...counts);
  const step = 80 / Math.max(1, counts.length);
  const path = counts
    .map((n, i) => `M${i * step} 24v${(-24 * n) / max}h${step * 0.8}V24z`)
    .join("");
  return (
    <svg width={80} height={24} aria-hidden className="ml-auto block">
      <path d={path} fill={seriesColor(0)} />
    </svg>
  );
}
