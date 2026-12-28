"use client";

import { useEffect } from "react";

import { PanelNotice, PanelSection } from "@/components/module-panel";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { DashboardFilterBar } from "@/components/dashboards/dashboard-filter-bar";
import { DashboardTimeRange } from "@/components/dashboards/dashboard-time-range";
import { useEventColumns, useTimeBounds } from "@/lib/dashboard-queries";
import { formatNumber } from "@/lib/format";
import type { FilterEntry } from "@/lib/api-types";

import { useLogFilterDetail } from "./queries";
import type { LogSummary, Side } from "./types";

/** One side's editable state. Column filters and the time window are kept apart
 *  because two different controls own them; they are concatenated (time first,
 *  matching the platform's own order) into the flat `Side.filter` that travels
 *  to the backend. */
export interface SideState {
  /** React key of its picker, so that a swap moves the picker with the side: the
   *  time slider shows the window it was mounted with. */
  id: number;
  log: string;
  columnFilters: FilterEntry[];
  timeFilters: FilterEntry[];
  /** The log's committed filter has been copied in. Until then nothing is compared. */
  seeded: boolean;
}

let nextId = 0;

export function newSide(log: string, timeFilters?: FilterEntry[]): SideState {
  return {
    id: nextId++,
    log,
    columnFilters: [],
    timeFilters: timeFilters ?? [],
    seeded: Boolean(timeFilters),
  };
}

export function toSide(s: SideState): Side {
  return { log: s.log, filter: [...s.timeFilters, ...s.columnFilters] };
}

export function filterCount(s: SideState): number {
  return s.columnFilters.length + (s.timeFilters.length > 0 ? 1 : 0);
}

/** Human label for a side: the log's name plus how narrowed it is. With both
 *  sides allowed to point at the same log, the log name alone is ambiguous —
 *  the filter is what tells the two cohorts apart. */
export function sideLabel(
  letter: string,
  s: SideState,
  logs: LogSummary[],
): string {
  const name = logs.find((l) => l.id === s.log)?.name ?? "–";
  const n = filterCount(s);
  return n > 0 ? `${letter} · ${name} (${n} filter${n > 1 ? "s" : ""})` : `${letter} · ${name}`;
}

/**
 * Log picker + independent filter editor for ONE side of the comparison.
 *
 * Reuses the platform's own column-filter bar and time-range slider (the same
 * controls the dashboard and the module-panel filter shell use), so the filter
 * vocabulary is identical everywhere. The picked log's committed Events-tab
 * filter seeds the side once — without that the panel would silently apply a
 * filter the user can't see, or silently drop one they had committed.
 */
export function SidePicker({
  letter,
  swatch,
  logs,
  value,
  onChange,
}: {
  letter: string;
  swatch: string;
  logs: LogSummary[];
  value: SideState;
  onChange: (next: SideState) => void;
}) {
  const logId = value.log;
  const columnsQ = useEventColumns(logId);
  const boundsQ = useTimeBounds(logId);
  const detailQ = useLogFilterDetail(logId);

  // Once per picked log, so that clearing a copied filter sticks.
  useEffect(() => {
    if (value.seeded || !detailQ.data || boundsQ.isPending) return;
    const committed = detailQ.data.active_filter ?? [];
    const tsField = boundsQ.data?.field;
    const timeFilters = committed.filter(
      (f) => !!tsField && f.field === tsField && (f.op === "gte" || f.op === "lte"),
    );
    const columnFilters = committed.filter((f) => !timeFilters.includes(f));
    onChange({ ...value, columnFilters, timeFilters, seeded: true });
  }, [value, detailQ.data, boundsQ.isPending, boundsQ.data, onChange]);

  const cases = logs.find((l) => l.id === value.log)?.cases_count;
  const hasBounds = !!boundsQ.data?.field && !!boundsQ.data.min_ts && !!boundsQ.data.max_ts;

  return (
    <PanelSection
      title={
        <>
          <span className="size-2.5 shrink-0 rounded-sm" style={{ background: swatch }} aria-hidden />
          {letter}
        </>
      }
      actions={
        <span className="text-xs text-muted-foreground tabular-nums">
          {typeof cases === "number" && `${formatNumber(cases)} cases`}
          {filterCount(value) > 0 && " before the filter"}
        </span>
      }
      contentClassName="space-y-2"
    >
      <Select
        value={value.log}
        onValueChange={(log) =>
          // Another log has other columns, so the filters go. The picker stays (same id).
          onChange({ ...newSide(log), id: value.id })
        }
      >
        <SelectTrigger className="w-full" aria-label={`Log ${letter}`}>
          <SelectValue placeholder="Pick a log" />
        </SelectTrigger>
        <SelectContent>
          {logs.map((l) => (
            <SelectItem key={l.id} value={l.id}>
              {l.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>

      {detailQ.isError && !detailQ.data && !value.seeded ? (
        <PanelNotice tone="error">
          Could not read the filter of this log.{" "}
          <button
            type="button"
            className="cursor-pointer underline underline-offset-2"
            onClick={() => void detailQ.refetch()}
          >
            Try again
          </button>
        </PanelNotice>
      ) : columnsQ.isPending || !value.seeded ? (
        <Skeleton className="h-20 w-full" />
      ) : (
        <div className="overflow-hidden rounded-lg border border-border">
          <DashboardFilterBar
            compact
            logId={value.log}
            columns={columnsQ.data ?? []}
            filters={value.columnFilters}
            onChange={(next) => onChange({ ...value, columnFilters: next })}
          />
          {hasBounds && (
            <DashboardTimeRange
              compact
              // Re-mount per log, so the slider starts from that log's bounds and window.
              key={value.log}
              bounds={boundsQ.data}
              committed={value.timeFilters}
              onChange={(next) => onChange({ ...value, timeFilters: next })}
            />
          )}
        </div>
      )}
    </PanelSection>
  );
}
