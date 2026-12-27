import { toast } from "sonner";

import { errorFromResponse, rawFetch } from "@/lib/api";

/** Fetch an authenticated file and save it client-side as `filename`.
 *
 * Shared by the admin export and the per-log download. Surfaces the server's
 * `detail` for non-2xx responses (e.g. a 409 "original upload is not available")
 * and special-cases 403 with the admin-role hint. */
export async function downloadBlob(path: string, filename: string): Promise<void> {
  const res = await rawFetch(path);
  if (res.status === 403) {
    toast.error("This download requires the admin role.");
    return;
  }
  if (!res.ok) {
    toast.error((await errorFromResponse(res)).message);
    return;
  }
  saveBlob(await res.blob(), filename);
}

/** Hand data the page already has to the browser as a file. */
export function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

/** Save CSV text. The byte order mark is what makes Excel read umlauts correctly. */
export function saveCsv(csv: string, filename: string): void {
  saveBlob(new Blob(["\ufeff", csv], { type: "text/csv;charset=utf-8" }), filename);
}

/** "Orders 2026 (Q1)" → "orders-2026-q1", for use in a file name. */
export function fileSlug(name: string): string {
  return name.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-+|-+$/g, "") || "export";
}
