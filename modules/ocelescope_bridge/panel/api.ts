"use client";

import { useMemo } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, apiUpload, rawFetch } from "@/lib/api";

export const MODULE_ID = "ocelescope_bridge";

export function url(path: string, logId: string): string {
  return `/api/v1/modules/${MODULE_ID}${path}?${new URLSearchParams({ log_id: logId })}`;
}

// ---------------------------------------------------------------- types

export interface PluginIO {
  name: string;
  label: string;
  description: string | null;
  is_optional: boolean;
  is_list: boolean;
  type: "ocel" | "resource";
  schema_hashes?: string[];
  resource_label?: string;
}

export interface JsonSchema {
  type?: string | string[];
  title?: string;
  description?: string;
  default?: unknown;
  enum?: unknown[];
  const?: unknown;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  items?: JsonSchema;
  anyOf?: JsonSchema[];
  oneOf?: JsonSchema[];
  allOf?: JsonSchema[];
  $ref?: string;
  $defs?: Record<string, JsonSchema>;
  minimum?: number;
  maximum?: number;
  exclusiveMinimum?: number;
  exclusiveMaximum?: number;
  discriminator?: { propertyName: string };
  "x-ui-meta"?: UiMeta;
}

export type UiMeta =
  | {
      type: "ocel";
      field_type: OcelFieldType;
      ocel_id: string;
      default_frequency?: number | null;
    }
  | { type: "slider"; min: number; max: number; step?: number; marks?: number[] }
  | { type: "code"; language: string }
  | { type: "computed_select"; provider: string; dependsOn: string[] };

export type OcelFieldType =
  | "object_type"
  | "event_type"
  | "event_id"
  | "object_id"
  | "event_attribute"
  | "object_attribute"
  | "time_frame"
  | "e2o_qualifier"
  | "o2o_qualifier";

export interface PluginMethod {
  name: string;
  label: string;
  description: string | null;
  inputs: PluginIO[];
  outputs: PluginIO[];
  configuration_schema: JsonSchema | null;
  providers: string[];
}

export interface PluginInfo {
  id: string;
  name: string;
  version: string;
  label: string;
  description: string | null;
  methods: PluginMethod[];
}

export interface PluginsResponse {
  plugins: PluginInfo[];
  errors: { id: string; error: string }[];
}

export interface Status {
  runtime_ready: boolean;
  is_admin: boolean;
  /** Server path of the plugin folder - administrators only. */
  plugin_dir: string | null;
  installed: string[];
}

export interface OcelOption {
  value: string;
  share: number;
}

export type OcelOptions = Record<Exclude<OcelFieldType, "time_frame" | "event_id" | "object_id">, OcelOption[]> & {
  time_range: [string, string] | null;
};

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

export interface RunOutput {
  kind: "resource" | "ocel";
  label: string;
  schema_hash?: string;
  views: View[];
  summary?: { events: number; objects: number };
  stored: boolean;
  size: number;
}

export interface RunSummary {
  id: string;
  plugin_id: string;
  plugin_label: string;
  plugin_version: string;
  method: string;
  method_label: string;
  created_at: number;
  status: "running" | "done" | "failed";
  error: string | null;
  outputs: { kind: string; label: string; schema_hash?: string | null }[];
}

export interface RunDetail extends RunSummary {
  config: Record<string, unknown>;
  outputs: RunOutput[] & RunSummary["outputs"];
  trace?: string | null;
}

// ---------------------------------------------------------------- queries

const keys = {
  status: (logId: string) => ["modules", MODULE_ID, "status", logId] as const,
  plugins: (logId: string) => ["modules", MODULE_ID, "plugins", logId] as const,
  options: (logId: string) => ["modules", MODULE_ID, "ocel-options", logId] as const,
  runs: (logId: string) => ["modules", MODULE_ID, "runs", logId] as const,
  run: (logId: string, id: string) => ["modules", MODULE_ID, "run", logId, id] as const,
};

export function useStatus(logId: string) {
  return useQuery<Status>({ queryKey: keys.status(logId), queryFn: () => api(url("/status", logId)) });
}

export function usePlugins(logId: string, enabled: boolean) {
  return useQuery<PluginsResponse>({
    queryKey: keys.plugins(logId),
    queryFn: () => api(url("/plugins", logId)),
    enabled,
    staleTime: 60_000,
  });
}

export function useOcelOptions(logId: string, enabled: boolean) {
  return useQuery<OcelOptions>({
    queryKey: keys.options(logId),
    queryFn: () => api(url("/ocel-options", logId)),
    enabled,
    staleTime: 5 * 60_000,
  });
}

export function useComputed(
  logId: string,
  pluginId: string,
  method: string,
  providers: string[],
  input: Record<string, unknown>,
  dependsOn: string[],
) {
  // Providers recompute only when a field they depend on changes, not on every edit.
  const depKey = JSON.stringify(pickDeep(input, dependsOn));
  return useQuery<{ values: Record<string, string[]>; errors: Record<string, string> }>({
    queryKey: ["modules", MODULE_ID, "computed", logId, pluginId, method, providers, depKey],
    queryFn: () =>
      api(url("/computed", logId), {
        method: "POST",
        json: { plugin_id: pluginId, method, providers, input },
      }),
    enabled: providers.length > 0,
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
  return useMutation<
    { job_id: string },
    Error,
    { plugin_id: string; method: string; config: Record<string, unknown>; resources: Record<string, string[]> }
  >({
    mutationFn: (body) => api(url("/run", logId), { method: "POST", json: body }),
  });
}

export function useSetup(logId: string) {
  return useMutation<{ job_id: string }, Error, void>({
    mutationFn: () => api(url("/setup", logId), { method: "POST" }),
  });
}

/** Install (admins only): uploads a plugin .zip; the server rejects one that does not load. */
export function useInstallPlugin(logId: string) {
  const qc = useQueryClient();
  return useMutation<{ installed: string; plugins: { label: string; version: string }[] }, Error, File>({
    mutationFn: (file) => apiUpload(url("/plugins", logId), file),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.status(logId) });
      void qc.invalidateQueries({ queryKey: keys.plugins(logId) });
    },
  });
}

export function useRemovePlugin(logId: string) {
  const qc = useQueryClient();
  return useMutation<unknown, Error, string>({
    mutationFn: (name) => api(url(`/plugins/${encodeURIComponent(name)}`, logId), { method: "DELETE" }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.status(logId) });
      void qc.invalidateQueries({ queryKey: keys.plugins(logId) });
    },
  });
}

export function useDeleteRun(logId: string) {
  const qc = useQueryClient();
  return useMutation<unknown, Error, string>({
    mutationFn: (id) => api(url(`/runs/${id}`, logId), { method: "DELETE" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.runs(logId) }),
  });
}

export function useInvalidate(logId: string) {
  const qc = useQueryClient();
  // Stable identity: job subscriptions depend on callbacks built from it.
  return useMemo(
    () => ({
      status: () => qc.invalidateQueries({ queryKey: keys.status(logId) }),
      plugins: () => qc.invalidateQueries({ queryKey: keys.plugins(logId) }),
      runs: () => qc.invalidateQueries({ queryKey: keys.runs(logId) }),
    }),
    [qc, logId],
  );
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

/** The values of *names* anywhere in a nested config object. */
function pickDeep(value: unknown, names: string[], out: Record<string, unknown> = {}, path = ""): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return out;
  for (const [k, v] of Object.entries(value)) {
    const p = path ? `${path}.${k}` : k;
    if (names.includes(k)) out[p] = v;
    pickDeep(v, names, out, p);
  }
  return out;
}

/** FastAPI error detail as one readable line. */
export function errorText(e: unknown): string {
  const detail = (e as { detail?: unknown })?.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && "message" in detail) return String((detail as { message: unknown }).message);
  return e instanceof Error ? e.message : String(e);
}
