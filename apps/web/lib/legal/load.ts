import { headers } from "next/headers";

import type { LegalInfo } from "@/lib/api-types";

export type Lang = "de" | "en";

/** What the operator configured, or null while the API is not reachable. Without a
 *  session: these pages are for everyone, and must not refresh or need a token. */
export async function loadLegalInfo(): Promise<LegalInfo | null> {
  const base = process.env.INTERNAL_API_URL ?? "http://localhost:8000";
  try {
    const res = await fetch(`${base}/api/v1/legal`, {
      cache: "no-store",
      signal: AbortSignal.timeout(5_000),
    });
    return res.ok ? ((await res.json()) as LegalInfo) : null;
  } catch {
    return null;
  }
}

/** `?lang=` if given, else the first of the two languages the browser asks for. */
export async function pickLanguage(param: string | string[] | undefined): Promise<Lang> {
  if (param === "de" || param === "en") return param;
  const accepted = (await headers()).get("accept-language")?.toLowerCase() ?? "";
  return accepted.match(/\b(de|en)\b/)?.[1] === "de" ? "de" : "en";
}
