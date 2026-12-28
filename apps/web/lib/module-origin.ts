"use client";

import { keepPreviousData, useMutation, useQuery } from "@tanstack/react-query";

import { api } from "@/lib/api";
import type { ModuleFeedbackBody, ModuleOrigin, ResultMethod } from "@/lib/api-types";

/**
 * Where a module's stored results come from. Uses the surrounding QueryClient, so on the
 * module page and on a board it is read again when their filter changes; the filter header
 * is the ambient one unless the card brings its own.
 */
export function useModuleOrigin(
  logId: string,
  moduleId: string,
  { enabled = true, filterHeader = null }: { enabled?: boolean; filterHeader?: string | null } = {},
) {
  return useQuery({
    queryKey: ["module-origin", logId, moduleId, filterHeader],
    queryFn: () =>
      api<ModuleOrigin>(
        `/api/v1/event-logs/${logId}/modules/${moduleId}/origin`,
        filterHeader ? { headers: { "X-FF-Event-Filter": filterHeader } } : undefined,
      ),
    enabled,
    // The module may have computed since: always ask, it only reads small files.
    staleTime: 0,
  });
}

/** How the result was produced, to cite or repeat it: the text and the whole record. */
export function useResultMethod(
  logId: string,
  moduleId: string,
  opts: { enabled: boolean; filterHeader: string | null; logName: boolean; filterValues: boolean },
) {
  const { enabled, filterHeader, logName, filterValues } = opts;
  return useQuery({
    queryKey: ["module-origin", logId, moduleId, filterHeader, "method", logName, filterValues],
    queryFn: () =>
      api<ResultMethod>(
        `/api/v1/event-logs/${logId}/modules/${moduleId}/origin/method?log_name=${logName}&filter_values=${filterValues}`,
        filterHeader ? { headers: { "X-FF-Event-Filter": filterHeader } } : undefined,
      ),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: 0,
  });
}

export function useSendFeedback(moduleId: string) {
  return useMutation({
    mutationFn: (body: ModuleFeedbackBody) =>
      api<void>(`/api/v1/modules/${moduleId}/feedback`, { method: "POST", json: body }),
  });
}

/** `2026-12-27 14:03 (UTC+1)`: the same everywhere, and clear in a document. */
export function formatStamp(iso: string): string {
  const d = new Date(iso);
  const two = (n: number) => String(n).padStart(2, "0");
  const offset = -d.getTimezoneOffset();
  const abs = Math.abs(offset);
  const zone = `UTC${offset < 0 ? "-" : "+"}${Math.floor(abs / 60)}${abs % 60 ? `:${two(abs % 60)}` : ""}`;
  return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())} (${zone})`;
}

/** What is known about the result, and nothing more. */
export function describeComputed(o: ModuleOrigin): string {
  const c = o.computed;
  if (!c) return "No stored result: what is shown was computed when you opened this page";
  const on = c.data_revision === null ? "" : ` on data revision ${c.data_revision}`;
  const text = c.last_at
    ? `Stored result, computed ${formatStamp(c.last_at)}${on}`
    : `Stored result${on}, time not recorded`;
  return c.data_revision === null || c.data_revision === o.data_revision
    ? text
    : `${text}. The log is now at revision ${o.data_revision}`;
}

/** The version that computed the result; null when it was not recorded. */
export function computedVersion(o: ModuleOrigin): string | null {
  return o.computed ? o.computed.module_version : o.module_version;
}
