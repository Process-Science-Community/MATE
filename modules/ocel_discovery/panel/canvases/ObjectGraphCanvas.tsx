"use client";

import { useMemo, type ReactNode } from "react";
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
import { formatNumber } from "@/lib/format";
import { useVizSettings } from "@/lib/stores/visualization-settings";

import { ObjectTypeNode, type ObjectTypeNodeData } from "../nodes/object-type-node";
import type { ObjectGraphData } from "../queries";

const nodeTypes = { objectType: ObjectTypeNode } as const;
const edgeTypes = { elk: ElkEdge } as const;

/** Object-type-level relation graph: nodes are object types (with their object
 *  counts), edges are the number of distinct object pairs relating two types.
 *  Directed for descendants / inheritance; undirected (no arrowheads) for
 *  interaction / co-birth / co-death. */
export function ObjectGraphCanvas({
  data,
  settings,
  busy,
}: {
  data: ObjectGraphData;
  /** The relation choice. The panel owns it, because it drives the fetch. */
  settings: ReactNode;
  /** The next relation is being computed while this one stays on screen. */
  busy?: boolean;
}) {
  const general = useVizSettings((s) => s.general);
  const graph = useMemo<ElkGraph | null>(() => {
    const localNodes: Node<ObjectTypeNodeData>[] = data.object_types.map((t) => ({
      id: t.type,
      type: "objectType",
      position: { x: 0, y: 0 },
      data: { label: t.type, count: t.count, intraCount: t.intra_count, direction: "LR" },
    }));

    const maxCount = Math.max(1, ...data.edges.map((e) => e.count));

    const localEdges: Edge[] = data.edges.map((e) => ({
      id: `${e.source}→${e.target}`,
      source: e.source,
      target: e.target,
      type: "elk",
      label: formatNumber(e.count),
      labelStyle: { fill: "var(--muted-foreground)", fontSize: 10 },
      labelBgPadding: [4, 2] as [number, number],
      labelBgBorderRadius: 4,
      labelBgStyle: { fill: "var(--card)", stroke: "var(--border)", strokeWidth: 1 },
      style: {
        stroke: "var(--muted-foreground)",
        strokeWidth: 1 + (Math.log10(1 + e.count) / Math.log10(1 + maxCount)) * 4,
      },
      data: { arrow: e.directed },
    }));

    return {
      nodes: localNodes,
      edges: localEdges,
      options: {
        edgeRouting: "ORTHOGONAL",
        nodeNode: 40,
        nodeNodeBetweenLayers: 110,
        nodeSize: { width: 170, height: 56 },
        pinNodeSize: true,
        // Straighter than the default, which averages four alignments into small steps.
        extra: { "elk.layered.nodePlacement.bk.fixedAlignment": "LEFTUP" },
      },
    };
  }, [data]);
  const elk = useElkGraph(graph);

  if (elk.error)
    return (
      <CanvasMessage settings={settings} busy={elk.laying}>
        <PanelError error={elk.error} what="the object graph" onRetry={elk.retry} />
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
      busy={busy || elk.laying}
      settings={settings}
      onReset={elk.reset}
      onNodesChange={elk.onNodesChange}
      onEdgesChange={elk.onEdgesChange}
    />
  );
}
