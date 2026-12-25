/**
 * Pure, server-safe query keys + prefetch path builders.
 *
 * This module has NO `"use client"` directive and imports NO `api` / `auth` /
 * `next/headers` — so it can be shared by both the client query hooks
 * (`lib/queries.ts`, `lib/dashboard-queries.ts`) and the server-side prefetch
 * layer (`lib/prefetch.ts`). Importing the keys directly from a `"use client"`
 * module into a Server Component would turn them into client references that
 * throw when called on the server, hence this split.
 *
 * Keys live here so the SSR prefetch and the client hook share ONE source of
 * truth — a mismatch would silently break hydration (the client would refetch).
 */

import type { DatasetListParams, FilterEntry } from "@/lib/api-types";

export interface OcelListParams {
  offset?: number;
  limit?: number;
  object_type?: string;
  activity?: string;
  q?: string;
}

export interface EventsListParams {
  offset?: number;
  limit?: number;
  sort?: string;
  filter?: FilterEntry[];
  q?: string;
  missing_only?: boolean;
  case_id?: string;
}

export interface VariantsListParams {
  offset?: number;
  limit?: number;
  sort?: string;
  activity_contains?: string;
  min_case_count?: number;
}

export const queryKeys = {
  folders: () => ["folders"] as const,
  eventLogs: () => ["event-logs"] as const,
  eventLog: (id: string) => ["event-logs", id] as const,
  events: (logId: string, params: EventsListParams) =>
    ["event-logs", logId, "events", params] as const,
  variants: (logId: string, params: VariantsListParams) =>
    ["event-logs", logId, "variants", params] as const,
  variant: (logId: string, variantId: string) =>
    ["event-logs", logId, "variants", variantId] as const,
  variantCases: (logId: string, variantId: string, offset: number, limit: number) =>
    ["event-logs", logId, "variants", variantId, "cases", offset, limit] as const,
  dataQuality: (logId: string) => ["event-logs", logId, "data-quality"] as const,
  activities: (logId: string) => ["event-logs", logId, "activities"] as const,
  // Nested under the `activities` prefix so existing invalidations cover them.
  activityDetail: (logId: string, name: string) =>
    ["event-logs", logId, "activities", "detail", name] as const,
  activityCases: (logId: string, name: string, offset: number, limit: number) =>
    ["event-logs", logId, "activities", "detail", name, "cases", offset, limit] as const,
  ocelOverview: (logId: string) => ["event-logs", logId, "ocel", "overview"] as const,
  ocelObjectTypes: (logId: string) => ["event-logs", logId, "ocel", "object-types"] as const,
  ocelObjects: (logId: string, params: OcelListParams) =>
    ["event-logs", logId, "ocel", "objects", params] as const,
  ocelEvents: (logId: string, params: OcelListParams) =>
    ["event-logs", logId, "ocel", "events", params] as const,
  ocelRelationships: (logId: string, params: OcelListParams) =>
    ["event-logs", logId, "ocel", "relationships", params] as const,
  columnValues: (logId: string, field: string, q: string) =>
    ["event-logs", logId, "column-values", field, q] as const,
  edits: (logId: string, offset: number, limit: number) =>
    ["event-logs", logId, "edits", offset, limit] as const,
  modules: (logId?: string | null) => ["modules", logId ?? null] as const,
  moduleManifest: (id: string) => ["modules", id, "manifest"] as const,
  moduleGuide: (id: string) => ["modules", id, "guide"] as const,
  moduleConfig: (id: string) => ["modules", id, "config"] as const,
  moduleDatasetConfig: (id: string, logId: string) =>
    ["modules", id, "datasets", logId, "config"] as const,
  moduleModels: (id: string) => ["modules", id, "models"] as const,
  // Per-log module compute state. Deliberately a top-level key: `["event-logs"]`
  // is invalidated on every `job.completed`, which would refetch this for nothing.
  moduleRuns: (logId: string) => ["module-runs", logId] as const,
  moduleRunGate: (logId: string, moduleId: string) =>
    ["module-runs", logId, "gate", moduleId] as const,
  jobs: (params?: Record<string, string>) => ["jobs", params ?? {}] as const,
  // Dataset hub. Everything under ["hub", "datasets"] is invalidated together
  // after a publish / edit / takedown.
  hubStatus: () => ["hub", "status"] as const,
  hubLicenses: () => ["hub", "licenses"] as const,
  publishCandidates: (logId: string) => ["hub", "publish-candidates", logId] as const,
  datasetsAll: () => ["hub", "datasets"] as const,
  datasets: (p: DatasetListParams) => ["hub", "datasets", "list", p] as const,
  dataset: (ns: string, name: string) => ["hub", "datasets", "detail", ns, name] as const,
  job: (id: string) => ["jobs", id] as const,
};

export const dashboardKeys = {
  all: () => ["dashboards"] as const,
  detail: (id: string) => ["dashboards", id] as const,
  cards: () => ["dashboard-cards"] as const,
};

// ── Prefetch path builders ───────────────────────────────────────────────────
// One source of truth for the URLs the client hooks fetch, so `lib/prefetch.ts`
// (server, `apiServer`) and the hooks (browser, `api`) build the identical path.

export function eventLogsListPath(params: { q?: string; status?: string } = {}): string {
  const qs = new URLSearchParams();
  if (params.q) qs.set("q", params.q);
  if (params.status) qs.set("status", params.status);
  return `/api/v1/event-logs${qs.toString() ? `?${qs}` : ""}`;
}

export function eventLogPath(id: string): string {
  return `/api/v1/event-logs/${id}`;
}

export function datasetsListPath(p: DatasetListParams = {}): string {
  const qs = new URLSearchParams();
  if (p.q) qs.set("q", p.q);
  if (p.license) qs.set("license", p.license);
  if (p.namespace) qs.set("namespace", p.namespace);
  if (p.sort) qs.set("sort", p.sort);
  if (p.limit !== undefined) qs.set("limit", String(p.limit));
  if (p.offset !== undefined) qs.set("offset", String(p.offset));
  return `/api/v1/hub/datasets${qs.toString() ? `?${qs}` : ""}`;
}

export function datasetPath(ns: string, name: string): string {
  return `/api/v1/hub/datasets/${encodeURIComponent(ns)}/${encodeURIComponent(name)}`;
}

export function dashboardsListPath(): string {
  return "/api/v1/dashboards";
}

export function dashboardPath(id: string): string {
  return `/api/v1/dashboards/${id}`;
}

export function modulesListPath(logId?: string | null): string {
  const qs = logId ? `?log_id=${encodeURIComponent(logId)}` : "";
  return `/api/v1/modules${qs}`;
}

export function moduleManifestPath(id: string): string {
  return `/api/v1/modules/${id}/manifest`;
}

export function moduleGuidePath(id: string): string {
  return `/api/v1/modules/${encodeURIComponent(id)}/guide`;
}

export function moduleConfigPath(id: string): string {
  return `/api/v1/modules/${id}/config`;
}

// ── Process-detail tab defaults + list paths ─────────────────────────────────
// Shared by the tab components AND `prefetchProcessTabs` (client-prefetch.ts):
// both sides must build the SAME params object – and therefore the same query
// key – or the prefetch warms a cache entry nobody reads. TanStack drops
// `undefined` members when hashing keys, so a prefetch that omits an optional
// param matches a tab that passes it explicitly as `undefined`.

export const PROCESS_PAGE_SIZE = 50;
export const DEFAULT_VARIANTS_SORT = "case_count:desc";
export const OCEL_PAGE_SIZE = 100;

export function eventsPath(logId: string, params: EventsListParams): string {
  const qs = new URLSearchParams();
  if (params.offset !== undefined) qs.set("offset", String(params.offset));
  if (params.limit !== undefined) qs.set("limit", String(params.limit));
  if (params.sort) qs.set("sort", params.sort);
  if (params.filter && params.filter.length > 0) qs.set("filter", JSON.stringify(params.filter));
  if (params.q) qs.set("q", params.q);
  if (params.missing_only) qs.set("missing_only", "true");
  if (params.case_id) qs.set("case_id", params.case_id);
  return `/api/v1/event-logs/${logId}/events${qs.toString() ? `?${qs}` : ""}`;
}

export function variantsPath(logId: string, params: VariantsListParams): string {
  const qs = new URLSearchParams();
  if (params.offset !== undefined) qs.set("offset", String(params.offset));
  if (params.limit !== undefined) qs.set("limit", String(params.limit));
  if (params.sort) qs.set("sort", params.sort);
  if (params.activity_contains) qs.set("activity_contains", params.activity_contains);
  if (params.min_case_count !== undefined) qs.set("min_case_count", String(params.min_case_count));
  return `/api/v1/event-logs/${logId}/variants${qs.toString() ? `?${qs}` : ""}`;
}

export function ocelListPath(logId: string, kind: string, params: OcelListParams): string {
  const qs = new URLSearchParams();
  if (params.offset !== undefined) qs.set("offset", String(params.offset));
  if (params.limit !== undefined) qs.set("limit", String(params.limit));
  if (params.object_type) qs.set("object_type", params.object_type);
  if (params.activity) qs.set("activity", params.activity);
  if (params.q) qs.set("q", params.q);
  return `/api/v1/event-logs/${logId}/ocel/${kind}${qs.toString() ? `?${qs}` : ""}`;
}
