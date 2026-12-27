import { AlertTriangle } from "lucide-react";

import type { EventLogDetail } from "@/lib/api-types";
import { formatNumber } from "@/lib/format";

/** What the import left out or had to assume - facts that change the figures of the log. */
function importNotes(log: EventLogDetail): string[] {
  const schema = log.detected_schema ?? {};
  const count = (key: string) => Number(schema[key] ?? 0);
  const rows = (n: number) => `${formatNumber(n)} ${n === 1 ? "row was" : "rows were"} left out`;

  const notes: string[] = [];
  const noDate = count("rows_dropped_invalid_timestamp");
  const noCase = count("rows_dropped_missing_case");
  if (noDate > 0) notes.push(`${rows(noDate)}: no readable timestamp.`);
  if (noCase > 0) notes.push(`${rows(noCase)}: no case ID.`);
  const unnamed = count("events_without_activity");
  if (unnamed > 0) {
    notes.push(
      `${formatNumber(unnamed)} ${unnamed === 1 ? "event has" : "events have"} no activity ` +
        "and count as “(no activity)”.",
    );
  }
  if (schema.date_order_ambiguous === true) {
    notes.push(
      `Dates like 03/04 were read ${schema.day_first ? "day" : "month"} first; ` +
        "the file does not say which is right. Import it again to choose the other order.",
    );
  }
  return notes;
}

export function ImportNotes({ log }: { log: EventLogDetail }) {
  const notes = importNotes(log);
  if (notes.length === 0) return null;
  return (
    <div className="flex items-start gap-2 rounded-md border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400">
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
      <ul className="space-y-1">
        {notes.map((note) => (
          <li key={note}>{note}</li>
        ))}
      </ul>
    </div>
  );
}
