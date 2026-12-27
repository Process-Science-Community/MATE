"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";
import type { AdminFeedback, AdminModuleRow, AuthorFeedback, ModuleReview } from "@/lib/api-types";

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

export interface ModuleSourceFile {
  path: string;
  size: number;
  /** Only for a waiting version: compared with the one that runs. */
  change: "new" | "changed" | "unchanged" | null;
}

export function useModuleSourceFiles(moduleId: string, contentHash: string, pending: boolean) {
  return useQuery({
    queryKey: [...adminKey(moduleId), "source", contentHash, pending],
    queryFn: () =>
      api<ModuleSourceFile[]>(`/api/v1/admin/modules/${moduleId}/source?pending=${pending}`),
  });
}

export function useModuleSourceText(
  moduleId: string,
  contentHash: string,
  path: string,
  pending: boolean,
) {
  return useQuery({
    queryKey: [...adminKey(moduleId), "source", contentHash, pending, path],
    queryFn: () =>
      api<{ text: string | null; truncated: boolean }>(
        `/api/v1/admin/modules/${moduleId}/source/${path.split("/").map(encodeURIComponent).join("/")}?pending=${pending}`,
      ),
  });
}

/** For the uploader: what others wrote about the module, without names. */
export function useAuthorFeedback(moduleId: string) {
  return useQuery({
    queryKey: ["modules", "feedback", moduleId],
    queryFn: () => api<AuthorFeedback[]>(`/api/v1/modules/${moduleId}/feedback`),
  });
}

const adminFeedbackKey = (id: string) => ["admin", "modules", id, "feedback"] as const;

export function useAdminFeedback(moduleId: string) {
  return useQuery({
    queryKey: adminFeedbackKey(moduleId),
    queryFn: () => api<AdminFeedback[]>(`/api/v1/admin/modules/${moduleId}/feedback`),
  });
}

export function useDeleteFeedback(moduleId: string) {
  const qc = useQueryClient();
  const key = adminFeedbackKey(moduleId);
  return useMutation({
    mutationFn: (id: string) =>
      api<void>(`/api/v1/admin/modules/${moduleId}/feedback/${id}`, { method: "DELETE" }),
    onMutate: async (id) => {
      await qc.cancelQueries({ queryKey: key });
      const previous = qc.getQueryData<AdminFeedback[]>(key);
      qc.setQueryData<AdminFeedback[]>(key, (old) => old?.filter((f) => f.id !== id));
      return { previous };
    },
    onError: (_err, _id, ctx) => {
      if (ctx?.previous) qc.setQueryData(key, ctx.previous);
    },
    onSettled: () => void qc.invalidateQueries({ queryKey: ["admin", "modules"] }),
  });
}
