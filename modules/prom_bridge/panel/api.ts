"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import type { PluginRun, PluginViewData } from "@/components/module-panel/plugin-workspace";
import { api, apiUpload } from "@/lib/api";

export const MODULE_ID = "prom_bridge";

function url(path: string, logId: string): string {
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

export interface OutputSummary {
  label: string;
  kind: string;
  types: string[];
  java_type: string;
}

export interface RunSummary extends PluginRun {
  variant: string;
  plugin_label: string;
  variant_label: string;
  outputs: OutputSummary[];
}

export interface RunOutput extends OutputSummary {
  view?: PluginViewData | null;
  export_suffix?: string | null;
  stored: boolean;
}

export interface RunDetail extends Omit<RunSummary, "outputs"> {
  inputs?: InputValue[];
  outputs: RunOutput[];
}

export type InputValue = { source: "log" } | { source: "result"; ref: string } | { source: "value"; value: unknown };

// ---------------------------------------------------------------- queries

const keys = {
  health: (logId: string) => ["modules", MODULE_ID, "health", logId] as const,
  plugins: (logId: string) => ["modules", MODULE_ID, "plugins", logId] as const,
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

/** Mirrors module.py `fits`: can an earlier output be passed as *param*? */
export function fits(param: Param, output: OutputSummary): boolean {
  if (param.role === "input" && param.kinds?.includes(output.kind)) return true;
  return output.types?.includes(param.java_type) ?? false;
}
