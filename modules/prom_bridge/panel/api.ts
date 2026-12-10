"use client";

import { useMemo } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, apiUpload, rawFetch } from "@/lib/api";

export const MODULE_ID = "prom_bridge";

export function url(path: string, logId: string): string {
  return `/api/v1/modules/${MODULE_ID}${path}?${new URLSearchParams({ log_id: logId })}`;
}

// ---------------------------------------------------------------- types

export type Setting =
  | { type: "enum"; options: string[]; default?: string; name?: string }
  | { type: "integer" | "number"; default?: number; name?: string }
  | { type: "boolean"; default?: boolean; name?: string }
  | { type: "string"; default?: string; name?: string }
  | { type: "object"; class: string; fields: Setting[]; name?: string };

export interface Param {
  name: string;
  java_type: string;
  role: "input" | "setting" | "object";
  kinds?: string[];
  type_label?: string;
  setting?: Setting;
}

export interface Variant {
  id: string;
  label: string;
  help?: string;
  params: Param[];
  returns: { name: string; java_type: string }[];
  needs_results: boolean;
}

export interface ProMPlugin {
  name: string;
  package?: string;
  adapter: boolean;
  help?: string;
  keywords?: string[];
  group: string;
  variants: Variant[];
}

export interface Health {
  status: "ok" | "unreachable" | "auth-failed";
  is_admin: boolean;
  /** Engine URL - administrators only. */
  url: string | null;
  detail?: string;
  plugins?: number;
  variants?: number;
  java?: string;
  /** Changes when the engine's plugin set changes (after a restart with new jars). */
  catalog_hash?: string;
}

/** Uploaded plugin jars (administrators only). */
export interface Extensions {
  files: { name: string; size: number; loaded: boolean }[];
  /** Moved aside after an engine start failed with them on the class path. */
  disabled: string[];
  restart_needed: boolean;
  supervised: boolean;
}

export interface GraphNodeView {
  id: string;
  label?: string | null;
  shape: "circle" | "triangle" | "rectangle" | "diamond" | "hexagon";
  color?: string | null;
  border_color?: string | null;
  width?: number | null;
  height?: number | null;
  label_pos?: "top" | "center" | "bottom";
  double_border?: boolean;
  tokens?: number | null;
}

export interface GraphEdgeView {
  id: string;
  source: string;
  target: string;
  label?: string | null;
  color?: string | null;
  dashed?: boolean;
  bold?: boolean;
  start_arrow?: string | null;
  end_arrow?: string | null;
}

export type View =
  | { type: "graph"; nodes: GraphNodeView[]; edges: GraphEdgeView[] }
  | {
      type: "table";
      caption?: string | null;
      columns: { id: string; label?: string | null; data_type: string; visible?: boolean }[];
      rows: Record<string, unknown>[];
    }
  | { type: "plotly"; figure: { data?: PlotlyTrace[]; layout?: Record<string, unknown> } }
  | { type: "svg"; svg: string }
  | { type: "dot"; dot: string; svg: string | null }
  | { type: "json"; text: string; truncated?: boolean }
  | { type: "error"; message: string };

export interface PlotlyTrace {
  type?: string;
  name?: string;
  x?: unknown[];
  y?: unknown[];
  labels?: unknown[];
  values?: unknown[];
  mode?: string;
  orientation?: "v" | "h";
  marker?: { color?: unknown };
}

export interface OutputSummary {
  label: string;
  kind: string;
  types: string[];
  java_type: string;
}

export interface RunSummary {
  id: string;
  variant: string;
  plugin_label: string;
  variant_label: string;
  created_at: number;
  status: "running" | "done" | "failed";
  error: string | null;
  outputs: OutputSummary[];
}

export interface RunOutput extends OutputSummary {
  view?: View | null;
  export_suffix?: string | null;
  stored: boolean;
  size?: number;
}

export interface RunDetail extends Omit<RunSummary, "outputs"> {
  outputs: RunOutput[];
  trace?: string | null;
  seconds?: number;
}

export type InputValue = { source: "log" } | { source: "result"; ref: string } | { source: "value"; value: unknown };

// ---------------------------------------------------------------- queries

const keys = {
  health: (logId: string) => ["modules", MODULE_ID, "health", logId] as const,
  plugins: (logId: string) => ["modules", MODULE_ID, "plugins", logId] as const,
  runs: (logId: string) => ["modules", MODULE_ID, "runs", logId] as const,
  run: (logId: string, id: string) => ["modules", MODULE_ID, "run", logId, id] as const,
  extensions: (logId: string) => ["modules", MODULE_ID, "extensions", logId] as const,
};

export function useHealth(logId: string) {
  return useQuery<Health>({
    queryKey: keys.health(logId),
    queryFn: () => api(url("/health", logId)),
    // Poll fast while the engine is down (it comes alive once booted), slowly while up (to notice it going away).
    refetchInterval: (q) => (q.state.data?.status === "ok" ? 30_000 : 5_000),
  });
}

export function usePlugins(logId: string, enabled: boolean, catalogHash?: string) {
  return useQuery<{ plugins: ProMPlugin[] }>({
    queryKey: [...keys.plugins(logId), catalogHash],
    placeholderData: (prev) => prev,
    queryFn: () => api(url("/plugins", logId)),
    enabled,
    staleTime: 5 * 60_000,
  });
}

export function useRuns(logId: string) {
  return useQuery<{ runs: RunSummary[] }>({ queryKey: keys.runs(logId), queryFn: () => api(url("/runs", logId)) });
}

export function useRun(logId: string, id: string | null) {
  return useQuery<RunDetail>({
    queryKey: keys.run(logId, id ?? ""),
    queryFn: () => api(url(`/runs/${id}`, logId)),
    enabled: Boolean(id),
  });
}

export function useStartRun(logId: string) {
  return useMutation<{ job_id: string }, Error, { variant: string; inputs: InputValue[] }>({
    mutationFn: (body) => api(url("/run", logId), { method: "POST", json: body }),
  });
}

export function useDeleteRun(logId: string) {
  const qc = useQueryClient();
  return useMutation<unknown, Error, string>({
    mutationFn: (id) => api(url(`/runs/${id}`, logId), { method: "DELETE" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.runs(logId) }),
  });
}

export function useExtensions(logId: string, enabled: boolean) {
  return useQuery<Extensions>({
    queryKey: keys.extensions(logId),
    queryFn: () => api(url("/extensions", logId)),
    enabled,
  });
}

export function useExtensionAction(logId: string) {
  const qc = useQueryClient();
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: keys.extensions(logId) });
    void qc.invalidateQueries({ queryKey: keys.health(logId) });
  };
  return {
    install: useMutation<Extensions & { installed: string[] }, Error, File>({
      mutationFn: (file) => apiUpload(url("/extensions", logId), file),
      onSuccess: refresh,
    }),
    remove: useMutation<Extensions, Error, string>({
      mutationFn: (name) => api(url(`/extensions/${encodeURIComponent(name)}`, logId), { method: "DELETE" }),
      onSuccess: refresh,
    }),
    restart: useMutation<unknown, Error, void>({
      mutationFn: () => api(url("/restart", logId), { method: "POST" }),
      // The engine exits half a second after answering; ask again once it is gone.
      onSuccess: () => setTimeout(refresh, 1_500),
    }),
  };
}

export function useInvalidate(logId: string) {
  const qc = useQueryClient();
  // Stable identity: job subscriptions depend on callbacks built from it.
  return useMemo(() => ({ runs: () => qc.invalidateQueries({ queryKey: keys.runs(logId) }) }), [qc, logId]);
}

export async function downloadOutput(logId: string, runId: string, index: number): Promise<void> {
  const res = await rawFetch(url(`/runs/${runId}/outputs/${index}/download`, logId));
  if (!res.ok) throw new Error(`Download failed (${res.status})`);
  const name = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") ?? "")?.[1] ?? "output";
  const href = URL.createObjectURL(await res.blob());
  const a = Object.assign(document.createElement("a"), { href, download: name });
  a.click();
  URL.revokeObjectURL(href);
}

/** Mirrors module.py `fits`: can an earlier output be passed as *param*? */
export function fits(param: Param, output: OutputSummary): boolean {
  if (param.role === "input" && param.kinds?.includes(output.kind)) return true;
  return output.types?.includes(param.java_type) ?? false;
}

/** FastAPI error detail as one readable line. */
export function errorText(e: unknown): string {
  const detail = (e as { detail?: unknown })?.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && "message" in detail) return String((detail as { message: unknown }).message);
  return e instanceof Error ? e.message : String(e);
}
