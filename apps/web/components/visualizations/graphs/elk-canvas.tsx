"use client";

import { useMemo } from "react";
import type { Edge, Node } from "@xyflow/react";

import { VizEmpty } from "@/components/visualizations/viz-shell";
import { CanvasShell, useElkGraph } from "@/components/visualizations/canvases/shared/canvas-shell";

export type FlowDirection = "LR" | "TB";

/** The cards draw their own curves, so the room the shared layout keeps for routed edges is only
 * height (a quarter more on a dense map). These are ELK's defaults. */
const NO_ROUTES = {
  "elk.layered.feedbackEdges": "false",
  "elk.spacing.edgeEdge": "10",
  "elk.spacing.edgeNode": "10",
  "elk.layered.spacing.edgeEdgeBetweenLayers": "10",
  "elk.layered.spacing.edgeNodeBetweenLayers": "10",
};

const px = (v: unknown, fallback: number): number => (typeof v === "number" ? v : fallback);

/** Read-only node-link canvas: ELK layered layout of pre-styled React Flow
 * nodes (size from `style.width/height`), drawn in the shared CanvasShell.
 * Callers memoize `nodes`/`edges`; the layout reruns only when they change. */
export function ElkCanvas({
  nodes,
  edges,
  direction = "LR",
}: {
  nodes: Node[];
  edges: Edge[];
  direction?: FlowDirection;
}) {
  const graph = useMemo(() => {
    const ids = new Set(nodes.map((n) => n.id));
    return {
      nodes,
      edges: edges.filter((e) => ids.has(e.source) && ids.has(e.target)),
      options: {
        direction: direction === "TB" ? ("DOWN" as const) : ("RIGHT" as const),
        nodeNode: 28,
        nodeNodeBetweenLayers: 40,
        extra: NO_ROUTES,
        nodeSize: (n: Node) => ({ width: px(n.style?.width, 160), height: px(n.style?.height, 40) }),
      },
    };
  }, [nodes, edges, direction]);
  const elk = useElkGraph(graph);

  if (elk.error) return <VizEmpty message="Could not lay out this graph." />;
  if (elk.version === 0) return <VizEmpty message="Laying out…" />;
  return (
    <CanvasShell
      nodes={elk.nodes}
      edges={elk.edges}
      // Read-only: hide the connection handle dots.
      className="h-full w-full overflow-hidden [&_.react-flow__handle]:opacity-0"
      // A card-sized canvas has no room for the minimap; it would cover the graph.
      miniMap={false}
      // Not `version`: the same graph fetched again must not move the view.
      fitViewKey={`${elk.nodes.length}-${elk.edges.length}-${elk.nodes[0]?.sourcePosition}`}
    />
  );
}
