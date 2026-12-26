"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";
import type { AdminModuleRow, ModuleReview } from "@/lib/api-types";

/** Review of uploaded modules: the owner's side (`/modules/{id}/review`) and the admin's
 *  (`/admin/modules/{id}/review` + `/source`). */

const ownKey = (id: string) => ["modules", "review", id] as const;
const adminKey = (id: string) => ["admin", "modules", id, "review"] as const;

/** `null` for a module that ships with the platform. */
export function useModuleReview(moduleId: string) {
  return useQuery({
    queryKey: ownKey(moduleId),
    queryFn: () => api<ModuleReview | null>(`/api/v1/modules/${moduleId}/review`),
  });
}

export function useRequestModuleReview(moduleId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (note: string) =>
      api<ModuleReview>(`/api/v1/modules/${moduleId}/review/request`, {
        method: "POST",
        json: { note: note.trim() || null },
      }),
    onSuccess: (review) => {
      qc.setQueryData(ownKey(moduleId), review);
      void qc.invalidateQueries({ queryKey: ["admin", "modules"] });
    },
  });
}

export function useAdminModuleReview(moduleId: string) {
  return useQuery({
    queryKey: adminKey(moduleId),
    queryFn: () => api<ModuleReview>(`/api/v1/admin/modules/${moduleId}/review`),
    retry: false, // 404: uploaded before reviews existed
  });
}

export function useDecideModuleReview(moduleId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (decision: { approve: boolean; content_hash: string; note: string | null }) =>
      api<AdminModuleRow>(`/api/v1/admin/modules/${moduleId}/review`, {
        method: "PUT",
        json: decision,
      }),
    // Also after an error: a 409 means there is a newer version to read.
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: ["admin", "modules"] });
      void qc.invalidateQueries({ queryKey: ["modules"] });
    },
  });
}

export function useModuleSourceFiles(moduleId: string, contentHash: string) {
  return useQuery({
    queryKey: [...adminKey(moduleId), "source", contentHash],
    queryFn: () =>
      api<{ path: string; size: number }[]>(`/api/v1/admin/modules/${moduleId}/source`),
  });
}

export function useModuleSourceText(moduleId: string, contentHash: string, path: string) {
  return useQuery({
    queryKey: [...adminKey(moduleId), "source", contentHash, path],
    queryFn: () =>
      api<{ text: string | null; truncated: boolean }>(
        `/api/v1/admin/modules/${moduleId}/source/${path.split("/").map(encodeURIComponent).join("/")}`,
      ),
  });
}
