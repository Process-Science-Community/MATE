"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";

import { MateLogo } from "@/components/mate-logo";
import {
  prefetchDashboards,
  prefetchEventLogs,
  prefetchModules,
} from "@/lib/client-prefetch";

/**
 * Once-per-session branded first-load screen. It covers the page until the lists behind
 * the main navigation are cached, so neither the first page nor the first click shows a
 * skeleton.
 *
 * It waits for nothing else. Route chunks are prefetched in the background, and what
 * belongs to one log or one dashboard is fetched when that page opens: warming it here
 * cost every sign-in some 170 requests, several of them full scans of an event log.
 * In dev the route payloads are requested too, because that makes the dev server compile
 * them now instead of on the first click.
 *
 * First paint: this component needs sessionStorage, so SSR renders nothing and
 * it can only appear a beat after hydration – on its own that flashed the page
 * behind it. The platform layout therefore server-renders a static twin
 * (`#ff-splash-boot`) that covers the screen from the very first byte of HTML;
 * once this component commits its own overlay (or decides not to show one) it
 * stamps `data-ff-splash-done` on <html>, which hides the boot cover via CSS
 * (globals.css). Same pixels, so the handoff is invisible.
 */

// Also read by the boot-cover inline script in app/(platform)/layout.tsx —
// keep the two literals in sync.
const SESSION_KEY = "__ff_splash_shown_v1";

// This component SSRs (returning null), where useLayoutEffect warns in dev.
const useIsoLayoutEffect = typeof window === "undefined" ? useEffect : useLayoutEffect;
const MIN_SHOW_MS = 600; // let the logo animation register even if warming is fast
const HARD_TIMEOUT_MS = 4_000; // a slow server shows skeletons, not a longer splash
const FADE_MS = 500;

// The pages behind the main navigation and its two "add" buttons.
const ROUTES = ["/processes", "/datasets", "/dashboards", "/modules", "/processes/import"];

export function AppSplash() {
  const [state, setState] = useState<"init" | "show" | "leave" | "done">("init");
  const [loaded, setLoaded] = useState(0);
  const router = useRouter();
  const qc = useQueryClient();
  const ran = useRef(false);

  // Retire the server-rendered boot cover exactly when this overlay is in the
  // DOM (or when there's nothing to show). useLayoutEffect = after commit,
  // before paint, so there is never a gap between the two covers.
  useIsoLayoutEffect(() => {
    if (state !== "init") {
      document.documentElement.setAttribute("data-ff-splash-done", "");
    }
  }, [state]);

  useEffect(() => {
    if (ran.current) return;
    ran.current = true;
    if (sessionStorage.getItem(SESSION_KEY)) {
      setState("done");
      return;
    }
    sessionStorage.setItem(SESSION_KEY, "1");
    setState("show");

    const t0 = Date.now();
    let dismissed = false;

    for (const route of ROUTES) {
      router.prefetch(route);
      if (process.env.NODE_ENV === "development") {
        void fetch(route, { headers: { RSC: "1" } }).catch(() => undefined);
      }
    }
    const lists = [prefetchEventLogs(qc), prefetchDashboards(qc), prefetchModules(qc)];
    for (const list of lists) void list.finally(() => setLoaded((n) => n + 1));

    const dismiss = () => {
      if (dismissed) return;
      dismissed = true;
      clearTimeout(hard);
      const wait = Math.max(0, MIN_SHOW_MS - (Date.now() - t0));
      window.setTimeout(() => {
        setState("leave");
        window.setTimeout(() => setState("done"), FADE_MS);
      }, wait);
    };

    const hard = window.setTimeout(dismiss, HARD_TIMEOUT_MS);
    void Promise.allSettled(lists).then(dismiss);

    return () => clearTimeout(hard);
  }, [router, qc]);

  if (state === "init" || state === "done") return null;

  const pct = Math.round((loaded / 3) * 100);

  return (
    <div
      aria-hidden
      className={`fixed inset-0 z-[200] flex flex-col items-center justify-center gap-5 bg-background transition-opacity ease-out ${
        state === "leave" ? "opacity-0" : "opacity-100"
      }`}
      style={{ transitionDuration: `${FADE_MS}ms` }}
    >
      <div className="relative">
        <div className="ff-splash-glow-anim pointer-events-none absolute inset-0 -m-2 rounded-2xl bg-primary/30 blur-2xl" />
        <MateLogo
          animated
          className="relative h-16 w-16 text-foreground duration-700 animate-in fade-in-0 zoom-in-50"
        />
      </div>

      <div className="flex flex-col items-center gap-1 text-center duration-700 animate-in fade-in-0 slide-in-from-bottom-2">
        <span className="text-lg font-semibold tracking-tight">MATE</span>
        <span className="text-xs text-muted-foreground">
          Loading your workspace…
        </span>
      </div>

      <div className="mt-1 h-0.5 w-40 overflow-hidden rounded-full bg-border">
        <div
          className="h-full rounded-full bg-primary transition-[width] duration-300 ease-out"
          style={{ width: `${Math.max(pct, 6)}%` }}
        />
      </div>
    </div>
  );
}
