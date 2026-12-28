/**
 * Content Security Policy of the web app, set per request by `middleware.ts`.
 *
 * Scripts run only with the request's nonce, or when a script that has it loads them
 * (`strict-dynamic`). So markup that slips into a page (a log's activity name, a module
 * guide, an AI answer) cannot run anything. Next.js reads the nonce from the request's own
 * CSP header and puts it on every script it writes; our inline scripts and
 * `lib/run-bundle.ts` pass it on.
 *
 * `style-src` keeps 'unsafe-inline': React Flow, Recharts, bpmn-js and the Radix popovers
 * position things with style attributes, and those take no nonce.
 */
export const NONCE_HEADER = "x-nonce";

function origin(url: string | undefined): string {
  try {
    return url ? new URL(url).origin : "";
  } catch {
    return "";
  }
}

export function contentSecurityPolicy(nonce: string): string {
  const dev = process.env.NODE_ENV === "development";
  const api = origin(process.env.NEXT_PUBLIC_API_URL);
  const directives: Record<string, string[]> = {
    "default-src": ["'self'"],
    // The dev server evaluates its hot-reload updates.
    "script-src": [`'nonce-${nonce}'`, "'strict-dynamic'", dev ? "'unsafe-eval'" : ""],
    "style-src": ["'self'", "'unsafe-inline'"],
    // The graph layout worker (`canvases/shared/elk-layout.ts`); the dev server wraps it in a blob.
    "worker-src": ["'self'", dev ? "blob:" : ""],
    "img-src": ["'self'", "data:", "blob:"],
    "font-src": ["'self'", "data:"],
    // The browser calls the API directly; in production it is the same origin.
    "connect-src": ["'self'", api, dev ? "ws:" : ""],
    // The account export is downloaded in a hidden frame (`useExportAccount`).
    "frame-src": ["'self'", api],
    // Sign-in posts here and is sent on to Keycloak.
    "form-action": ["'self'", origin(process.env.KEYCLOAK_ISSUER ?? "http://localhost:8080")],
    "object-src": ["'none'"],
    "base-uri": ["'self'"],
    "frame-ancestors": ["'self'"],
  };
  return Object.entries(directives)
    .map(([name, sources]) => [name, ...sources.filter(Boolean)].join(" "))
    .join("; ");
}
