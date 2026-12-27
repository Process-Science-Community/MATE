"use client";

import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, apiUpload } from "@/lib/api";
import {
  queryKeys,
  eventLogsListPath,
  eventsPath,
  moduleGuidePath,
  modulesListPath,
  ocelListPath,
  variantsPath,
  type OcelListParams,
  type EventsListParams,
  type VariantsListParams,
} from "@/lib/query-keys";
import type {
  ActiveFilterResult,
  ActivitiesPage,
  ActivityCasesPage,
  ActivityDetail,
  BulkFillBody,
  BulkFillResult,
  CellPatch,
  CellPatchResult,
  ColumnValuesPage,
  DataQuality,
  EventEditsPage,
  EventLogCreateResponse,
  EventLogDetail,
  EventLogSummary,
  EventLogUpdatePayload,
  EventsPage,
  FilterEntry,
  FolderSummary,
  JobDetail,
  LogProbeResponse,
  CatalogModule,
  ModuleSummary,
  OcelEventsPage,
  OcelObjectsPage,
  OcelObjectTypeEntry,
  OcelOverview,
  OcelRelationsPage,
  RemapColumnRoles,
  ReorderItem,
  StageResponse,
  VariantCasesPage,
  VariantDetail,
  VariantsPage,
} from "@/lib/api-types";

// `queryKeys`, the list-param types, and prefetch path builders live in the
// pure, server-safe `lib/query-keys.ts` so `lib/prefetch.ts` (RSC) can share
// them without importing this `"use client"` module. Re-exported here for the
// existing `@/lib/queries` importers (jobs-provider, watched-queries, tabs).
export { queryKeys };
export type { OcelListParams, EventsListParams, VariantsListParams };

/** Matches only event-log *list* caches (key `["event-logs", params]`), never
 *  detail or sub-resource keys – so optimistic list edits don't touch them. */
function isEventLogListKey(queryKey: readonly unknown[]): boolean {
  return (
    queryKey[0] === "event-logs" &&
    queryKey.length === 2 &&
    typeof queryKey[1] === "object"
  );
}

export function useEventLogs(params: { q?: string; status?: string } = {}) {
  return useQuery({
    queryKey: [...queryKeys.eventLogs(), params],
    queryFn: () => api<EventLogSummary[]>(eventLogsListPath(params)),
    // Keep the current rows on screen while a search/status change refetches,
    // so the table never blanks back to a skeleton mid-typing.
    placeholderData: (prev) => prev,
  });
}

export function useEventLog(id: string | null) {
  return useQuery({
    queryKey: id ? queryKeys.eventLog(id) : ["event-logs", "noop"],
    queryFn: () => api<EventLogDetail>(`/api/v1/event-logs/${id}`),
    enabled: !!id,
    refetchInterval: (q) => {
      const data = q.state.data as EventLogDetail | undefined;
      if (!data) return false;
      // Poll through the transient states: `importing` (parsing) resolves to
      // `ready`/`failed`. (`processing` - the retired "modules precomputing" gate -
      // is never written any more; it is only polled for rows an old build left.)
      // The poll is only a safety net – the SSE bus (jobs-provider.tsx) already
      // invalidates the ["event-logs"] prefix on log.ready / job.completed, so
      // a relaxed cadence costs nothing when the stream is healthy.
      return data.status === "importing" || data.status === "processing" ? 2500 : false;
    },
  });
}

// ── Object-centric (OCEL) hooks ──────────────────────────────────────────────

export function useOcelOverview(logId: string | null, enabled = true) {
  return useQuery({
    queryKey: logId ? queryKeys.ocelOverview(logId) : ["event-logs", "noop"],
    queryFn: () => api<OcelOverview>(`/api/v1/event-logs/${logId}/ocel/overview`),
    enabled: !!logId && enabled,
  });
}

export function useOcelObjectTypes(logId: string | null, enabled = true) {
  return useQuery({
    queryKey: logId ? queryKeys.ocelObjectTypes(logId) : ["event-logs", "noop"],
    queryFn: () => api<OcelObjectTypeEntry[]>(`/api/v1/event-logs/${logId}/ocel/object-types`),
    enabled: !!logId && enabled,
  });
}

export function useOcelObjects(logId: string, params: OcelListParams = {}) {
  return useQuery({
    queryKey: queryKeys.ocelObjects(logId, params),
    queryFn: () => api<OcelObjectsPage>(ocelListPath(logId, "objects", params)),
  });
}

export function useOcelEvents(logId: string, params: OcelListParams = {}) {
  return useQuery({
    queryKey: queryKeys.ocelEvents(logId, params),
    queryFn: () => api<OcelEventsPage>(ocelListPath(logId, "events", params)),
  });
}

export function useOcelRelationships(logId: string, params: OcelListParams = {}) {
  return useQuery({
    queryKey: queryKeys.ocelRelationships(logId, params),
    queryFn: () => api<OcelRelationsPage>(ocelListPath(logId, "relationships", params)),
  });
}

export function useModules(logId?: string | null) {
  return useQuery({
    queryKey: queryKeys.modules(logId),
    queryFn: () => api<ModuleSummary[]>(modulesListPath(logId)),
  });
}

/**
 * Resolve a module id to its display name, for surfaces that only carry ids
 * (the precompute checklist, job payloads). Shares the `useModules(null)` cache
 * with the module grid and `/modules`, so it's normally a cache hit.
 *
 * The fallback is the **raw id, verbatim** - never prettified. The jobs drawer's
 * filter box matches on ids, and a module the user has since uninstalled showing
 * its id is the correct diagnostic.
 */
export function useModuleNames(): (moduleId: string) => string {
  const { data } = useModules(null);
  return useMemo(() => {
    const byId = new Map((data ?? []).map((m) => [m.id, m.name]));
    return (moduleId: string) => byId.get(moduleId) ?? moduleId;
  }, [data]);
}

/** Upload a file to the staging area and get its columns back.
 *
 * This is the import wizard's *only* upload: the file goes up once, the server
 * samples it, and `useImportEventLog` later confirms it by token. Exposes
 * `progress` (0–100) for the upload-bytes phase via XHR; it holds at 100 while
 * the server sniffs + probes the staged file, then resets to `null` on settle.
 *
 * An archive holding several logs comes back as `kind: "archive"` instead – a
 * member list to pick from with `useExtractArchiveMember`. */
export function useStageUpload() {
  const [progress, setProgress] = useState<number | null>(null);
  const mutation = useMutation({
    mutationFn: (file: File) =>
      apiUpload<StageResponse>("/api/v1/event-logs/stage", file, {
        onProgress: (pct) => setProgress(Math.round(pct)),
      }),
    onMutate: () => setProgress(0),
    onSettled: () => setProgress(null),
  });
  return Object.assign(mutation, { progress });
}

/** Unpack one member of a staged archive into a staged upload of its own and
 * get its columns back – confirmed later like any single file. */
export function useExtractArchiveMember() {
  return useMutation({
    mutationFn: (input: { stagingToken: string; member: string }) =>
      api<LogProbeResponse>(
        `/api/v1/event-logs/stage/${encodeURIComponent(input.stagingToken)}/extract`,
        { method: "POST", json: { member: input.member } },
      ),
  });
}

/** Drop staged bytes the wizard won't import. Best-effort: anything missed is
 * reclaimed by the server's staging TTL anyway. */
export function useDiscardStaged() {
  return useMutation({
    mutationFn: (stagingToken: string) =>
      api<void>(`/api/v1/event-logs/stage/${encodeURIComponent(stagingToken)}`, {
        method: "DELETE",
      }),
  });
}

export function useImportEventLog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (input: {
      /** Raw upload. Mutually exclusive with `stagingToken`. */
      file?: File;
      /** Token from `useStageUpload` – the bytes are already on the server. */
      stagingToken?: string;
      name?: string;
      csvMapping?: unknown;
      xmlMapping?: unknown;
      jsonMapping?: unknown;
      /** Confirmed role → source column mapping; wins over the server's guess. */
      columnRoles?: Record<string, string>;
      folderId?: string | null;
    }) => {
      const fd = new FormData();
      if (input.file) fd.append("file", input.file);
      if (input.stagingToken) fd.append("staging_token", input.stagingToken);
      if (input.name) fd.append("name", input.name);
      if (input.csvMapping) fd.append("csv_mapping", JSON.stringify(input.csvMapping));
      if (input.xmlMapping) fd.append("xml_mapping", JSON.stringify(input.xmlMapping));
      if (input.jsonMapping) fd.append("json_mapping", JSON.stringify(input.jsonMapping));
      if (input.columnRoles) fd.append("column_roles", JSON.stringify(input.columnRoles));
      if (input.folderId) fd.append("folder_id", input.folderId);
      return api<EventLogCreateResponse>("/api/v1/event-logs", { method: "POST", body: fd });
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
    },
  });
}

export interface XmlProbeField {
  name: string;
  coverage: number;
  samples: string[];
}

export interface XmlProbeResponse {
  // "ocel": object-centric – auto-routed server-side, skip the wizard.
  format_hint: "generic" | "xes" | "ocel";
  event_element: string | null;
  events_sampled: number;
  fields: XmlProbeField[];
  auto_mapping: {
    event_element: string;
    case_id: string;
    activity: string;
    timestamp: string;
    end_timestamp?: string | null;
    resource?: string | null;
    cost?: string | null;
    timestamp_format?: string | null;
    extra?: Record<string, string>;
  } | null;
}

export function useProbeXml() {
  return useMutation({
    mutationFn: async (file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return api<XmlProbeResponse>("/api/v1/event-logs/probe-xml", {
        method: "POST",
        body: fd,
      });
    },
  });
}

export interface JsonProbeResponse {
  format_hint: "generic" | "ocel";
  event_path: string | null;
  events_sampled: number;
  fields: XmlProbeField[];
  auto_mapping: {
    event_path?: string | null;
    case_id: string;
    activity: string;
    timestamp: string;
    end_timestamp?: string | null;
    resource?: string | null;
    cost?: string | null;
    timestamp_format?: string | null;
    extra?: Record<string, string>;
  } | null;
}

export function useProbeJson() {
  return useMutation({
    mutationFn: async (file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return api<JsonProbeResponse>("/api/v1/event-logs/probe-json", {
        method: "POST",
        body: fd,
      });
    },
  });
}

export function useDeleteEventLog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api<void>(`/api/v1/event-logs/${id}`, { method: "DELETE" }),
    // Optimistic: drop the row from every list cache immediately, roll back on
    // error, reconcile with the server on settle.
    onMutate: async (id) => {
      await qc.cancelQueries({ predicate: (q) => isEventLogListKey(q.queryKey) });
      const prev = qc.getQueriesData<EventLogSummary[]>({
        predicate: (q) => isEventLogListKey(q.queryKey),
      });
      qc.setQueriesData<EventLogSummary[]>(
        { predicate: (q) => isEventLogListKey(q.queryKey) },
        (old) => (Array.isArray(old) ? old.filter((l) => l.id !== id) : old),
      );
      return { prev };
    },
    onError: (_e, _id, ctx) => {
      ctx?.prev?.forEach(([key, data]) => qc.setQueryData(key, data));
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
    },
  });
}

export function useDuplicateEventLog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api<EventLogDetail>(`/api/v1/event-logs/${id}/duplicate`, { method: "POST" }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
    },
  });
}

// ── Folders ──────────────────────────────────────────────────────────────────

export function useFolders() {
  return useQuery({
    queryKey: queryKeys.folders(),
    queryFn: () => api<FolderSummary[]>("/api/v1/folders"),
  });
}

export function useCreateFolder() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { name: string; parent_id?: string | null }) =>
      api<FolderSummary>("/api/v1/folders", {
        method: "POST",
        json: { name: input.name, parent_id: input.parent_id ?? null },
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.folders() });
    },
  });
}

export function useRenameFolder() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; name: string }) =>
      api<FolderSummary>(`/api/v1/folders/${input.id}`, {
        method: "PATCH",
        json: { name: input.name },
      }),
    onMutate: async ({ id, name }) => {
      await qc.cancelQueries({ queryKey: queryKeys.folders() });
      const prev = qc.getQueryData<FolderSummary[]>(queryKeys.folders());
      qc.setQueryData<FolderSummary[]>(queryKeys.folders(), (old) =>
        old?.map((f) => (f.id === id ? { ...f, name } : f)),
      );
      return { prev };
    },
    onError: (_e, _vars, ctx) => {
      if (ctx) qc.setQueryData(queryKeys.folders(), ctx.prev);
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.folders() });
    },
  });
}

export function useDeleteFolder() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api<void>(`/api/v1/folders/${id}`, { method: "DELETE" }),
    onMutate: async (id) => {
      await qc.cancelQueries({ queryKey: queryKeys.folders() });
      const prev = qc.getQueryData<FolderSummary[]>(queryKeys.folders());
      qc.setQueryData<FolderSummary[]>(queryKeys.folders(), (old) =>
        old?.filter((f) => f.id !== id),
      );
      return { prev };
    },
    onError: (_e, _id, ctx) => {
      if (ctx) qc.setQueryData(queryKeys.folders(), ctx.prev);
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.folders() });
      // Folder delete promotes children to root, so log placement changes.
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
    },
  });
}

export function useReorderTree() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (items: ReorderItem[]) =>
      api<void>("/api/v1/folders/reorder", {
        method: "POST",
        json: { items },
      }),
    // Optimistic: write the new parent/position into the folder + log list
    // caches immediately so a dropped row lands in its slot on mouse-up
    // instead of snapping back until the server round-trip settles.
    onMutate: async (items) => {
      await Promise.all([
        qc.cancelQueries({ queryKey: queryKeys.folders() }),
        qc.cancelQueries({ predicate: (q) => isEventLogListKey(q.queryKey) }),
      ]);
      const prevFolders = qc.getQueryData<FolderSummary[]>(queryKeys.folders());
      const prevLogs = qc.getQueriesData<EventLogSummary[]>({
        predicate: (q) => isEventLogListKey(q.queryKey),
      });
      const folderMoves = new Map<string, ReorderItem>();
      const logMoves = new Map<string, ReorderItem>();
      for (const item of items) {
        (item.kind === "folder" ? folderMoves : logMoves).set(item.id, item);
      }
      if (folderMoves.size > 0) {
        qc.setQueryData<FolderSummary[]>(queryKeys.folders(), (old) =>
          old?.map((f) => {
            const m = folderMoves.get(f.id);
            return m ? { ...f, parent_id: m.parent_id, position: m.position } : f;
          }),
        );
      }
      if (logMoves.size > 0) {
        qc.setQueriesData<EventLogSummary[]>(
          { predicate: (q) => isEventLogListKey(q.queryKey) },
          (old) =>
            Array.isArray(old)
              ? old.map((l) => {
                  const m = logMoves.get(l.id);
                  return m ? { ...l, folder_id: m.parent_id, position: m.position } : l;
                })
              : old,
        );
      }
      return { prevFolders, prevLogs };
    },
    onError: (_e, _items, ctx) => {
      if (!ctx) return;
      qc.setQueryData(queryKeys.folders(), ctx.prevFolders);
      ctx.prevLogs.forEach(([key, data]) => qc.setQueryData(key, data));
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.folders() });
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
    },
  });
}

export function useRenameEventLog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; name: string }) =>
      api<EventLogDetail>(`/api/v1/event-logs/${input.id}`, {
        method: "PATCH",
        json: { name: input.name },
      }),
    // Optimistic: reflect the new name in every list + the detail right away.
    onMutate: async ({ id, name }) => {
      await qc.cancelQueries({ predicate: (q) => isEventLogListKey(q.queryKey) });
      await qc.cancelQueries({ queryKey: queryKeys.eventLog(id) });
      const prevLists = qc.getQueriesData<EventLogSummary[]>({
        predicate: (q) => isEventLogListKey(q.queryKey),
      });
      const prevDetail = qc.getQueryData<EventLogDetail>(queryKeys.eventLog(id));
      qc.setQueriesData<EventLogSummary[]>(
        { predicate: (q) => isEventLogListKey(q.queryKey) },
        (old) =>
          Array.isArray(old) ? old.map((l) => (l.id === id ? { ...l, name } : l)) : old,
      );
      if (prevDetail) {
        qc.setQueryData<EventLogDetail>(queryKeys.eventLog(id), { ...prevDetail, name });
      }
      return { prevLists, prevDetail, id };
    },
    onError: (_e, _vars, ctx) => {
      ctx?.prevLists?.forEach(([key, data]) => qc.setQueryData(key, data));
      if (ctx) qc.setQueryData(queryKeys.eventLog(ctx.id), ctx.prevDetail);
    },
    onSettled: (_data, _err, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
      qc.invalidateQueries({ queryKey: queryKeys.eventLog(vars.id) });
    },
  });
}

export function useUpdateEventLog(logId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (payload: EventLogUpdatePayload) =>
      api<EventLogDetail>(`/api/v1/event-logs/${logId}`, {
        method: "PATCH",
        json: payload,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
      qc.invalidateQueries({ queryKey: queryKeys.eventLog(logId) });
      // Column-override changes affect every events page; clear them.
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "events"] });
    },
  });
}

export function useReimportEventLog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api<EventLogCreateResponse>(`/api/v1/event-logs/${id}/reimport`, {
        method: "POST",
      }),
    onSuccess: (_data, id) => {
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
      qc.invalidateQueries({ queryKey: queryKeys.eventLog(id) });
    },
  });
}

/** Re-import a log with a user-chosen column-role mapping (settings → Column roles). */
export function useRemapEventLog(logId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (roles: RemapColumnRoles) =>
      api<EventLogCreateResponse>(`/api/v1/event-logs/${logId}/remap`, {
        method: "POST",
        json: roles,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
      qc.invalidateQueries({ queryKey: queryKeys.eventLog(logId) });
    },
  });
}

export function useJobsList(params: { status?: string; type?: string; limit?: number } = {}) {
  const qs = new URLSearchParams();
  if (params.status) qs.set("status", params.status);
  if (params.type) qs.set("type", params.type);
  if (params.limit) qs.set("limit", String(params.limit));
  return useQuery({
    queryKey: queryKeys.jobs(Object.fromEntries(qs)),
    queryFn: () => api<JobDetail[]>(`/api/v1/jobs${qs.toString() ? `?${qs}` : ""}`),
  });
}

export function useJob(id: string | null) {
  return useQuery({
    queryKey: id ? queryKeys.job(id) : ["jobs", "noop"],
    queryFn: () => api<JobDetail>(`/api/v1/jobs/${id}`),
    enabled: !!id,
  });
}

export function useCancelJob() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api<void>(`/api/v1/jobs/${id}/cancel`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

export function useCancelAllJobs() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api<{ cancelled: number }>(`/api/v1/jobs/cancel-all`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

export function useRetryJob() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api<{ job_id: string }>(`/api/v1/jobs/${id}/retry`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

export function useModuleConfig(moduleId: string) {
  return useQuery({
    queryKey: queryKeys.moduleConfig(moduleId),
    queryFn: () =>
      api<{
        config: Record<string, unknown>;
        enabled: boolean;
        /** When true, *every* card of this module is admin-locked. */
        controlled_by_admin?: boolean;
        /** Per-card lock state: { config?, ai?, model? } for each card the
         *  module exposes. Each card is disabled independently from this. */
        controlled_cards?: Record<string, boolean>;
        /** Stored secrets by name (`ai.api_key` or a property); never their values. */
        secrets_set?: string[];
      }>(`/api/v1/modules/${moduleId}/config`),
  });
}

/** Modules the user does not have and can add. Three parts in the key: two is a module
 *  list (`queryKeys.modules`), which other mutations rewrite. */
const MODULE_CATALOG_KEY = ["modules", "catalog", "available"] as const;

export function useModuleCatalog() {
  return useQuery({
    queryKey: MODULE_CATALOG_KEY,
    queryFn: () => api<CatalogModule[]>("/api/v1/modules/catalog"),
  });
}

export function useAddModule() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api<void>(`/api/v1/modules/${id}/add`, { method: "POST" }),
    onSettled: () => qc.invalidateQueries({ queryKey: ["modules"] }),
  });
}

export function useUninstallModule() {
  const qc = useQueryClient();
  const isModuleListKey = (queryKey: readonly unknown[]) =>
    queryKey[0] === "modules" && queryKey.length === 2;
  return useMutation({
    mutationFn: (id: string) => api(`/api/v1/modules/${id}`, { method: "DELETE" }),
    // Optimistic: pull the card from every module list cache immediately.
    onMutate: async (id) => {
      await qc.cancelQueries({ predicate: (q) => isModuleListKey(q.queryKey) });
      const prev = qc.getQueriesData<ModuleSummary[]>({
        predicate: (q) => isModuleListKey(q.queryKey),
      });
      qc.setQueriesData<ModuleSummary[]>(
        { predicate: (q) => isModuleListKey(q.queryKey) },
        (old) => (Array.isArray(old) ? old.filter((m) => m.id !== id) : old),
      );
      return { prev };
    },
    onError: (_e, _id, ctx) => {
      ctx?.prev?.forEach(([key, data]) => qc.setQueryData(key, data));
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ["modules"] }),
  });
}

export function useRestoreDefaults() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api<{ restored: string[] }>("/api/v1/modules/restore-defaults", {
        method: "POST",
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["modules"] }),
  });
}

export interface AiModelSlot {
  title: string;
  description?: string | null;
}

export interface AiModelsManifest {
  /** When true the module owns its own OpenAI key (isolated from Settings → AI). */
  self_hosted?: boolean;
  llm?: AiModelSlot | null;
  embedding?: AiModelSlot | null;
  [extra: string]: AiModelSlot | boolean | null | undefined;
}

export interface ModelStoreManifest {
  title?: string;
  description?: string | null;
  /** Accepted upload extension(s) for the file picker, e.g. ".tar.zst". */
  accept?: string;
  /** Config key under which the selected model's folder name is persisted. */
  config_key?: string;
}

export interface ModuleManifest {
  config_schema?: Record<string, unknown> | null;
  ai_models?: AiModelsManifest | null;
  model_store?: ModelStoreManifest | null;
  [extra: string]: unknown;
}

export function useModuleManifest(moduleId: string) {
  return useQuery({
    queryKey: queryKeys.moduleManifest(moduleId),
    queryFn: () => api<ModuleManifest>(`/api/v1/modules/${moduleId}/manifest`),
    staleTime: Infinity,
  });
}

/** A module's `HOW_TO_USE.md` (`GET /modules/{id}/guide`), shown in the topbar's
 *  "How to use" panel. Disabled until a module id is given. */
export interface ModuleGuide {
  module_id: string;
  markdown: string;
}

export function useModuleGuide(moduleId: string | null) {
  return useQuery({
    queryKey: queryKeys.moduleGuide(moduleId ?? ""),
    queryFn: () => api<ModuleGuide>(moduleGuidePath(moduleId ?? "")),
    enabled: moduleId !== null,
    // The file is read from disk per request, so an edit in dev shows up on the
    // next open once this window has passed; in production it only changes on deploy.
    staleTime: 30_000,
  });
}

export function useUpdateModuleConfig() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; config: Record<string, unknown>; enabled: boolean }) =>
      api(`/api/v1/modules/${input.id}/config`, {
        method: "PUT",
        json: { config: input.config, enabled: input.enabled },
      }),
    // Every module's: a submodule's config includes what it inherits from its parent.
    onSuccess: () =>
      qc.invalidateQueries({
        predicate: ({ queryKey: [scope, , part, ...rest] }) =>
          scope === "modules" && part === "config" && rest.length === 0,
      }),
  });
}

/** A log's dataset-scoped module settings (`ui.scope: "dataset"` keys). */
export interface DatasetModuleConfig {
  /** What the module computes with for this log. Keys missing here use the schema default. */
  config: Record<string, unknown>;
  /** The log owner's per-user values — what applies without an override. */
  defaults: Record<string, unknown>;
  /** Values stored on the log itself. */
  overrides: Record<string, unknown>;
  /** Only the log owner may edit. */
  editable: boolean;
  /** The module's settings card is admin-locked. */
  locked: boolean;
}

export function useDatasetModuleConfig(moduleId: string, logId: string | null | undefined) {
  return useQuery({
    queryKey: queryKeys.moduleDatasetConfig(moduleId, logId ?? ""),
    queryFn: () =>
      api<DatasetModuleConfig>(`/api/v1/modules/${moduleId}/datasets/${logId}/config`),
    enabled: !!logId,
    // Module panels save the same settings through their own QueryClient.
    staleTime: 0,
  });
}

/** Save the changed keys of a log's settings; an empty value (`null`/`undefined`)
 *  resets the key to the owner's default, omitted keys stay as they are. The server
 *  drops the module's cached results for that log, so its queries on the log
 *  are invalidated too. */
export function useUpdateDatasetModuleConfig() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { moduleId: string; logId: string; changes: Record<string, unknown> }) =>
      api<DatasetModuleConfig>(
        `/api/v1/modules/${input.moduleId}/datasets/${input.logId}/config`,
        {
          method: "PUT",
          json: {
            // JSON drops `undefined`, which the server would read as "unchanged".
            overrides: Object.fromEntries(
              Object.entries(input.changes).map(([k, v]) => [k, v ?? null]),
            ),
          },
        },
      ),
    onSuccess: (data, vars) => {
      qc.setQueryData(queryKeys.moduleDatasetConfig(vars.moduleId, vars.logId), data);
      qc.invalidateQueries({
        predicate: (q) =>
          q.queryKey.includes(vars.moduleId) &&
          q.queryKey.includes(vars.logId) &&
          !(q.queryKey[2] === "datasets"),
      });
    },
  });
}

export interface ModuleModel {
  name: string;
  size_bytes: number;
  /** The account's explicit selection (config), may differ from `active`. */
  selected: boolean;
  /** What detection would actually load right now. */
  active: boolean;
}

export interface ModuleModelsResponse {
  models: ModuleModel[];
  selected: string | null;
  active: string | null;
  /** Admin locked this module's model card (pinned one shared model
   *  platform-wide); the per-user picker is then read-only. */
  locked?: boolean;
  /** Only administrators add and delete models: every account shares them. */
  can_manage?: boolean;
}

/** List the platform-wide models installed for a module (e.g. cv4cdd). */
export function useModuleModels(moduleId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.moduleModels(moduleId),
    queryFn: () => api<ModuleModelsResponse>(`/api/v1/modules/${moduleId}/models`),
    enabled,
  });
}

/** Upload a model archive (multipart). Shared across the whole platform.
 *
 * Exposes `progress` (0–100) for the upload-bytes phase via XHR. It holds at
 * 100 while the server extracts the ~0.5 GB archive, then resets to `null` when
 * the request settles – callers render an indeterminate "installing" state for
 * that tail (`isPending && (progress === null || progress >= 100)`). */
export function useUploadModuleModel(moduleId: string) {
  const qc = useQueryClient();
  const [progress, setProgress] = useState<number | null>(null);
  const mutation = useMutation({
    mutationFn: (file: File) =>
      apiUpload<ModuleModel>(`/api/v1/modules/${moduleId}/models`, file, {
        onProgress: (pct) => setProgress(Math.round(pct)),
      }),
    onMutate: () => setProgress(0),
    onSuccess: () =>
      qc.invalidateQueries({ queryKey: queryKeys.moduleModels(moduleId) }),
    onSettled: () => setProgress(null),
  });
  return Object.assign(mutation, { progress });
}

/** Delete an installed model – removes it for every account on the platform. */
export function useDeleteModuleModel(moduleId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (name: string) =>
      api<{ deleted: string }>(
        `/api/v1/modules/${moduleId}/models/${encodeURIComponent(name)}`,
        { method: "DELETE" },
      ),
    onSuccess: () =>
      qc.invalidateQueries({ queryKey: queryKeys.moduleModels(moduleId) }),
  });
}

export interface RecreateIndexResponse {
  ok: boolean;
  index_name: string;
  dimension: number;
}

export function useRecreateModuleIndex(moduleId: string) {
  return useMutation({
    mutationFn: () =>
      api<RecreateIndexResponse>(
        `/api/v1/modules/${moduleId}/pinecone/recreate-index`,
        { method: "POST" },
      ),
  });
}

export interface ModuleAiCheckResponse {
  ok: boolean;
  models: string[];
}

/** Validate a self-hosted module's OpenAI key and list its available models.
 *  Pass the unsaved draft key to check before saving, or `null` to use the
 *  key already persisted in the module config. */
export function useModuleAiCheck(moduleId: string) {
  return useMutation({
    mutationFn: (apiKey: string | null) =>
      api<ModuleAiCheckResponse>(`/api/v1/modules/${moduleId}/ai/check`, {
        method: "POST",
        json: { api_key: apiKey },
      }),
  });
}

// ── Events / Variants / Quality / Edits ─────────────────────────────────────

export function useEventLogRows(logId: string, params: EventsListParams) {
  return useQuery({
    queryKey: queryKeys.events(logId, params),
    queryFn: () => api<EventsPage>(eventsPath(logId, params)),
    enabled: !!logId,
    placeholderData: (prev) => prev,
    staleTime: 5_000,
  });
}

export function usePatchEventRow(logId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { rowIndex: number; patch: CellPatch }) =>
      api<CellPatchResult>(`/api/v1/event-logs/${logId}/events/${input.rowIndex}`, {
        method: "PATCH",
        json: input.patch,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "events"] });
      qc.invalidateQueries({ queryKey: queryKeys.eventLog(logId) });
      qc.invalidateQueries({ queryKey: queryKeys.eventLogs() });
      // Variants and data-quality both depend on the parquet too.
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "variants"] });
      qc.invalidateQueries({ queryKey: queryKeys.dataQuality(logId) });
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "edits"] });
    },
  });
}

export function useBulkFillEventRows(logId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: BulkFillBody) =>
      api<BulkFillResult>(`/api/v1/event-logs/${logId}/events/bulk-fill`, {
        method: "POST",
        json: body,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "events"] });
      qc.invalidateQueries({ queryKey: queryKeys.eventLog(logId) });
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "variants"] });
      qc.invalidateQueries({ queryKey: queryKeys.dataQuality(logId) });
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "edits"] });
    },
  });
}

/** Distinct values + counts for one column – backs the filter checklist. */
export function useColumnValues(
  logId: string,
  field: string,
  q: string,
  enabled = true,
) {
  const qs = new URLSearchParams();
  if (q) qs.set("q", q);
  const path = `/api/v1/event-logs/${logId}/columns/${encodeURIComponent(
    field,
  )}/values${qs.toString() ? `?${qs}` : ""}`;
  return useQuery({
    queryKey: queryKeys.columnValues(logId, field, q),
    queryFn: () => api<ColumnValuesPage>(path),
    enabled: enabled && !!logId && !!field,
    placeholderData: (prev) => prev,
    staleTime: 30_000,
  });
}

/** Commit the Events-tab filter as the applied dataset filter, re-running all
 * modules. Pass `[]` to clear it (Restore). */
export function useApplyActiveFilter(logId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (filter: FilterEntry[]) =>
      api<ActiveFilterResult>(`/api/v1/event-logs/${logId}/active-filter`, {
        method: "PUT",
        json: { filter },
      }),
    onSuccess: () => {
      // The detail carries active_filter; reseed the editor + downstream tabs.
      qc.invalidateQueries({ queryKey: queryKeys.eventLog(logId) });
      qc.invalidateQueries({ queryKey: ["event-logs", logId, "variants"] });
      qc.invalidateQueries({ queryKey: queryKeys.dataQuality(logId) });
      qc.invalidateQueries({ queryKey: queryKeys.activities(logId) });
      // Modules reprocess the new dataset; refresh their surfaces + the dock.
      qc.invalidateQueries({ queryKey: ["modules"] });
      qc.invalidateQueries({ queryKey: ["jobs"] });
    },
  });
}

export function useVariants(logId: string, params: VariantsListParams) {
  return useQuery({
    queryKey: queryKeys.variants(logId, params),
    queryFn: () => api<VariantsPage>(variantsPath(logId, params)),
    enabled: !!logId,
    placeholderData: (prev) => prev,
    staleTime: 30_000,
  });
}

export function useVariant(logId: string, variantId: string | null) {
  return useQuery({
    queryKey: variantId
      ? queryKeys.variant(logId, variantId)
      : ["event-logs", logId, "variants", "noop"],
    queryFn: () =>
      api<VariantDetail>(`/api/v1/event-logs/${logId}/variants/${variantId}`),
    enabled: !!logId && !!variantId,
    staleTime: 30_000,
  });
}

export function useVariantCases(
  logId: string,
  variantId: string | null,
  offset = 0,
  limit = 100,
) {
  return useQuery({
    queryKey: variantId
      ? queryKeys.variantCases(logId, variantId, offset, limit)
      : ["event-logs", logId, "variants", "noop", "cases"],
    queryFn: () =>
      api<VariantCasesPage>(
        `/api/v1/event-logs/${logId}/variants/${variantId}/cases?offset=${offset}&limit=${limit}`,
      ),
    enabled: !!logId && !!variantId,
    staleTime: 30_000,
  });
}

export function useDataQuality(logId: string) {
  return useQuery({
    queryKey: queryKeys.dataQuality(logId),
    queryFn: () => api<DataQuality>(`/api/v1/event-logs/${logId}/data-quality`),
    enabled: !!logId,
    staleTime: 30_000,
  });
}

export function useActivities(logId: string) {
  return useQuery({
    queryKey: queryKeys.activities(logId),
    queryFn: () => api<ActivitiesPage>(`/api/v1/event-logs/${logId}/activities`),
    enabled: !!logId,
    staleTime: 30_000,
  });
}

export function useActivityDetail(logId: string, name: string | null) {
  return useQuery({
    queryKey: name
      ? queryKeys.activityDetail(logId, name)
      : ["event-logs", logId, "activities", "detail", "noop"],
    queryFn: () =>
      api<ActivityDetail>(
        `/api/v1/event-logs/${logId}/activities/detail?name=${encodeURIComponent(name ?? "")}`,
      ),
    enabled: !!logId && !!name,
    staleTime: 30_000,
  });
}

export function useActivityCases(logId: string, name: string | null, offset = 0, limit = 100) {
  return useQuery({
    queryKey: name
      ? queryKeys.activityCases(logId, name, offset, limit)
      : ["event-logs", logId, "activities", "detail", "noop", "cases"],
    queryFn: () =>
      api<ActivityCasesPage>(
        `/api/v1/event-logs/${logId}/activities/cases?name=${encodeURIComponent(
          name ?? "",
        )}&offset=${offset}&limit=${limit}`,
      ),
    enabled: !!logId && !!name,
    staleTime: 30_000,
  });
}

export function useEventEdits(logId: string, offset = 0, limit = 50) {
  return useQuery({
    queryKey: queryKeys.edits(logId, offset, limit),
    queryFn: () =>
      api<EventEditsPage>(
        `/api/v1/event-logs/${logId}/edits?offset=${offset}&limit=${limit}`,
      ),
    enabled: !!logId,
    staleTime: 10_000,
  });
}
