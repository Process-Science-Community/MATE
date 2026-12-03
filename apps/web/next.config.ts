import path from "node:path";
import type { NextConfig } from "next";

const webDir = __dirname;
const modulesDir = path.resolve(__dirname, "../../modules");

// Report-only CSP: it never blocks, it only surfaces violations in the browser
// console so the policy can be tightened before it is enforced. To enforce,
// rename the header to Content-Security-Policy and drop any 'unsafe-*' the app
// no longer needs. Byte-identical to the policy in infra/caddy/Caddyfile.
const CSP_REPORT_ONLY =
  "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; frame-ancestors 'self'; base-uri 'self'; form-action 'self'";

const config: NextConfig = {
  reactStrictMode: true,
  // Build identity = the git SHA the image is built from, passed in by the
  // image build as NEXT_DEPLOYMENT_ID (wired up by the Dockerfile/CI change,
  // HA spec 06 step I7; until then it is unset and this is a no-op). A fixed
  // build id makes rebuilding one commit produce byte-identical .next/static;
  // deploymentId tags asset URLs (?dpl=<sha>) and RSC fetches so a client on
  // an older release can be told apart during a rolling update. Unset
  // (locally, or before I7): Next's defaults apply.
  deploymentId: process.env.NEXT_DEPLOYMENT_ID,
  generateBuildId: () => process.env.NEXT_DEPLOYMENT_ID ?? null,
  // Security and cache headers live here, not in a reverse proxy, so every
  // ingress in front of web (the VM's Caddy, the cluster's Istio Gateway)
  // serves the same set. HSTS and compression stay at the edge. The VM's
  // Caddyfile still sets the same web headers until the VM runs a web image
  // with this config; they are removed there in a follow-up, because removing
  // them first would leave the running image without them.
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          { key: "X-Frame-Options", value: "SAMEORIGIN" },
          { key: "Content-Security-Policy-Report-Only", value: CSP_REPORT_ONLY },
        ],
      },
      {
        // Documents, RSC payloads and the Auth.js routes (/api/auth/*) are
        // never cached, so a fresh visit never renders a stale app shell
        // carrying an expired token ("first load 401s, hard refresh fixes
        // it"), and a reload after a deploy always fetches current HTML. The
        // content-hashed build assets under /_next/static and /_next/image
        // keep Next's own long-lived caching.
        source: "/((?!_next/static|_next/image).*)",
        headers: [{ key: "Cache-Control", value: "no-store" }],
      },
    ];
  },
  experimental: {
    // Client Router Cache. Every (platform) page is a client shell whose data
    // freshness is owned by React Query, so the RSC payload of a route is
    // effectively static per session – yet Next 15 defaults `dynamic` to 0,
    // which re-fetches it from the server on EVERY navigation (the top
    // progress bar hanging on trivial pages). Reuse payloads client-side:
    // re-visiting a route within the window is a pure in-memory swap, and
    // hover/viewport prefetches stay usable instead of expiring instantly.
    staleTimes: { dynamic: 60, static: 300 },
    // Rewrite barrel imports (`import { X } from "radix-ui"`) into deep imports
    // so the compiler stops pulling the ENTIRE barrel into a route's module
    // graph. `radix-ui` (every ui/* primitive) and `lucide-react` (86 files)
    // sit in the shared graph, so this cuts first-compile time on EVERY route
    // in dev; the route-specific chart barrels help the heavy pages. Also tree-
    // shakes better in the prod build.
    optimizePackageImports: [
      "radix-ui",
      "lucide-react",
      "recharts",
      "@xyflow/react",
      "framer-motion",
    ],
  },
  // Emit a self-contained build output at .next/standalone so the docker
  // runtime stage stays small (no node_modules). REQUIRED by the Dockerfile's
  // `COPY .next/standalone` — without it `make deploy` fails with "not found".
  output: "standalone",
  outputFileTracingRoot: process.env.OUTPUT_FILE_TRACING_ROOT,
  webpack(config) {
    config.resolve = config.resolve ?? {};
    config.resolve.alias = {
      ...(config.resolve.alias as Record<string, string>),
      "@modules": modulesDir,
    };
    // Module panels live outside apps/web (in modules/<id>/panel/) but import
    // packages like react, recharts, @tanstack/react-query that are installed
    // in apps/web/node_modules. Add it to webpack's resolve.modules so those
    // imports resolve regardless of the importing file's location.
    const existingModules = (config.resolve.modules as string[] | undefined) ?? [];
    config.resolve.modules = [
      path.resolve(webDir, "node_modules"),
      ...existingModules,
      "node_modules",
    ];
    return config;
  },
};

export default config;
