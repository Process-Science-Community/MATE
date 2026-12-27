"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";

export interface AnalyticsConfig {
  enabled: boolean;
  /** The account has not answered the tracking notice yet; nothing is recorded before. */
  notice_required: boolean;
  /** What the notice preselects (USER_TRACKING_ONBOARDING). */
  onboarding_mode: "on" | "off";
  /** An admin took this account out of tracking. */
  tracking_exempt: boolean;
  retention_days: number;
  max_retention_days: number;
  capture_clicks: boolean;
  capture_perf: boolean;
  capture_errors: boolean;
  /** That a field was changed, never what is in it. */
  capture_inputs: boolean;
  capture_keyboard: boolean;
  capture_pointer: boolean;
  anon_user_id_seed: string;
}

/** A change; what is left out stays as it is. */
export type AnalyticsConfigChange = Partial<
  Omit<
    AnalyticsConfig,
    "notice_required" | "onboarding_mode" | "tracking_exempt" | "max_retention_days" | "anon_user_id_seed"
  >
> & {
  /** Answers the notice together with `enabled`. */
  notice_acknowledged?: boolean;
};

export interface AnalyticsTypeCount {
  event_type: string;
  count: number;
}

export interface AnalyticsSummary {
  enabled: boolean;
  total_events: number;
  total_sessions: number;
  sessions_last_30d: number;
  oldest_event: string | null;
  newest_event: string | null;
  by_type: AnalyticsTypeCount[];
}

export interface WipeResponse {
  deleted_events: number;
  deleted_sessions: number;
  new_anon_user_id_seed: string;
}

const KEYS = {
  config: ["analytics", "config"] as const,
  summary: ["analytics", "summary"] as const,
};

export function useAnalyticsConfig({ enabled = true }: { enabled?: boolean } = {}) {
  return useQuery<AnalyticsConfig>({
    queryKey: KEYS.config,
    queryFn: () => api<AnalyticsConfig>("/api/v1/usage/config"),
    staleTime: 30_000,
    enabled,
  });
}

export function useUpdateAnalyticsConfig() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (change: AnalyticsConfigChange) =>
      api<AnalyticsConfig>("/api/v1/usage/config", { method: "PUT", json: change }),
    // Optimistic, so switching off stops the recording in this browser at once
    // (`AnalyticsProvider` follows this query). Switching on waits for the server, and an
    // answer to the notice too: the dialog must not close before the choice is stored.
    onMutate: async (change) => {
      await qc.cancelQueries({ queryKey: KEYS.config });
      const prev = qc.getQueryData<AnalyticsConfig>(KEYS.config);
      const { notice_acknowledged: _answer, enabled, ...rest } = change;
      if (prev) {
        qc.setQueryData<AnalyticsConfig>(KEYS.config, {
          ...prev,
          ...rest,
          enabled: enabled === false ? false : prev.enabled,
        });
      }
      return { prev };
    },
    onError: (_err, change, ctx) => {
      // A failed opt-out keeps this browser silent all the same.
      if (ctx?.prev && change.enabled !== false) qc.setQueryData(KEYS.config, ctx.prev);
    },
    onSuccess: (data) => qc.setQueryData(KEYS.config, data),
    onSettled: () => qc.invalidateQueries({ queryKey: KEYS.summary }),
  });
}

export function useAnalyticsSummary() {
  return useQuery<AnalyticsSummary>({
    queryKey: KEYS.summary,
    queryFn: () => api<AnalyticsSummary>("/api/v1/usage/summary"),
    staleTime: 5_000,
  });
}

export function useWipeAnalytics() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api<WipeResponse>("/api/v1/usage/sync", { method: "DELETE" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: KEYS.summary });
      qc.invalidateQueries({ queryKey: KEYS.config });
    },
  });
}
