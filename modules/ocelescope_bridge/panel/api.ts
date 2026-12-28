"use client";

import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import type { PluginRun, PluginViewData } from "@/components/module-panel/plugin-workspace";
import { api, apiUpload } from "@/lib/api";

/** The bridge's own module id; every plugin's module id starts with it. */
export const BRIDGE_ID = "ocelescope_bridge";

function url(moduleId: string, path: string, logId: string): string {
  return `/api/v1/modules/${moduleId}${path}?${new URLSearchParams({ log_id: logId })}`;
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
  /** The module that runs this plugin. */
  module_id: string;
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

export interface RunOutput {
  kind: "resource" | "ocel";
  label: string;
  schema_hash?: string;
  views: PluginViewData[];
  summary?: { events: number; objects: number };
  stored: boolean;
  size: number;
}

export interface RunSummary extends PluginRun {
  plugin_label: string;
  plugin_version: string;
  method: string;
  method_label: string;
  outputs: { kind: string; label: string; schema_hash?: string | null }[];
}

export interface RunDetail extends Omit<RunSummary, "outputs"> {
  /** Missing if the run failed before it reached the plugin. */
  config?: Record<string, unknown>;
  /** The earlier results it was given, by input name. */
  inputs?: Record<string, string[]>;
  outputs: RunOutput[];
}

// ---------------------------------------------------------------- queries

const keys = {
  status: (logId: string) => ["modules", BRIDGE_ID, "status", logId] as const,
  plugins: (logId: string) => ["modules", BRIDGE_ID, "plugins", logId] as const,
  plugin: (id: string, logId: string) => ["modules", id, "plugin", logId] as const,
  options: (id: string, logId: string) => ["modules", id, "ocel-options", logId] as const,
};

export function useStatus(logId: string) {
  return useQuery<Status>({ queryKey: keys.status(logId), queryFn: () => api(url(BRIDGE_ID, "/status", logId)) });
}

export function usePlugins(logId: string, enabled: boolean) {
  return useQuery<PluginsResponse>({
    queryKey: keys.plugins(logId),
    queryFn: () => api(url(BRIDGE_ID, "/plugins", logId)),
    enabled,
    staleTime: 60_000,
  });
}

/** The plugin a plugin module runs. */
export function usePlugin(moduleId: string, logId: string) {
  return useQuery<PluginInfo>({
    queryKey: keys.plugin(moduleId, logId),
    queryFn: () => api(url(moduleId, "/plugin", logId)),
    staleTime: 60_000,
  });
}

export function useOcelOptions(moduleId: string, logId: string, enabled: boolean) {
  return useQuery<OcelOptions>({
    queryKey: keys.options(moduleId, logId),
    queryFn: () => api(url(moduleId, "/ocel-options", logId)),
    enabled,
    staleTime: 5 * 60_000,
  });
}

export function useComputed(
  moduleId: string,
  logId: string,
  method: string,
  providers: string[],
  input: Record<string, unknown>,
  dependsOn: string[],
) {
  // Providers recompute only when a field they depend on changes, and only once it rests:
  // each request starts the plugin in a process of its own.
  const asked = JSON.stringify(pickDeep(input, dependsOn));
  const [depKey, setDepKey] = useState(asked);
  useEffect(() => {
    const id = setTimeout(() => setDepKey(asked), 400);
    return () => clearTimeout(id);
  }, [asked]);
  return useQuery<{ values: Record<string, string[]>; errors: Record<string, string> }>({
    queryKey: ["modules", moduleId, "computed", logId, method, providers, depKey],
    queryFn: () =>
      api(url(moduleId, "/computed", logId), {
        method: "POST",
        json: { method, providers, input },
      }),
    enabled: providers.length > 0,
    staleTime: 5 * 60_000,
  });
}

export function useSetup(logId: string) {
  return useMutation<{ job_id: string }, Error, void>({
    mutationFn: () => api(url(BRIDGE_ID, "/setup", logId), { method: "POST" }),
  });
}

/** Install (admins only): uploads a plugin .zip; the server rejects one that does not load. */
export function useInstallPlugin(logId: string) {
  const qc = useQueryClient();
  return useMutation<{ installed: string; plugins: { label: string; version: string }[] }, Error, File>({
    mutationFn: (file) => apiUpload(url(BRIDGE_ID, "/plugins", logId), file),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.status(logId) });
      void qc.invalidateQueries({ queryKey: keys.plugins(logId) });
    },
  });
}

export function useRemovePlugin(logId: string) {
  const qc = useQueryClient();
  return useMutation<unknown, Error, string>({
    mutationFn: (name) => api(url(BRIDGE_ID, `/plugins/${encodeURIComponent(name)}`, logId), { method: "DELETE" }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.status(logId) });
      void qc.invalidateQueries({ queryKey: keys.plugins(logId) });
    },
  });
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
