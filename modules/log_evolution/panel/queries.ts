"use client";

import { useQuery } from "@tanstack/react-query";

import { CHART_CHROME, SERIES_SLOTS, seriesColor } from "@/components/dashboards/kit";
import { api } from "@/lib/api";

const STALE_TIME = 30_000;

export type Granularity = "auto" | "daily" | "weekly" | "monthly" | "quarterly" | "yearly";

// Per-period volume bundle – one payload feeds the arrivals/WIP/activity-mix
// widgets so they share a single cached fetch. Mirrors the backend
// `compute_evolution` schema (modules/log_evolution/evolution.py).
export interface ActivityMix {
  activities: string[];
  series: number[][]; // one row per activity, aligned to `periods`
}

export interface LogEvolution {
  kind: "log_evolution";
  granularity: string;
  freq: string;
  periods: string[];
  arrivals: number[];
  completions: number[];
  active: number[];
  events: number[];
  activity_mix: ActivityMix;
}

export interface DottedPoint {
  y: number; // case rank (cases ordered by start time)
  t: number; // event time, epoch milliseconds
  a: number; // index into `activities`
}

export interface LogDotted {
  kind: "log_dotted";
  total_events: number;
  sampled: boolean;
  max_points: number;
  n_cases: number;
  activities: string[];
  points: DottedPoint[];
}

export function useEvolution(logId: string, granularity: Granularity) {
  return useQuery<LogEvolution>({
    queryKey: ["modules", "log_evolution", "timeseries", logId, granularity],
    queryFn: () =>
      api<LogEvolution>(
        `/api/v1/modules/log_evolution/timeseries?log_id=${encodeURIComponent(
          logId,
        )}&granularity=${granularity}`,
      ),
    enabled: Boolean(logId),
    staleTime: STALE_TIME,
  });
}

export function useDotted(logId: string, maxPoints: number) {
  return useQuery<LogDotted>({
    queryKey: ["modules", "log_evolution", "dotted", logId, maxPoints],
    queryFn: () =>
      api<LogDotted>(
        `/api/v1/modules/log_evolution/dotted?log_id=${encodeURIComponent(
          logId,
        )}&max_points=${maxPoints}`,
      ),
    enabled: Boolean(logId),
    staleTime: STALE_TIME,
  });
}

// ── shared chart helpers ──────────────────────────────────────────────────────

const OTHER = "Other";

/** Colour of activity `i` in the module's fixed order (most frequent first). The kit has 8
 * series colours; activities 9 to 12 get a shade of the first four. */
export function activityColor(name: string, i: number): string {
  if (name === OTHER) return CHART_CHROME.muted;
  return i < SERIES_SLOTS
    ? seriesColor(i)
    : `color-mix(in oklab, ${seriesColor(i)} 55%, var(--foreground))`;
}

export const AXIS = {
  stroke: CHART_CHROME.axis,
  tick: { fontSize: 10, fill: CHART_CHROME.muted },
} as const;

/** A week is labelled "2025-01-06/2025-01-12"; the axis has room for its first day only. */
export function periodTick(label: string): string {
  return label.split("/")[0];
}

// The log's own time: it travels as UTC, whatever zone the viewer is in.
export function formatDay(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

export function formatMinute(ms: number): string {
  return new Date(ms).toISOString().slice(0, 16).replace("T", " ");
}
