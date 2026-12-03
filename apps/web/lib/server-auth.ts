/**
 * The signed-in state as server code sees it (docs/k8s/ha/05-web.md §3.5,
 * mechanism 4). Every server caller of `auth()` goes through here, because
 * `auth()` alone cannot tell "no session" from "the session store is down":
 *
 *   session      usable (may still carry RefreshAccessTokenError: the caller
 *                decides whether that means /login)
 *   none         no session cookie, or one the store does not know: /login
 *   unavailable  the store (or a decryption key) cannot answer right now. Never
 *                redirect and never clear cookies: that would turn a database
 *                blip into a logout. Show a retry page, or answer 503.
 *
 * Node runtime only.
 */
import type { Session } from "next-auth";

import { auth } from "@/auth";
import { isStoreUnavailable } from "@/lib/session";

export type ServerAuth =
  | { kind: "session"; session: Session }
  | { kind: "none" }
  | { kind: "unavailable" };

/** Thrown by `apiServer()` when the session store cannot answer; the nearest
 *  `error.tsx` offers a retry. */
export class SessionUnavailableError extends Error {
  constructor() {
    super("The session store is briefly unavailable");
    this.name = "SessionUnavailableError";
  }
}

export async function readServerAuth(): Promise<ServerAuth> {
  let session: Session | null;
  try {
    session = await auth();
  } catch (e) {
    if (isStoreUnavailable(e)) return { kind: "unavailable" };
    throw e;
  }
  if (!session) return { kind: "none" };
  if (session.error === "SessionStoreUnavailable") return { kind: "unavailable" };
  return { kind: "session", session };
}

/** Headers of a 503 that tells the client to come back shortly, uncached. */
export const UNAVAILABLE_HEADERS = { "Retry-After": "2", "Cache-Control": "no-store" } as const;
