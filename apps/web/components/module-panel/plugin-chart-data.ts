import type { PlotlyTrace } from "@/components/module-panel/plugin-views";

/** What a Plotly trace says, as the points and rows recharts draws. */

export interface Point {
  x: string | number;
  /** `null` is a gap, never 0. */
  y: number | null;
}

/** Bars of a histogram over text; an id column has one value per event. */
const MAX_CATEGORIES = 50;

const list = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const isGap = (v: unknown) => v === null || v === undefined || v === "" || Number.isNaN(v);

function numeric(v: unknown): number | null {
  if (isGap(v) || (typeof v !== "number" && typeof v !== "string")) return null;
  return Number.isFinite(Number(v)) ? Number(v) : null;
}

export function sizeOf(t: PlotlyTrace): number {
  return t.type === "histogram" ? 0 : Math.max(list(t.x).length, list(t.y).length, list(t.values).length);
}

/** False when a trace has text where its numbers belong: such a chart would come out empty. */
export function hasNumbers(t: PlotlyTrace): boolean {
  if (t.type === "histogram") return true;
  const values = t.type === "pie" ? t.values : t.type === "bar" && t.orientation === "h" ? t.x : t.y;
  return list(values).every((v) => isGap(v) || numeric(v) !== null);
}

/**
 * Every `step`-th point of a trace, the same ones in each, so series that share an axis stay
 * aligned. As in Plotly, a missing axis counts 0, 1, 2 … and a point without a place is left out.
 */
export function pointsOf(t: PlotlyTrace, step = 1): Point[] {
  const horizontal = t.type === "bar" && t.orientation === "h";
  const places = list(horizontal ? t.y : t.x);
  const values = list(horizontal ? t.x : t.y);
  const both = places.length > 0 && values.length > 0;
  const length = both ? Math.min(places.length, values.length) : Math.max(places.length, values.length);
  const points: Point[] = [];
  for (let i = 0; i < length; i += step) {
    const x = places.length ? places[i] : i;
    if (isGap(x)) continue;
    points.push({ x: typeof x === "number" ? x : String(x), y: values.length ? numeric(values[i]) : i });
  }
  return points;
}

/** Counts per bin, or per value when they are not numbers. All `lists` share the bins. */
function histogram(lists: unknown[][]): { rows: { x: string; counts: number[] }[]; categories: number } {
  const known = lists.map((values) => values.filter((v) => !isGap(v)));
  const none = () => lists.map(() => 0);
  if (!known.every((values): values is number[] => values.every((v) => typeof v === "number"))) {
    const rows = new Map<string, number[]>();
    known.forEach((values, i) => {
      for (const v of values) {
        const counts = rows.get(String(v)) ?? none();
        counts[i] += 1;
        rows.set(String(v), counts);
      }
    });
    const sum = (counts: number[]) => counts.reduce((a, b) => a + b, 0);
    let all = [...rows].map(([x, counts]) => ({ x, counts }));
    if (all.length > MAX_CATEGORIES) all = all.sort((a, b) => sum(b.counts) - sum(a.counts)).slice(0, MAX_CATEGORIES);
    return { rows: all, categories: rows.size };
  }
  // Not Math.min(...values): that throws from about 100,000 values on.
  let min = Infinity;
  let max = -Infinity;
  for (const values of known) {
    for (const v of values) {
      if (v < min) min = v;
      if (v > max) max = v;
    }
  }
  if (min > max) return { rows: [], categories: 0 };
  const longest = Math.max(...known.map((values) => values.length));
  const bins = Math.min(30, Math.ceil(Math.sqrt(longest)));
  const width = (max - min) / bins || 1;
  // Enough digits that two bins never get the same name.
  const digits = Math.min(20, Math.max(2, 1 - Math.floor(Math.log10(width))));
  const rows = Array.from({ length: bins }, (_, i) => ({ x: `${+(min + i * width).toFixed(digits)}`, counts: none() }));
  known.forEach((values, i) => {
    for (const v of values) rows[Math.min(bins - 1, Math.floor((v - min) / width))].counts[i] += 1;
  });
  return { rows, categories: 0 };
}

/** Not the name: names repeat, and recharts reads a dot in one as a path. */
export const keyOf = (i: number) => `s${i}`;

export type Row = Record<string, string | number | null> & { __x: string | number };

/** One row per bar position, with the value of trace `i` under `keyOf(i)`. */
export function barRows(
  traces: PlotlyTrace[],
  { step, stacked }: { step: number; stacked: boolean },
): { rows: Row[]; /** Set when only the most frequent values are in `rows`. */ cut: { shown: number; of: number } | null } {
  const rows = new Map<string, Row>();
  const rowAt = (x: string | number) => {
    const row = rows.get(String(x)) ?? { __x: String(x) };
    rows.set(String(x), row);
    return row;
  };
  const counted = traces.flatMap((t, i) => (t.type === "histogram" ? [i] : []));
  const bins = histogram(counted.map((i) => (list(traces[i].x).length ? list(traces[i].x) : list(traces[i].y))));
  for (const { x, counts } of bins.rows) counted.forEach((i, n) => (rowAt(x)[keyOf(i)] = counts[n]));
  traces.forEach((t, i) => {
    if (t.type === "histogram") return;
    for (const { x, y } of pointsOf(t, step)) {
      const row = rowAt(x);
      const before = row[keyOf(i)];
      // Bars of one trace at the same place are stacked too.
      row[keyOf(i)] = stacked && y !== null && typeof before === "number" ? before + y : y;
    }
  });
  const cut = bins.categories > bins.rows.length ? { shown: bins.rows.length, of: bins.categories } : null;
  return { rows: [...rows.values()], cut };
}

/** As in Plotly: a label may repeat, a slice without a label has its number, and labels alone are counted. */
export function pieSlices(t: PlotlyTrace): { name: string; value: number }[] {
  const labels = list(t.labels);
  const values = list(t.values);
  const slices = new Map<string, number>();
  for (let i = 0; i < Math.max(labels.length, values.length); i += 1) {
    const value = values.length ? numeric(values[i]) : 1;
    if (value === null || value <= 0) continue;
    const name = isGap(labels[i]) ? String(i) : String(labels[i]);
    slices.set(name, (slices.get(name) ?? 0) + value);
  }
  return [...slices].map(([name, value]) => ({ name, value }));
}
