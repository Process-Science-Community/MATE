"use client";

import { useQuery } from "@tanstack/react-query";

import { api, rawFetch } from "@/lib/api";

export interface Cv4cddDrift {
  type: "sudden" | "gradual" | "incremental" | "recurring" | string;
  start_timestamp: string;
  end_timestamp: string;
  start_window: number;
  end_window: number;
  confidence: number;
  bbox: [number, number, number, number];
}

export interface Cv4cddResults {
  kind: "cv4cdd_detections";
  drifts: Cv4cddDrift[];
  n_windows: number;
  /** Windows at the end without a case. Missing in results of older versions. */
  empty_windows?: number;
  confidence_threshold?: number;
  ran?: boolean;
}

const KEYS = {
  results: (logId: string) => ["modules", "cv4cdd", "results", logId] as const,
};

function url(path: string, logId: string): string {
  const q = new URLSearchParams({ log_id: logId });
  return `/api/v1/modules/cv4cdd${path}?${q}`;
}

export function useCv4cddResults(logId: string) {
  return useQuery<Cv4cddResults>({
    queryKey: KEYS.results(logId),
    queryFn: () => api<Cv4cddResults>(url("/results", logId)),
    enabled: Boolean(logId),
    staleTime: 5_000,
  });
}

/** The drift map. The route needs the bearer token, so an `<img src>` cannot fetch it. */
export function useCv4cddImage(logId: string) {
  return useQuery<Blob>({
    queryKey: ["modules", "cv4cdd", "image", logId],
    queryFn: async () => {
      const res = await rawFetch(url("/image", logId), { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return res.blob();
    },
    staleTime: Infinity,
  });
}
