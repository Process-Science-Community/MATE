/**
 * The Auth.js entry point. Every action passes straight through except the
 * session read: when the session store cannot answer, `decode` hands Auth.js a
 * marker token (auth.ts), and this answers 503 "auth unknown" instead of a 200
 * that would look like a session without a token (docs/k8s/ha/05-web.md §3.5).
 * No Set-Cookie is copied: the cookie must survive the outage untouched.
 */
import type { NextRequest } from "next/server";

import { handlers } from "@/auth";
import { UNAVAILABLE_HEADERS } from "@/lib/server-auth";

function isSessionAction(req: NextRequest): boolean {
  return req.nextUrl.pathname.replace(/\/+$/, "").endsWith("/api/auth/session");
}

async function guardSession(res: Response): Promise<Response> {
  if (!res.ok || !res.headers.get("content-type")?.includes("application/json")) return res;
  let body: unknown;
  try {
    body = await res.clone().json();
  } catch {
    return res;
  }
  const error = body && typeof body === "object" ? (body as { error?: unknown }).error : undefined;
  if (error !== "SessionStoreUnavailable") return res;
  return Response.json(
    { error: "session_store_unavailable" },
    { status: 503, headers: UNAVAILABLE_HEADERS },
  );
}

export async function GET(req: NextRequest): Promise<Response> {
  const res = await handlers.GET(req);
  return isSessionAction(req) ? guardSession(res) : res;
}

// POST /api/auth/session is `useSession().update()`: the same session read.
export async function POST(req: NextRequest): Promise<Response> {
  const res = await handlers.POST(req);
  return isSessionAction(req) ? guardSession(res) : res;
}
