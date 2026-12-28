"use client";

import Link from "next/link";
import { Filter } from "lucide-react";

import { useLogCounts } from "@/lib/queries";
import { formatNumber } from "@/lib/format";
import type { EventLogDetail } from "@/lib/api-types";

/** Says on every page of a log that its figures cover a part of the events only. */
export function ActiveFilterBanner({ log }: { log: EventLogDetail }) {
  const counts = useLogCounts(log);
  if (!log.active_filter?.length) return null;
  return (
    <div className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg border border-primary/30 bg-primary/5 px-3 py-2 text-sm">
      <Filter className="h-4 w-4 shrink-0" aria-hidden />
      <span className="min-w-48 flex-1">
        A filter is applied to this log.
        {counts &&
          ` All tabs and modules use ${formatNumber(counts.cases_count)} of ${formatNumber(log.cases_count)} cases and ${formatNumber(counts.events_count)} of ${formatNumber(log.events_count)} events.`}
      </span>
      <Link href={`/processes/${log.id}?tab=events`} className="underline underline-offset-4">
        Change or remove it
      </Link>
    </div>
  );
}
