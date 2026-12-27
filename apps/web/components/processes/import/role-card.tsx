"use client";

import { useId } from "react";
import { Sparkles } from "lucide-react";

import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { ColumnRoleQuality, ProbeColumn } from "@/lib/api-types";
import { cn } from "@/lib/cn";
import { stagger } from "@/lib/stagger";

export const NONE_VALUE = "__none__";

/** The canonical roles, in the order the mapping step presents them. */
export const REQUIRED_ROLES = ["case_id", "activity", "timestamp"] as const;
export const OPTIONAL_ROLES = ["end_timestamp", "resource", "cost"] as const;

export const ROLE_LABELS: Record<string, string> = {
  case_id: "Case ID",
  activity: "Activity",
  timestamp: "Timestamp",
  end_timestamp: "End timestamp",
  resource: "Resource",
  cost: "Cost",
};

export const ROLE_HINTS: Record<string, string> = {
  case_id: "Groups events into one run of the process",
  activity: "The step that was performed",
  timestamp: "When the step happened",
  end_timestamp: "When the step finished, if the log records both",
  resource: "Who or what performed the step",
  cost: "Cost attached to the step",
};

/** How the mapping was arrived at – shown so a guess never passes as a fact. */
const QUALITY_LABEL: Record<ColumnRoleQuality, string> = {
  user: "Your choice",
  exact: "Matched",
  fuzzy: "Guessed",
  fallback: "Inferred from data",
};

export function isLowConfidence(quality: ColumnRoleQuality | undefined): boolean {
  return quality === "fuzzy" || quality === "fallback" || quality === undefined;
}

/**
 * One canonical role: which column feeds it, how confident that is, and what
 * the data in that column actually looks like. The sample values are the whole
 * point of the step - they turn "trust the guess" into a two-second check.
 */
export function RoleCard({
  role,
  value,
  quality,
  columns,
  required,
  index,
  aiSuggested,
  onChange,
  dates,
}: {
  role: string;
  value: string | undefined;
  quality: ColumnRoleQuality | undefined;
  columns: ProbeColumn[];
  required?: boolean;
  index: number;
  /** Filled by the AI second opinion rather than the resolver. */
  aiSuggested?: boolean;
  onChange: (column: string | undefined) => void;
  /** Set if the user may decide here how the dates are read. */
  dates?: DateChoice;
}) {
  const column = columns.find((c) => c.name === value);
  const unset = !value;
  const low = required && isLowConfidence(quality);

  return (
    <div
      style={stagger(index)}
      className={cn(
        "animate-in fade-in-0 slide-in-from-bottom-1 fill-mode-both space-y-2 rounded-lg border p-3 duration-300",
        required && unset
          ? "border-destructive/40 bg-destructive/5"
          : low
            ? "border-amber-500/40 bg-amber-500/5"
            : "border-border bg-surface",
      )}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <Label className="text-sm font-medium">
            {ROLE_LABELS[role] ?? role}
            {required && <span className="ml-1 text-destructive">*</span>}
          </Label>
          <p className="mt-0.5 text-xs text-muted-foreground">{ROLE_HINTS[role]}</p>
        </div>
        {aiSuggested && !unset ? (
          <span className="inline-flex shrink-0 items-center gap-1 rounded-sm bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-primary">
            <Sparkles className="h-2.5 w-2.5" />
            AI
          </span>
        ) : (
          <QualityChip quality={quality} unset={unset} required={required} />
        )}
      </div>

      <Select
        value={value ?? (required ? "" : NONE_VALUE)}
        onValueChange={(v) => onChange(v === NONE_VALUE ? undefined : v)}
      >
        <SelectTrigger
          className="w-full cursor-pointer"
          aria-label={`Column for ${ROLE_LABELS[role] ?? role}`}
        >
          <SelectValue placeholder="Pick a column" />
        </SelectTrigger>
        <SelectContent>
          {!required && (
            <SelectItem value={NONE_VALUE} className="cursor-pointer">
              – not in this log
            </SelectItem>
          )}
          {columns.map((c) => (
            <SelectItem key={c.name} value={c.name} className="cursor-pointer">
              {c.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>

      {role === "timestamp" && !column && !columns.some((c) => c.first_date) ? (
        <p className="text-xs text-destructive">
          No column looks like a date. Pick the one that says when each step happened, or export the
          file again with it.
        </p>
      ) : (
        <SampleValues column={column} />
      )}
      {column && (role === "timestamp" || role === "end_timestamp") && (
        <DateReading column={column} choice={dates} />
      )}
    </div>
  );
}

interface DateChoice {
  dayFirst: boolean | null;
  onDayFirst: (dayFirst: boolean) => void;
}

/** What the import makes of the first date, and the one question it cannot answer itself. */
function DateReading({ column, choice }: { column: ProbeColumn; choice?: DateChoice }) {
  const name = useId();
  if (!column.first_date) {
    if (column.samples.length === 0) return null;
    return (
      <p className="text-[11px] text-amber-700 dark:text-amber-400">
        These values do not look like dates. Pick another column, or enter the timestamp format
        under the parser settings.
      </p>
    );
  }
  const ambiguous = Boolean(column.date_order_ambiguous);
  return (
    <div className="space-y-1.5 text-[11px] text-muted-foreground">
      {ambiguous && choice ? (
        <fieldset className="space-y-1.5">
          <legend className="text-amber-700 dark:text-amber-400">
            These dates can be read two ways. Which is right?
          </legend>
          {[true, false].map((dayFirst) => (
            <label key={String(dayFirst)} className="flex cursor-pointer items-center gap-1.5">
              <input
                type="radio"
                name={name}
                className="cursor-pointer accent-primary"
                checked={choice.dayFirst === dayFirst}
                onChange={() => choice.onDayFirst(dayFirst)}
              />
              <span>
                {dayFirst ? "Day first" : "Month first"}:{" "}
                {longDate(column.first_date as string, dayFirst)}
              </span>
            </label>
          ))}
        </fieldset>
      ) : (
        !ambiguous && <p>First date read as {longDate(column.first_date)}</p>
      )}
      {column.has_time === false && (
        <p className="text-amber-700 dark:text-amber-400">
          No time of day, so durations are whole days. If the time is in a column of its own, join
          the two in your export.
        </p>
      )}
    </div>
  );
}

/** An ambiguous date arrives read month first; `swap` turns it into the other reading. */
function longDate(iso: string, swap = false): string {
  const [, y, m, d, time] = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/.exec(iso) ?? [];
  if (!y) return iso;
  const [month, day] = swap ? [d, m] : [m, d];
  const date = new Date(Date.UTC(Number(y), Number(month) - 1, Number(day)));
  const text = new Intl.DateTimeFormat("en-GB", { dateStyle: "long", timeZone: "UTC" }).format(date);
  return time === "00:00" ? text : `${text}, ${time}`;
}

function QualityChip({
  quality,
  unset,
  required,
}: {
  quality: ColumnRoleQuality | undefined;
  unset: boolean;
  required?: boolean;
}) {
  if (unset) {
    return (
      <span
        className={cn(
          "shrink-0 rounded-sm px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide",
          required
            ? "bg-destructive/10 text-destructive"
            : "bg-muted text-muted-foreground",
        )}
      >
        {required ? "Not mapped" : "Optional"}
      </span>
    );
  }
  if (!quality) return null;

  const guessed = quality === "fuzzy" || quality === "fallback";
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center gap-1 rounded-sm px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide",
        guessed
          ? "bg-amber-500/10 text-amber-700 dark:text-amber-400"
          : quality === "user"
            ? "bg-primary/10 text-primary"
            : "bg-chart-2/15 text-chart-2",
      )}
    >
      {guessed && <Sparkles className="h-2.5 w-2.5" />}
      {QUALITY_LABEL[quality]}
    </span>
  );
}

function SampleValues({ column }: { column: ProbeColumn | undefined }) {
  if (!column) {
    return (
      <p className="text-xs text-muted-foreground">
        Pick a column to preview its values.
      </p>
    );
  }
  if (column.samples.length === 0) {
    return <p className="text-xs text-amber-700 dark:text-amber-400">No values in the sample.</p>;
  }
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap gap-1">
        {column.samples.map((sample) => (
          <code
            key={sample}
            className="max-w-full truncate rounded bg-muted px-1.5 py-0.5 font-mono text-[11px]"
          >
            {sample}
          </code>
        ))}
      </div>
      {column.coverage < 1 && (
        <p className="text-[11px] text-amber-700 dark:text-amber-400">
          Empty in {Math.round((1 - column.coverage) * 100)}% of the sampled rows
        </p>
      )}
    </div>
  );
}
