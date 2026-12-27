import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

import { contentSecurityPolicy, NONCE_HEADER } from "@/lib/csp";

// Cheap, Edge-safe auth gate: only checks that a session cookie is *present*.
// We can't decode the session here – with the server-side store (Option 3) the
// token lives on disk, unreachable from the Edge runtime. Real validation
// happens server-side: RSCs via `auth()` (Node runtime) and the API via JWKS.
// /logout must stay public: it's the escape hatch that clears a wedged session
// cookie, so it has to run even when the gate would otherwise interfere.
// /legal (Impressum, privacy policy) has to be readable before signing in.
const PUBLIC_PATHS = ["/login", "/logout", "/legal", "/api/auth"];
const SESSION_COOKIES = ["authjs.session-token", "__Secure-authjs.session-token"];

/** Lets the page render, with a policy and a nonce of its own (see `lib/csp.ts`). */
function render(req: NextRequest): NextResponse {
  const nonce = btoa(crypto.randomUUID());
  const policy = contentSecurityPolicy(nonce);
  const headers = new Headers(req.headers);
  headers.set(NONCE_HEADER, nonce);
  headers.set("Content-Security-Policy", policy); // where Next.js looks for the nonce
  const res = NextResponse.next({ request: { headers } });
  res.headers.set("Content-Security-Policy", policy);
  return res;
}

export default function middleware(req: NextRequest) {
  const { pathname } = req.nextUrl;
  const isPublic = PUBLIC_PATHS.some((p) => pathname === p || pathname.startsWith(`${p}/`));
  if (isPublic) return render(req);

  // Match the base cookie name OR a chunk (`<name>.0`, `.1`, …). Auth.js splits
  // a session cookie larger than ~4KB into numbered chunks, so an exact
  // `cookies.has(name)` would miss a large client-side session and wrongly
  // bounce every request to /login.
  const hasSession = req.cookies
    .getAll()
    .some((c) => SESSION_COOKIES.some((name) => c.name === name || c.name.startsWith(`${name}.`)));
  if (!hasSession) {
    const url = req.nextUrl.clone();
    url.pathname = "/login";
    url.search = "";
    url.searchParams.set("callbackUrl", pathname + req.nextUrl.search);
    return NextResponse.redirect(url);
  }
  return render(req);
}

export const config = {
  // Skip Next.js static assets, the favicon, and the icon SVG; everything else
  // goes through the gate.
  matcher: ["/((?!_next/static|_next/image|favicon.ico|icon.svg).*)"],
};
