"use client";

import { LegendDot } from "@/components/dashboards/kit";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatLogTime } from "@/lib/format";

import type { CdeDrift } from "./queries";

// Same colours as CV4CDD's drift map and the platform's over-time charts.
const DRIFT_COLORS: Record<string, string> = {
  sudden: "rgb(220 38 38)",
  gradual: "rgb(30 144 255)",
  incremental: "rgb(217 70 239)",
  recurring: "rgb(6 182 212)",
};

function DriftType({ type, count }: { type: string; count?: number }) {
  const label = type.charAt(0).toUpperCase() + type.slice(1);
  return (
    <LegendDot
      color={DRIFT_COLORS[type] ?? "rgb(202 138 4)"}
      label={count === undefined ? label : `${label} ×${count}`}
    />
  );
}

export function DriftTable({
  drifts,
  selectedKey,
  onSelect,
}: {
  drifts: CdeDrift[];
  selectedKey: string;
  onSelect: (key: string) => void;
}) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Type</TableHead>
          <TableHead>Start</TableHead>
          <TableHead>Activities</TableHead>
          <TableHead className="text-right">Confidence</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {drifts.map((d, i) => {
          const selected = d.drift_key === selectedKey;
          return (
            <TableRow
              key={`${d.drift_key}-${i}`}
              onClick={() => onSelect(d.drift_key)}
              data-state={selected ? "selected" : undefined}
              className="cursor-pointer"
            >
              <TableCell>
                {/* For the keyboard; its click reaches the row's handler. */}
                <button
                  type="button"
                  aria-pressed={selected}
                  className="cursor-pointer rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <DriftType type={d.type} />
                </button>
              </TableCell>
              <TableCell className="tabular-nums text-muted-foreground">
                {formatLogTime(d.start_timestamp, { dateStyle: "medium", timeStyle: "short" })}
              </TableCell>
              <TableCell className="min-w-40 whitespace-normal break-words">
                {d.start_activity || "–"} → {d.end_activity || "–"}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {(d.confidence * 100).toFixed(1)}%
              </TableCell>
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}

export function DriftTypeLegend({ drifts }: { drifts: CdeDrift[] }) {
  return (
    <span className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
      {[...new Set(drifts.map((d) => d.type))].map((type) => (
        <DriftType key={type} type={type} count={drifts.filter((d) => d.type === type).length} />
      ))}
    </span>
  );
}
