"use client";

import { useMemo, useState } from "react";
import type { Edge, Node } from "@xyflow/react";

import { PanelError } from "@/components/module-panel";
import {
  CanvasMessage,
  CanvasShell,
  ElkEdge,
  useElkGraph,
  type ElkGraph,
} from "@/components/visualizations/canvases/shared/canvas-shell";
import { CanvasLayoutSkeleton } from "@/components/visualizations/canvases/shared/canvas-skeleton";
import {
  CanvasSettings,
  CanvasSettingsSelect,
} from "@/components/visualizations/canvases/shared/canvas-toolbar";
import { EmptyState } from "@/components/empty-state";
import { Workflow } from "lucide-react";
import { useVizSettings } from "@/lib/stores/visualization-settings";

import { PlaceNode } from "../nodes/place-node";
import { TransitionNode } from "../nodes/transition-node";
import type { OcpnData } from "../queries";

const nodeTypes = { place: PlaceNode, transition: TransitionNode } as const;
const edgeTypes = { elk: ElkEdge } as const;
const PLACE_SIZE = { width: 36, height: 36 };
const SILENT_SIZE = { width: 48, height: 28 };

function sizeOf(node: Node) {
  if (node.type === "place") return PLACE_SIZE;
  if (node.data.silent) return SILENT_SIZE;
  // Wide enough for the name; a very long one is cut and shown on hover.
  const width = String(node.data.label).length * 8 + 28;
  return { width: Math.min(Math.max(width, 120), 240), height: 36 };
}

/** Object-centric Petri net for a single object type: places (circles),
 *  transitions (activity boxes, silent ones dark), and arcs. Variable arcs –
 *  where an activity consumes / produces a variable number of objects – are
 *  drawn thicker, mirroring pm4py's own OCPN visualiser. */
export function OcpnCanvas({ data }: { data: OcpnData }) {
  const general = useVizSettings((s) => s.general);
  // The object-type picker is a canvas control – it lives in the settings
  // popover, so switching types keeps the popover open.
  const [ot, setOt] = useState<string | null>(null);
  const objectType = ot ?? data.object_types[0] ?? null;
  const net = data.nets.find((n) => n.object_type === objectType) ?? null;
  const empty = !net || net.places.length === 0;
  const graph = useMemo<ElkGraph | null>(() => {
    if (!net) return null;
    const placeNodes: Node[] = net.places.map((p) => ({
      id: p.id,
      type: "place",
      position: { x: 0, y: 0 },
      data: {
        label: p.label,
        isInitial: p.is_initial,
        isFinal: p.is_final,
        direction: "LR",
      },
    }));

    const transitionNodes: Node[] = net.transitions.map((t) => ({
      id: t.id,
      type: "transition",
      position: { x: 0, y: 0 },
      data: {
        label: t.silent ? "τ" : t.label,
        silent: t.silent,
        direction: "LR",
      },
    }));

    const localEdges: Edge[] = net.arcs.map((arc) => ({
      id: arc.id,
      source: arc.source,
      target: arc.target,
      type: "elk",
      style: {
        stroke: "var(--muted-foreground)",
        strokeWidth: arc.variable ? 3 : 1.5,
      },
    }));

    return {
      nodes: [...placeNodes, ...transitionNodes],
      edges: localEdges,
      options: {
        edgeRouting: "ORTHOGONAL",
        nodeNode: 28,
        nodeNodeBetweenLayers: 80,
        nodeSize: sizeOf,
        pinNodeSize: true,
      },
    };
  }, [net]);
  const elk = useElkGraph(graph);

  const settings = (
    <CanvasSettings>
      <CanvasSettingsSelect
        label="Object type"
        value={objectType ?? ""}
        onChange={setOt}
        options={data.object_types.map((t) => ({ value: t, label: t }))}
      />
    </CanvasSettings>
  );

  // No net for this type: keep the shell (and its picker) mounted and state
  // the reason over an empty canvas instead of swapping in a bare error card.
  if (empty)
    return (
      <CanvasMessage settings={settings}>
        <EmptyState
          icon={Workflow}
          title="No Petri net for this object type"
          description="Too few events to mine a model. Pick another object type in the canvas settings."
        />
      </CanvasMessage>
    );
  if (elk.error)
    return (
      <CanvasMessage settings={settings} busy={elk.laying}>
        <PanelError error={elk.error} what="the OC Petri net" onRetry={elk.retry} />
      </CanvasMessage>
    );
  if (elk.version === 0) return <CanvasLayoutSkeleton />;
  return (
    <CanvasShell
      nodes={elk.nodes}
      edges={elk.edges}
      nodeTypes={nodeTypes}
      edgeTypes={edgeTypes}
      fitViewKey={elk.version}
      miniMap={general.showMinimap}
      showGrid={general.showGrid}
      busy={elk.laying}
      settings={settings}
      onReset={elk.reset}
      onNodesChange={elk.onNodesChange}
      onEdgesChange={elk.onEdgesChange}
    />
  );
}
