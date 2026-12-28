"use client";

import { useMemo, useState } from "react";
import { Check, ListFilter } from "lucide-react";
import { Popover } from "radix-ui";

import { cn } from "@/lib/cn";
import { formatNumber } from "@/lib/format";

import { CappedList } from "./CappedList";
import type { ActivityObjectTypesData } from "./queries";

export type MatrixMetric = "events" | "objects";

const SEP = " ";

// ── sequential cell ramp ─────────────────────────────────────────────────────
// One blue hue, light→dark: colourblind-safe because intensity is carried by
// lightness alone (the old ramp mixed up to 86% of the near-black `--primary`
// under near-black numerals — unreadable at the top end). The ramp is mixed
// over `--card` so it adapts to light/dark themes, and the top is capped so
// the darkest cell still holds ≥ 4.5:1 against its numeral.
const RAMP_HEX = "#1d4ed8"; // blue-700
const RAMP_RGB = { r: 29, g: 78, b: 216 };
const MIX_MIN = 8; // % ramp colour for the smallest non-zero value
const MIX_MAX = 70; // softened top end – extremes stay readable

function mixFor(value: number, max: number): number {
  if (value <= 0 || max <= 0) return 0;
  return MIX_MIN + Math.round((value / max) * (MIX_MAX - MIX_MIN));
}

const cellBg = (mix: number): string => `color-mix(in srgb, ${RAMP_HEX} ${mix}%, var(--card))`;

/** Numeral colour for a cell, from the WCAG relative luminance of `mix`% ramp
 *  composited on a white card: whichever of white / theme-foreground contrasts
 *  more wins (white on dark cells, dark on light cells). On dark themes the
 *  card is near-black, so the real cell is darker than computed here and both
 *  branches resolve to light-on-dark (`--foreground` is near-white there). */
function cellInk(mix: number): string {
  const lin = (c: number) => {
    const s = c / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  const blend = (c: number) => (c * mix) / 100 + 255 * (1 - mix / 100);
  const L =
    0.2126 * lin(blend(RAMP_RGB.r)) +
    0.7152 * lin(blend(RAMP_RGB.g)) +
    0.0722 * lin(blend(RAMP_RGB.b));
  const contrastWhite = 1.05 / (L + 0.05);
  const contrastDark = (L + 0.05) / 0.053; // foreground ≈ oklch(0.145) → Y ≈ 0.003
  return contrastWhite > contrastDark ? "#ffffff" : "var(--foreground)";
}

/** Activity (rows) × object-type (cols) heatmap. Cell intensity encodes the
 *  selected metric — how many events touch the type, or how many distinct
 *  objects are involved. Mirrors pm4py's event-to-object-type view. */
export function MatrixHeatmap({
  data,
  metric = "events",
  compact = false,
}: {
  data: ActivityObjectTypesData;
  metric?: MatrixMetric;
  compact?: boolean;
}) {
  // Hidden-set filters (empty = everything visible, the default). Intensity is
  // still scaled against the unfiltered max so filtering never repaints the
  // surviving cells.
  const [hiddenRows, setHiddenRows] = useState<ReadonlySet<string>>(new Set());
  const [hiddenCols, setHiddenCols] = useState<ReadonlySet<string>>(new Set());

  const { cellMap, max } = useMemo(() => {
    const m = new Map<string, ActivityObjectTypesData["cells"][number]>();
    let mx = 0;
    for (const c of data.cells) {
      m.set(`${c.activity}${SEP}${c.object_type}`, c);
      mx = Math.max(mx, c[metric]);
    }
    return { cellMap: m, max: mx };
  }, [data.cells, metric]);

  if (data.activities.length === 0 || data.object_types.length === 0) {
    return (
      <p className="py-6 text-center text-xs text-muted-foreground">
        No activity / object-type relations in this log.
      </p>
    );
  }

  const activities = data.activities.filter((a) => !hiddenRows.has(a));
  const objectTypes = data.object_types.filter((ot) => !hiddenCols.has(ot));

  const labelW = compact ? "minmax(96px,1fr)" : "minmax(140px,1.4fr)";
  const cellH = compact ? "h-7" : "h-9";

  return (
    <div className="w-full">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <MatrixFilter
          label="Activities"
          options={data.activities}
          hidden={hiddenRows}
          onChange={setHiddenRows}
        />
        <MatrixFilter
          label="Object types"
          options={data.object_types}
          hidden={hiddenCols}
          onChange={setHiddenCols}
        />
        <div className="ml-auto flex items-center gap-1.5 text-[10px] text-muted-foreground">
          <span>low</span>
          <span
            aria-hidden
            className="h-2 w-14 rounded-full border border-border/50"
            style={{
              background: `linear-gradient(to right, ${cellBg(MIX_MIN)}, ${cellBg(MIX_MAX)})`,
            }}
          />
          <span>high</span>
        </div>
      </div>

      {activities.length === 0 || objectTypes.length === 0 ? (
        <p className="py-6 text-center text-xs text-muted-foreground">
          Everything is filtered out — re-enable some{" "}
          {activities.length === 0 ? "activities" : "object types"} above.
        </p>
      ) : (
        <CappedList rows={activities}>
          {(shown) => (
            <div className="w-full overflow-auto">
              <div
                className="grid gap-px text-xs"
                style={{
                  gridTemplateColumns: `${labelW} repeat(${objectTypes.length}, minmax(56px, 1fr))`,
                }}
              >
                {/* Header */}
                <div className="sticky left-0 z-10 bg-card" />
                {objectTypes.map((ot) => (
                  <div
                    key={ot}
                    className="truncate px-1.5 pb-1 text-center font-medium text-muted-foreground"
                    title={ot}
                  >
                    {ot}
                  </div>
                ))}

                {/* Rows */}
                {shown.map((act) => (
                  <Row
                    key={act}
                    activity={act}
                    objectTypes={objectTypes}
                    cellMap={cellMap}
                    metric={metric}
                    max={max}
                    cellH={cellH}
                  />
                ))}
              </div>
            </div>
          )}
        </CappedList>
      )}
    </div>
  );
}

function Row({
  activity,
  objectTypes,
  cellMap,
  metric,
  max,
  cellH,
}: {
  activity: string;
  objectTypes: string[];
  cellMap: Map<string, ActivityObjectTypesData["cells"][number]>;
  metric: MatrixMetric;
  max: number;
  cellH: string;
}) {
  return (
    <>
      <div
        className="sticky left-0 z-10 flex items-center truncate bg-card pr-2 font-medium"
        title={activity}
      >
        {activity}
      </div>
      {objectTypes.map((ot) => {
        const cell = cellMap.get(`${activity}${SEP}${ot}`);
        const value = cell?.[metric] ?? 0;
        const mix = mixFor(value, max);
        return (
          // A native tooltip: a component per cell is thousands of them on a large log.
          <div
            key={ot}
            title={`${activity} → ${ot}: ${formatNumber(cell?.events ?? 0)} events · ${formatNumber(cell?.objects ?? 0)} objects`}
            className={cn(
              "flex items-center justify-center rounded-sm tabular-nums",
              cellH,
              value === 0 && "text-muted-foreground",
            )}
            style={
              value > 0
                ? { backgroundColor: cellBg(mix), color: cellInk(mix) }
                : { backgroundColor: "var(--muted)" }
            }
          >
            {value > 0 ? formatNumber(value) : "·"}
          </div>
        );
      })}
    </>
  );
}

// Multi-select dropdown: a popover with a checkable list, defaulting to
// everything visible. Built on the raw radix `Popover` primitive (the shadcn
// popover/checkbox wrappers aren't bundler runtime-externals), styled to match
// `components/ui/popover.tsx`.
function MatrixFilter({
  label,
  options,
  hidden,
  onChange,
}: {
  label: string;
  options: string[];
  hidden: ReadonlySet<string>;
  onChange: (next: ReadonlySet<string>) => void;
}) {
  const toggle = (name: string) => {
    const next = new Set(hidden);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    onChange(next);
  };
  const visible = options.length - options.filter((o) => hidden.has(o)).length;
  const filtered = visible < options.length;

  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <button
          type="button"
          className={cn(
            "inline-flex h-6 cursor-pointer items-center gap-1 rounded-md border bg-card px-1.5 text-[11px] font-medium transition-colors hover:bg-accent hover:text-accent-foreground",
            filtered ? "text-foreground" : "text-muted-foreground",
          )}
          title={`Choose which ${label.toLowerCase()} are shown`}
        >
          <ListFilter className="size-3" />
          {label}
          {filtered && (
            <span className="tabular-nums">
              {visible}/{options.length}
            </span>
          )}
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="start"
          sideOffset={4}
          className="z-50 w-56 origin-(--radix-popover-content-transform-origin) rounded-md border bg-popover p-1 text-popover-foreground shadow-md outline-hidden data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95 data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=open]:zoom-in-95"
        >
          {filtered && (
            <button
              type="button"
              onClick={() => onChange(new Set())}
              className="flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs font-medium text-primary outline-none hover:bg-accent hover:text-accent-foreground"
            >
              Show all {options.length}
            </button>
          )}
          <div className="max-h-56 overflow-y-auto">
            {options.map((name) => {
              const on = !hidden.has(name);
              return (
                <button
                  key={name}
                  type="button"
                  onClick={() => toggle(name)}
                  className={cn(
                    "flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs outline-none hover:bg-accent hover:text-accent-foreground",
                    on ? "font-medium" : "text-muted-foreground",
                  )}
                >
                  <Check className={cn("size-3.5 shrink-0", on ? "opacity-100" : "opacity-0")} />
                  <span className="truncate" title={name}>
                    {name}
                  </span>
                </button>
              );
            })}
          </div>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
