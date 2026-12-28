import { parseLogTime } from "@/lib/format";

export interface Drift {
  type: string;
  start_timestamp: string;
  end_timestamp: string;
}

/** A drift as the slices it lies in, `first` to `last`. */
export interface Band {
  type: string;
  first: number;
  last: number;
}

/** Each drift as the range of slices it overlaps; one outside the chart is dropped. */
export function driftBands(slices: { start: string | null; end: string | null }[], drifts: Drift[]): Band[] {
  return drifts.flatMap((d) => {
    const a = parseLogTime(d.start_timestamp);
    const b = parseLogTime(d.end_timestamp);
    const hit = slices.flatMap((s, index) =>
      s.start && s.end && parseLogTime(s.start) <= Math.max(a, b) && parseLogTime(s.end) >= Math.min(a, b)
        ? [index]
        : [],
    );
    return hit.length ? [{ type: d.type, first: hit[0], last: hit[hit.length - 1] }] : [];
  });
}

/** Where to shade a band on a chart of `count` slices: one within a single slice needs a width. */
export function shadedRange({ first, last }: Band, count: number): [number, number] {
  if (first < last) return [first, last];
  return first + 1 < count ? [first, first + 1] : [Math.max(0, first - 1), first];
}
