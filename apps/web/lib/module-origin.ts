"use client";

import { useMutation, useQuery } from "@tanstack/react-query";

import { OP_LABEL } from "@/components/dashboards/dashboard-filter-bar";
import { api } from "@/lib/api";
import type { ModuleFeedbackBody, ModuleOrigin } from "@/lib/api-types";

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
  if (!c) return "No stored result, computed when you opened this page";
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

function describeFilter(o: ModuleOrigin, withValues: boolean): string {
  if (!o.filter_recorded) return "not recorded";
  if (!o.filter_active) return "none";
  const entries = o.filter;
  if (!entries) return "active";
  if (withValues)
    return entries
      .map((f) => {
        const value = Array.isArray(f.value) ? f.value.join(", ") : (f.value ?? "");
        return `${f.field} ${OP_LABEL[f.op]} ${value}`.trim();
      })
      .join("; ");
  const fields = [...new Set(entries.map((f) => f.field))].join(", ");
  return `${entries.length} ${entries.length === 1 ? "condition" : "conditions"} on ${fields}`;
}

/** Plain text for a report: what was run first, then the method behind it. */
export function originText(
  o: ModuleOrigin,
  { logName, filterValues }: { logName: boolean; filterValues: boolean },
): string {
  const version = computedVersion(o) ?? "(version not recorded)";
  const revision = o.computed ? o.computed.data_revision : o.data_revision;
  const computed = !o.computed
    ? "Computed when the page was opened."
    : o.computed.last_at
      ? `Computed ${formatStamp(o.computed.last_at)}.`
      : "Time of computation not recorded.";
  const lines = [
    `${o.module_name} (${o.module_id}) ${version}, MATE. ` +
      `Log: ${logName && o.log_name ? o.log_name : "(name omitted)"}, ` +
      `data revision ${revision ?? "not recorded"}. ` +
      `Filter: ${describeFilter(o, filterValues)}. ${computed}`,
  ];
  if (o.sources.length > 0) {
    lines.push(
      "Method:",
      ...o.sources.map((s) =>
        s.url && !s.fullCitation.includes(s.url) ? `${s.fullCitation} ${s.url}` : s.fullCitation,
      ),
    );
  }
  lines.push(
    "Settings and page controls are not recorded. " +
      (o.dataset
        ? `The log is a copy of the MATE dataset "${o.dataset.title}" (${o.dataset.slug}), revision ${o.dataset.revision}.`
        : "The log is not archived."),
  );
  return lines.join("\n");
}
