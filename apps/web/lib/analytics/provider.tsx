"use client";

import { Suspense, useEffect, useRef } from "react";
import { usePathname, useSearchParams } from "next/navigation";

import { useSession } from "next-auth/react";

import { useAnalyticsConfig } from "@/lib/analytics-queries";
import { useAnalytics } from "@/lib/stores/analytics";
import {
  discardQueue,
  enqueueEvent,
  flush,
  flushOnUnload,
  startFlushTimer,
  stopFlushTimer,
} from "@/lib/analytics/client";
import { shouldRespectPrivacySignal } from "@/lib/analytics/dnt";
import {
  elementState,
  elementTarget,
  pagePath,
  shortcut,
  structurePath,
  uiGroups,
} from "@/lib/analytics/dom";
import { EV } from "@/lib/analytics/events";

/**
 * Mounts the auto-tracking listeners (page views, clicks, errors,
 * web-vitals) and keeps the analytics store synchronised with the server
 * config row. Always renders its children – the gates are entirely inside
 * the effects.
 */
export function AnalyticsProvider({ children }: { children: React.ReactNode }) {
  // The server decides whether this account is recorded; the store mirrors it for the
  // listeners below. Only asked when signed in: the legal pages and the login page are
  // public and must not send anyone to a login.
  const { status } = useSession();
  const { data: cfg } = useAnalyticsConfig({ enabled: status === "authenticated" });
  const signedIn = status === "authenticated";
  useEffect(() => {
    const store = useAnalytics.getState();
    if (!signedIn || !cfg) {
      store.setEnabled(false);
      return;
    }
    store.setAnonUserId(cfg.anon_user_id_seed);
    store.setCaptureFlags({
      captureClicks: cfg.capture_clicks,
      capturePerf: cfg.capture_perf,
      captureErrors: cfg.capture_errors,
      captureInputs: cfg.capture_inputs,
      captureKeyboard: cfg.capture_keyboard,
      capturePointer: cfg.capture_pointer,
    });
    store.setEnabled(cfg.enabled && !shouldRespectPrivacySignal());
  }, [cfg, signedIn]);

  // Flush timer + unload handler are global; install once.
  useEffect(() => {
    startFlushTimer();
    const onHide = () => flushOnUnload();
    const onPageHide = () => flushOnUnload();
    window.addEventListener("beforeunload", onHide);
    window.addEventListener("pagehide", onPageHide);
    return () => {
      window.removeEventListener("beforeunload", onHide);
      window.removeEventListener("pagehide", onPageHide);
      stopFlushTimer();
    };
  }, []);

  return (
    <Suspense fallback={null}>
      <AutoTrackers />
      {children}
    </Suspense>
  );
}

/**
 * Split out so `useSearchParams()` can sit inside the Suspense boundary as
 * required by the Next.js App Router.
 */
function AutoTrackers() {
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const lastPathRef = useRef<string | null>(null);

  // Page views – pathname only; we intentionally do NOT pass query params
  // since they often carry identifiers we don't want to capture.
  useEffect(() => {
    if (!pathname) return;
    if (lastPathRef.current === pathname) return;
    // The path we're navigating away from – lets dashboards reconstruct
    // "clicked on X → landed on Y" from the from_path → path transition.
    const fromPath = lastPathRef.current;
    lastPathRef.current = pathname;
    enqueueEvent({
      event_type: "page",
      event_name: EV.PAGE_VIEW,
      path: pathname,
      properties: {
        from_path: fromPath ? pagePath(fromPath) : null,
        has_query: (searchParams?.toString().length ?? 0) > 0,
      },
    });
  }, [pathname, searchParams]);

  // Delegated click capture – every click on the document is recorded, not
  // just interactive elements. We attach the nearest button/link if one
  // exists in the ancestor chain so dashboards can still group by action,
  // but raw target metadata is always present. Left-click (`click`),
  // middle-click (`auxclick`), and right-click (`contextmenu`) are all
  // captured; the `kind` property records which. Skipped only when the target
  // (or an ancestor) is marked `data-no-track`.
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (!useAnalytics.getState().captureClicks) return;
      const target = e.target;
      if (!(target instanceof Element)) return;
      if (target.closest("[data-no-track]")) return;
      // `contextmenu` fires for keyboard-menu / touch-hold too – coerce the
      // discrete event types to a stable label for grouping.
      const kind =
        e.type === "auxclick"
          ? "auxclick"
          : e.type === "contextmenu"
            ? "contextmenu"
            : e.type === "dblclick"
              ? "dblclick"
              : "click";

      const targetEl = target as HTMLElement;
      const action = targetEl.closest<HTMLElement>(
        "button, a, [role='button'], [data-track]",
      );
      const link = (() => {
        const href = action?.getAttribute("href");
        if (!href) return null;
        try {
          const u = new URL(href, window.location.origin);
          return u.host === window.location.host
            ? { href_kind: "internal", href_path: pagePath(u.pathname) }
            : { href_kind: "external" };
        } catch {
          return null;
        }
      })();
      // UI-hierarchy context (Abb & Rehse model): the action element (or raw target) as
      // ui_element with its position + state, plus the ancestor ui_group chain. The server
      // names the activity from it.
      const uiEl = action ?? targetEl;
      const targetInfo = elementTarget(uiEl);

      enqueueEvent({
        event_type: "click",
        event_name: targetInfo.name ?? EV.CLICK,
        path: window.location.pathname,
        properties: {
          kind,
          selector: structurePath(uiEl),
          target: targetInfo,
          state: elementState(uiEl),
          ui_groups: uiGroups(uiEl),
          x: e.clientX,
          y: e.clientY,
          target_tag: targetEl.tagName.toLowerCase(),
          action_tag: action ? action.tagName.toLowerCase() : null,
          ...link,
          button: e.button,
          modifiers:
            (e.shiftKey ? "s" : "") +
            (e.ctrlKey ? "c" : "") +
            (e.metaKey ? "m" : "") +
            (e.altKey ? "a" : "") || null,
        },
      });
    };
    // Capture-phase so we see the click even if a child stops propagation.
    // `auxclick` = middle button, `contextmenu` = right button / menu key.
    document.addEventListener("click", handler, { capture: true });
    document.addEventListener("auxclick", handler, { capture: true });
    document.addEventListener("contextmenu", handler, { capture: true });
    document.addEventListener("dblclick", handler, { capture: true });
    return () => {
      document.removeEventListener("click", handler, { capture: true });
      document.removeEventListener("auxclick", handler, { capture: true });
      document.removeEventListener("contextmenu", handler, { capture: true });
      document.removeEventListener("dblclick", handler, { capture: true });
    };
  }, []);

  // Changed fields: that a field was changed and which kind it is, never what is in it.
  useEffect(() => {
    const handler = (e: Event) => {
      if (!useAnalytics.getState().captureInputs) return;
      const el = e.target;
      if (!(el instanceof HTMLElement)) return;
      if (el.closest("[data-no-track]")) return;
      if (
        !(
          el instanceof HTMLInputElement ||
          el instanceof HTMLTextAreaElement ||
          el instanceof HTMLSelectElement
        )
      ) {
        return;
      }
      enqueueEvent({
        event_type: "input",
        event_name: EV.INPUT_CHANGE,
        path: window.location.pathname,
        properties: {
          kind: "input",
          selector: structurePath(el),
          target: elementTarget(el),
          state: elementState(el),
          ui_groups: uiGroups(el),
        },
      });
    };
    document.addEventListener("change", handler, { capture: true });
    return () => document.removeEventListener("change", handler, { capture: true });
  }, []);

  // Keyboard: shortcuts and special keys only, never typing.
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (!useAnalytics.getState().captureKeyboard) return;
      if (e.repeat) return;
      const combo = shortcut(e);
      if (!combo) return;
      const el = document.activeElement;
      const targetEl = el instanceof HTMLElement ? el : null;
      if (targetEl?.closest("[data-no-track]")) return;
      enqueueEvent({
        event_type: "key",
        event_name: EV.HOTKEY,
        path: window.location.pathname,
        properties: {
          kind: "key",
          combo,
          selector: targetEl ? structurePath(targetEl) : null,
          target: targetEl ? elementTarget(targetEl) : null,
          ui_groups: targetEl ? uiGroups(targetEl) : [],
        },
      });
    };
    document.addEventListener("keydown", handler, { capture: true });
    return () => document.removeEventListener("keydown", handler, { capture: true });
  }, []);

  // Pointer traces – sampled mouse movement (≥50ms and ≥8px between points),
  // flushed as one polyline segment event every ≤2s / 40 points / 1s idle.
  // An extension over the paper's discrete-action model; volume-bounded and
  // excluded from unload flushes + session event counts.
  useEffect(() => {
    const MIN_DT_MS = 50;
    const MIN_DIST_PX = 8;
    const SEGMENT_MS = 2000;
    const IDLE_MS = 1000;
    const MAX_POINTS = 40;
    let points: Array<[number, number, number]> = [];
    let segmentStart = 0;
    let lastX = -1;
    let lastY = -1;
    let lastT = 0;
    let idleTimer: ReturnType<typeof setTimeout> | null = null;

    const emit = () => {
      if (idleTimer != null) {
        clearTimeout(idleTimer);
        idleTimer = null;
      }
      if (points.length < 2) {
        points = [];
        return;
      }
      enqueueEvent({
        event_type: "pointer",
        event_name: EV.POINTER_TRACE,
        path: window.location.pathname,
        properties: {
          kind: "pointer_trace",
          points,
          duration_ms: points[points.length - 1][2],
        },
      });
      points = [];
    };

    const handler = (e: PointerEvent) => {
      if (!useAnalytics.getState().capturePointer) return;
      const now = performance.now();
      if (points.length === 0) {
        segmentStart = now;
        points.push([Math.round(e.clientX), Math.round(e.clientY), 0]);
      } else {
        const dt = now - lastT;
        const dist = Math.hypot(e.clientX - lastX, e.clientY - lastY);
        if (dt < MIN_DT_MS || dist < MIN_DIST_PX) return;
        points.push([
          Math.round(e.clientX),
          Math.round(e.clientY),
          Math.round(now - segmentStart),
        ]);
      }
      lastX = e.clientX;
      lastY = e.clientY;
      lastT = now;
      if (idleTimer != null) clearTimeout(idleTimer);
      idleTimer = setTimeout(emit, IDLE_MS);
      if (points.length >= MAX_POINTS || now - segmentStart >= SEGMENT_MS) emit();
    };
    document.addEventListener("pointermove", handler, { passive: true });
    return () => {
      document.removeEventListener("pointermove", handler);
      if (idleTimer != null) clearTimeout(idleTimer);
    };
  }, []);

  // Scroll depth – trailing-edge throttled; records how far down the page got.
  useEffect(() => {
    const THROTTLE_MS = 1000;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let maxY = 0;
    const handler = () => {
      if (!useAnalytics.getState().capturePointer) return;
      maxY = Math.max(maxY, window.scrollY);
      if (timer != null) return;
      timer = setTimeout(() => {
        timer = null;
        const doc = document.documentElement;
        const total = Math.max(1, doc.scrollHeight - window.innerHeight);
        enqueueEvent({
          event_type: "view",
          event_name: EV.SCROLL_DEPTH,
          path: window.location.pathname,
          properties: {
            kind: "scroll",
            y: Math.round(maxY),
            depth_pct: Math.min(100, Math.round((maxY / total) * 100)),
          },
        });
      }, THROTTLE_MS);
    };
    window.addEventListener("scroll", handler, { passive: true });
    return () => {
      window.removeEventListener("scroll", handler);
      if (timer != null) clearTimeout(timer);
    };
  }, []);

  // Clipboard + drag/drop – action and target only, never clipboard contents.
  useEffect(() => {
    const clip = (e: ClipboardEvent) => {
      if (!useAnalytics.getState().captureClicks) return;
      const el = e.target instanceof HTMLElement ? e.target : null;
      if (el?.closest("[data-no-track]")) return;
      enqueueEvent({
        event_type: "clipboard",
        event_name: EV.CLIPBOARD,
        path: window.location.pathname,
        properties: {
          kind: e.type,
          selector: el ? structurePath(el) : null,
          target: el ? elementTarget(el) : null,
          ui_groups: el ? uiGroups(el) : [],
        },
      });
    };
    const drag = (e: DragEvent) => {
      if (!useAnalytics.getState().captureClicks) return;
      const el = e.target instanceof HTMLElement ? e.target : null;
      if (el?.closest("[data-no-track]")) return;
      enqueueEvent({
        event_type: "drag",
        event_name: EV.DRAG,
        path: window.location.pathname,
        properties: {
          kind: e.type,
          selector: el ? structurePath(el) : null,
          target: el ? elementTarget(el) : null,
          ui_groups: el ? uiGroups(el) : [],
          x: e.clientX,
          y: e.clientY,
        },
      });
    };
    document.addEventListener("copy", clip, { capture: true });
    document.addEventListener("cut", clip, { capture: true });
    document.addEventListener("paste", clip, { capture: true });
    document.addEventListener("dragstart", drag, { capture: true });
    document.addEventListener("drop", drag, { capture: true });
    return () => {
      document.removeEventListener("copy", clip, { capture: true });
      document.removeEventListener("cut", clip, { capture: true });
      document.removeEventListener("paste", clip, { capture: true });
      document.removeEventListener("dragstart", drag, { capture: true });
      document.removeEventListener("drop", drag, { capture: true });
    };
  }, []);

  // Viewport resizes (debounced) + tab visibility – system-level context.
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | null = null;
    const onResize = () => {
      if (!useAnalytics.getState().captureClicks) return;
      if (timer != null) clearTimeout(timer);
      timer = setTimeout(() => {
        enqueueEvent({
          event_type: "view",
          event_name: EV.VIEWPORT_RESIZE,
          path: window.location.pathname,
          properties: {
            kind: "resize",
            w: window.innerWidth,
            h: window.innerHeight,
          },
        });
      }, 500);
    };
    const onVisibility = () => {
      if (!useAnalytics.getState().captureClicks) return;
      enqueueEvent({
        event_type: "view",
        event_name: EV.VISIBILITY,
        path: window.location.pathname,
        properties: {
          kind: "visibility",
          state: document.visibilityState,
        },
      });
    };
    window.addEventListener("resize", onResize);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("resize", onResize);
      document.removeEventListener("visibilitychange", onVisibility);
      if (timer != null) clearTimeout(timer);
    };
  }, []);

  // Script errors: which kind and where, never the message (it can quote data).
  useEffect(() => {
    const report = (error: unknown, properties: Record<string, unknown>) => {
      if (!useAnalytics.getState().captureErrors) return;
      enqueueEvent({
        event_type: "error",
        event_name: EV.CLIENT_ERROR,
        path: window.location.pathname,
        properties: { error_class: error instanceof Error ? error.name : null, ...properties },
      });
    };
    const onErr = (event: ErrorEvent) =>
      report(event.error, {
        kind: "error",
        source: event.filename?.split(/[?#]/, 1)[0].split("/").pop() ?? null,
        lineno: event.lineno ?? null,
      });
    const onRej = (event: PromiseRejectionEvent) =>
      report(event.reason, { kind: "unhandledrejection" });
    window.addEventListener("error", onErr);
    window.addEventListener("unhandledrejection", onRej);
    return () => {
      window.removeEventListener("error", onErr);
      window.removeEventListener("unhandledrejection", onRej);
    };
  }, []);

  // Core Web Vitals (loaded lazily; absent dependency is non-fatal).
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const wv = await import("web-vitals");
        if (cancelled) return;
        const report = (name: string) =>
          (metric: { value: number; rating?: string; id: string }) => {
            if (!useAnalytics.getState().capturePerf) return;
            enqueueEvent({
              event_type: "perf",
              event_name: EV.WEB_VITAL,
              path: window.location.pathname,
              properties: {
                metric: name,
                value: metric.value,
                rating: metric.rating ?? null,
                id: metric.id,
              },
            });
          };
        wv.onCLS(report("CLS"));
        wv.onLCP(report("LCP"));
        wv.onINP(report("INP"));
        wv.onFCP(report("FCP"));
        wv.onTTFB(report("TTFB"));
      } catch {
        /* web-vitals not installed; perf tracking off */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Visibility-driven flush – when the tab is hidden, push any pending
  // events so we don't lose them if the browser kills the tab.
  useEffect(() => {
    const onVis = () => {
      if (document.visibilityState === "hidden") {
        void flush();
      }
    };
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, []);

  // When the user toggles off, drop the queue immediately so nothing
  // already-collected sneaks out on the next flush tick.
  useEffect(() => {
    const unsub = useAnalytics.subscribe((s, prev) => {
      if (prev.enabled && !s.enabled) discardQueue();
    });
    return () => unsub();
  }, []);

  return null;
}
