import type { Metadata } from "next";
import { headers } from "next/headers";
import "@/app/globals.css";
// bpmn-js + diagram-js-minimap CSS – loaded here (host app) rather than
// inside the discovery module because the module bundler (esbuild) has no
// loaders for .woff / .ttf / .eot / .svg font assets.
import "bpmn-js/dist/assets/diagram-js.css";
import "bpmn-js/dist/assets/bpmn-font/css/bpmn.css";
import "diagram-js-minimap/assets/diagram-js-minimap.css";
import { Providers } from "@/components/providers";
import { NONCE_HEADER } from "@/lib/csp";

export const metadata: Metadata = {
  title: "MATE",
  description: "Methods from papers, applied to your own event log.",
};

// Defensive cleanup for any rogue service worker left over from a previous
// app on http://localhost:3000 (browsers scope SWs per origin, so a stale
// worker survives across projects). The platform itself ships no SW; this
// script unregisters whatever's installed and clears its caches before
// React hydrates, preventing CSP-blocked fetches and hydration mismatches.
const KILL_ROGUE_SW = `
(function () {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return;
  navigator.serviceWorker.getRegistrations().then(function (regs) {
    if (!regs || !regs.length) return;
    // Await the unregisters (and cache purge) BEFORE reloading. Firing reload()
    // synchronously used to race the async unregister: the page could come back
    // STILL controlled by the dead worker while the one-shot guard blocked any
    // further cleanup, so every fetch() the worker intercepts keeps failing
    // (getSession -> no token -> /login redirect loop, seen in Safari with a
    // stale worker from a previous app on this origin). Awaiting means the
    // reloaded page has no registration left and comes back uncontrolled.
    Promise.all(regs.map(function (r) { return r.unregister(); }))
      .then(function () {
        if (typeof caches === 'undefined') return undefined;
        return caches.keys().then(function (ks) {
          return Promise.all(ks.map(function (k) { return caches.delete(k); }));
        });
      })
      .then(function () {
        if (sessionStorage.getItem('__sw_cleanup_done__')) return;
        sessionStorage.setItem('__sw_cleanup_done__', '1');
        window.location.reload();
      })
      .catch(function () {});
  }).catch(function () {});
})();
`;

// Weak computer (at most 4 logical cores or 4 GB) or "reduce transparency": stamped before the
// first paint; globals.css then drops blur and decorative animation. Firefox and Safari have no
// deviceMemory, there the cores decide.
const LOW_POWER = `
try {
  if (navigator.hardwareConcurrency <= 4 || navigator.deviceMemory <= 4 ||
      matchMedia('(prefers-reduced-transparency: reduce)').matches)
    document.documentElement.setAttribute('data-low-power', '');
} catch (e) {}
`;

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const nonce = (await headers()).get(NONCE_HEADER) ?? undefined;
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        {/* The browser hides a nonce from scripts, so hydration always sees "". */}
        <script
          nonce={nonce}
          suppressHydrationWarning
          dangerouslySetInnerHTML={{ __html: LOW_POWER + KILL_ROGUE_SW }}
        />
      </head>
      <body className="min-h-screen bg-background text-foreground antialiased">
        <Providers nonce={nonce}>{children}</Providers>
      </body>
    </html>
  );
}
