"use client";

import { useQuery } from "@tanstack/react-query";

import { api } from "@/lib/api";

/** Mirrors `StorageQuotaOut` in `routes/system.py`. A null limit means unlimited. */
export interface StorageQuota {
  used_bytes: number;
  max_bytes: number | null;
  event_logs: number;
  max_event_logs: number | null;
  log_bytes: number;
  result_bytes: number;
  upload_bytes: number;
  module_bytes: number;
  /** False while the server is low on disk space: it refuses imports and calculations. */
  accepting_data: boolean;
  max_upload_bytes: number;
}

export function useStorageQuota() {
  return useQuery({
    queryKey: ["system", "quota"],
    queryFn: () => api<StorageQuota>("/api/v1/system/quota"),
    // Every import, delete and calculation changes it, so ask again on each visit.
    refetchOnMount: "always",
  });
}

export function formatBytes(bytes: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${unit === 0 || Number.isInteger(value) ? value : value.toFixed(1)} ${units[unit]}`;
}

/** Why an import would be refused right now, or null. The server decides; this only saves
 * the user an upload that cannot succeed. */
export function importProblem(quota: StorageQuota | undefined, file?: File): string | null {
  if (!quota) return null;
  if (!quota.accepting_data) {
    return "The server is low on disk space and takes no new data right now. Your logs and results stay available. Please tell an administrator.";
  }
  if (quota.max_event_logs !== null && quota.event_logs >= quota.max_event_logs) {
    return `You have ${quota.event_logs} of ${quota.max_event_logs} event logs. Delete one you no longer need, then import again.`;
  }
  if (quota.max_bytes !== null && quota.used_bytes + (file?.size ?? 0) >= quota.max_bytes) {
    return `This does not fit: you use ${formatBytes(quota.used_bytes)} of ${formatBytes(quota.max_bytes)}. Delete event logs you no longer need, then import again.`;
  }
  if (file && file.size > quota.max_upload_bytes) {
    return `${file.name} is ${formatBytes(file.size)}. A file can have at most ${formatBytes(quota.max_upload_bytes)}.`;
  }
  return null;
}
