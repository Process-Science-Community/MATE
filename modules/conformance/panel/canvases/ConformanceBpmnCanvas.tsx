"use client";

// bpmn-js CSS is loaded by the host app (apps/web), not imported here - the
// module bundler (esbuild) has no loaders for the font assets the BPMN font CSS
// references. See apps/web/app/layout.tsx.

import { useEffect, useRef, useState, type ReactNode } from "react";
import { AlertTriangle } from "lucide-react";

import { EmptyState } from "@/components/empty-state";
import {
  fitBpmnViewport,
  useCanvasIdleVisibility,
  useFullscreen,
} from "@/components/visualizations/canvases/shared/canvas-controls";
import { CanvasControlCluster } from "@/components/visualizations/canvases/shared/canvas-toolbar";

// bpmn-js / bpmn-auto-layout are bundled straight into this panel - they are
// intentionally NOT in runtime-externals.json. The host runs `next dev --turbo`,
// and Turbopack mis-bundles bpmn-moddle so its parser stops recognising the
// `bpmn:Definitions` root: every importXML/layoutProcess then fails with
// "failed to parse document as <bpmn:Definitions>" on valid BPMN. esbuild (this
// panel's bundler) handles bpmn-moddle correctly, so we bundle here and never
// touch the host copy. Do NOT re-externalise these to "share" the host instance.
//
// NavigatedViewer is the strictly view-only bpmn-js entry: pan + scroll-zoom,
// NO editing services.
import NavigatedViewer from "bpmn-js/lib/NavigatedViewer";
import { layoutProcess } from "bpmn-auto-layout";
// diagram-js-minimap ships JS only (no d.ts); esbuild bundles it like bpmn-js.
// Its CSS is imported by apps/web/app/layout.tsx.
import minimapModule from "diagram-js-minimap";

import {
  applyConformanceOverlay,
  buildDeviationMaps,
  injectConformanceStyles,
  BPMN_THEME_COLORS,
  type BpmnModelerLike,
} from "../conformance-decorate";
import type { PerActivityDeviation } from "../types";

const BPMN_NS = "http://www.omg.org/spec/BPMN/20100524/MODEL";
const DC_NS = "http://www.omg.org/spec/DD/20100524/DC";

/**
 * The model with coordinates. A model that has its own keeps them: `layoutProcess` draws only
 * the first process, so pools and their second process would be lost. Exporters without a layout
 * write every shape at the same place, which counts as none.
 */
async function ensureLayout(xml: string): Promise<string> {
  const doc = new DOMParser().parseFromString(xml, "application/xml");
  const places = [...doc.getElementsByTagNameNS(DC_NS, "Bounds")].map(
    (b) => `${b.getAttribute("x")},${b.getAttribute("y")}`,
  );
  if (new Set(places).size > 1) return xml;

  // `incoming`/`outgoing` are optional in BPMN, but the layout follows only them: without them
  // it stacks the tasks in one column and draws no arrow.
  const byId = new Map([...doc.querySelectorAll("[id]")].map((el) => [el.id, el]));
  for (const flow of doc.getElementsByTagNameNS(BPMN_NS, "sequenceFlow")) {
    for (const [tag, end] of [
      ["outgoing", flow.getAttribute("sourceRef")],
      ["incoming", flow.getAttribute("targetRef")],
    ] as const) {
      const node = byId.get(end ?? "");
      if (
        !node ||
        [...node.children].some((c) => c.localName === tag && c.textContent?.trim() === flow.id)
      )
        continue;
      const ref = doc.createElementNS(BPMN_NS, node.prefix ? `${node.prefix}:${tag}` : tag);
      ref.textContent = flow.id;
      node.append(ref);
    }
  }
  try {
    return await layoutProcess(new XMLSerializer().serializeToString(doc));
  } catch {
    return xml;
  }
}

export interface ConformanceDecor {
  heatmap: boolean;
  labels: boolean;
  alignments: boolean;
}

export interface ConformanceBpmnCanvasProps {
  /** Initial BPMN XML. Updates after mount are ignored - re-mount via a `key`. */
  xml: string;
  perActivity: PerActivityDeviation[];
  decor: ConformanceDecor;
  /** Settings-popover body for the canvas control cluster (see
   *  `canvas-toolbar.tsx`). Every canvas keeps its controls in here. */
  settings?: ReactNode;
}

type ModelerHandle = BpmnModelerLike & {
  destroy: () => void;
  importXML: (xml: string) => Promise<unknown>;
};

// The default export of a `lazy()` import: see `../index.tsx`.
export default function ConformanceBpmnCanvas({
  xml,
  perActivity,
  decor,
  settings,
}: ConformanceBpmnCanvasProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const modelerRef = useRef<ModelerHandle | null>(null);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const rootRef = useRef<HTMLDivElement>(null);
  const { isFullscreen, toggle: toggleFullscreen } = useFullscreen(rootRef);
  // Minimap hidden by default; fades in only while the user pans/zooms.
  const { visible: minimapVisible, notifyActivity } = useCanvasIdleVisibility({
    idleMs: 1200,
  });

  useEffect(() => {
    injectConformanceStyles();
    const container = containerRef.current;
    if (!container) return;

    let modeler: ModelerHandle | null = null;
    let cancelled = false;

    (async () => {
      modeler = new NavigatedViewer({
        container,
        additionalModules: [minimapModule],
        bpmnRenderer: BPMN_THEME_COLORS,
      }) as unknown as ModelerHandle;
      try {
        const laidOut = await ensureLayout(xml);
        if (cancelled || !modeler) return;
        await modeler.importXML(laidOut);
        const canvas = modeler.get<{
          zoom: (scale?: number | string, center?: string) => number;
        }>("canvas");
        fitBpmnViewport(canvas);
        // Open the minimap (visibility driven via the `ff-minimap-hidden`
        // opacity class) and pump interaction activity on viewbox change.
        try {
          modeler.get<{ open: () => void }>("minimap").open();
          modeler
            .get<{ on: (e: string, cb: () => void) => void }>("eventBus")
            .on("canvas.viewbox.changed", () => notifyActivity());
        } catch {
          /* minimap is best-effort – never block the canvas on it */
        }
      } catch (err) {
        console.error("ConformanceBpmnCanvas: importXML failed", err);
        if (!cancelled) setError((err as Error)?.message ?? "Failed to render BPMN");
        return;
      }
      modelerRef.current = modeler;
      setReady(true);
    })();

    return () => {
      cancelled = true;
      modelerRef.current = null;
      setReady(false);
      try {
        modeler?.destroy();
      } catch {
        /* ignore - destroy can throw if import never completed */
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Re-apply the deviation overlay whenever the data or toggles change.
  useEffect(() => {
    const modeler = modelerRef.current;
    if (!ready || !modeler) return;
    try {
      applyConformanceOverlay(modeler, {
        maps: buildDeviationMaps(perActivity),
        ...decor,
      });
    } catch (err) {
      console.error("ConformanceBpmnCanvas: applyConformanceOverlay failed", err);
    }
  }, [ready, perActivity, decor]);

  // Re-fit on fullscreen enter/exit (the viewport just resized). Skip mount.
  const didMountFs = useRef(false);
  useEffect(() => {
    if (!didMountFs.current) {
      didMountFs.current = true;
      return;
    }
    const id = requestAnimationFrame(() => {
      const canvas = modelerRef.current?.get<{
        zoom: (scale?: number | string, center?: string) => number;
      }>("canvas");
      if (canvas) fitBpmnViewport(canvas);
    });
    return () => cancelAnimationFrame(id);
  }, [isFullscreen]);

  // Opacity gate for the minimap – toggled by interaction activity.
  useEffect(() => {
    containerRef.current
      ?.querySelector(".djs-minimap")
      ?.classList.toggle("ff-minimap-hidden", !minimapVisible);
  }, [minimapVisible, ready]);

  const zoomBy = (factor: number) => {
    const modeler = modelerRef.current;
    if (!modeler) return;
    const canvas = modeler.get<{
      zoom: (m?: number | string, c?: string) => number;
    }>("canvas");
    const current = canvas.zoom();
    canvas.zoom(typeof current === "number" ? current * factor : "fit-viewport", "auto");
  };
  const fit = () => {
    const canvas = modelerRef.current?.get<{
      zoom: (scale?: number | string, center?: string) => number;
    }>("canvas");
    if (canvas) fitBpmnViewport(canvas);
  };

  if (error) {
    return <EmptyState icon={AlertTriangle} title="Could not render BPMN" description={error} />;
  }

  return (
    <div
      ref={rootRef}
      className={`relative h-full w-full${isFullscreen ? " bg-background" : ""}`}
      onWheelCapture={notifyActivity}
      onPointerDownCapture={notifyActivity}
    >
      <div ref={containerRef} className="h-full w-full" />
      {/* Same cluster as every React-Flow canvas – top-right, minimap owns
          bottom-right. Never hand-roll this pill. */}
      <CanvasControlCluster
        onZoomIn={() => zoomBy(1.2)}
        onZoomOut={() => zoomBy(1 / 1.2)}
        onFit={fit}
        isFullscreen={isFullscreen}
        onToggleFullscreen={toggleFullscreen}
        settings={settings}
      />
    </div>
  );
}
