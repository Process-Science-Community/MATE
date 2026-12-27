"use client";

import { useMutation, useQuery } from "@tanstack/react-query";

import { api, apiUrl } from "@/lib/api";
import type { AccountSummary, DeleteAccountResponse, PrivacyStatus } from "@/lib/api-types";

export type { AccountSummary, DeleteAccountResponse, PrivacyStatus };

/** What deleting the account would remove. Always fetched anew: it is shown right before. */
export function useAccountSummary({ enabled }: { enabled: boolean }) {
  return useQuery({
    queryKey: ["account", "summary"],
    queryFn: () => api<AccountSummary>("/api/v1/account/summary"),
    enabled,
    staleTime: 0,
  });
}

/** Starts the download of everything MATE stores about the account. The browser saves the
 *  zip itself, piece by piece, so the size does not matter; a plain link cannot carry the
 *  bearer token, hence the one-time address. */
export function useExportAccount() {
  return useMutation({
    mutationFn: async () => {
      const ticket = await api<{ path: string; expires_in_seconds: number }>("/api/v1/account/export", {
        method: "POST",
      });
      // A hidden frame: unlike a navigation it leaves this page alone if the API refuses.
      const frame = document.createElement("iframe");
      frame.hidden = true;
      frame.src = apiUrl(ticket.path);
      document.body.appendChild(frame);
      // Long after the response headers arrived; removing it does not stop a download.
      setTimeout(() => frame.remove(), 5 * 60_000);
    },
  });
}

export function useDeleteAccount() {
  return useMutation({
    mutationFn: () =>
      api<DeleteAccountResponse>("/api/v1/account", {
        method: "DELETE",
        json: { confirm: "DELETE" },
      }),
  });
}

/** Admins: what still has to be configured before real users sign in. */
export function usePrivacyStatus() {
  return useQuery({
    queryKey: ["admin", "privacy-status"],
    queryFn: () => api<PrivacyStatus>("/api/v1/admin/privacy-status"),
    staleTime: 60_000,
  });
}
