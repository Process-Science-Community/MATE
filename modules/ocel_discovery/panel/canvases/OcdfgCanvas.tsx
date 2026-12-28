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
  CanvasSettingsSwitch,
} from "@/components/visualizations/canvases/shared/canvas-toolbar";
import { formatDuration, formatNumber } from "@/lib/format";
import { useVizSettings } from "@/lib/stores/visualization-settings";

import { ActivityNode, type ActivityNodeData } from "../nodes/activity-node";
import { OCDFG_MEASURE_LABELS, type OcdfgData, type OcdfgMeasure } from "../queries";

const nodeTypes = { activity: ActivityNode } as const;
const edgeTypes = { elk: ElkEdge } as const;

const OCDFG_MEASURES: OcdfgMeasure[] = ["unique_objects", "events", "total_objects"];

export type OcdfgMode = "frequency" | "performance";

/** Object-centric DFG for a single object type, rendered as a directed graph:
 *  activity nodes + directly-follows edges. In `frequency` mode edges are
 *  weighted/labelled by the selected measure (events / unique / total objects);
 *  in `performance` mode they are weighted/labelled by mean edge duration. */
export function OcdfgCanvas({ data }: { data: OcdfgData }) {
  const general = useVizSettings((s) => s.general);
  // View state lives in the canvas: every control belongs in its settings
  // popover (see `canvas-toolbar.tsx`), never in a bar above the canvas.
  const [ot, setOt] = useState<string | null>(null);
  const [measure, setMeasure] = useState<OcdfgMeasure>("unique_objects");
  const [mode, setMode] = useState<OcdfgMode>("frequency");
  const objectType = ot ?? data.object_types[0] ?? null;
  const graph = useMemo<ElkGraph | null>(() => {
    if (!objectType) return null;
    const otEdges = data.edges.filter((e) => e.object_type === objectType);
    const otStart = data.start_activities.filter((a) => a.object_type === objectType);
    const otEnd = data.end_activities.filter((a) => a.object_type === objectType);

    const startCount = new Map(otStart.map((a) => [a.activity, a[measure]]));
    const endCount = new Map(otEnd.map((a) => [a.activity, a[measure]]));

    const measureLabel = OCDFG_MEASURE_LABELS[measure].toLowerCase();
    // Per-edge weight: the selected frequency measure, or mean duration in
    // performance mode (slower edges read thicker). Mirrors pm4py's annotated
    // OC-DFG which can be drawn by frequency or by performance.
    const edgeWeight = (e: OcdfgData["edges"][number]): number =>
      mode === "performance" ? (e.perf_mean ?? 0) : e[measure];
    const edgeLabel = (e: OcdfgData["edges"][number]): string =>
      mode === "performance" ? formatDuration(e.perf_mean) : formatNumber(e[measure]);

    const maxWeight = Math.max(1, ...otEdges.map(edgeWeight));

    // Volume per activity = the busiest incident edge / start / end value, used
    // for the muted sub-line. The OC-DFG payload has no per-activity total.
    const flow = new Map<string, number>();
    const bump = (act: string, c: number) => flow.set(act, Math.max(flow.get(act) ?? 0, c));
    for (const e of otEdges) {
      bump(e.source, e[measure]);
      bump(e.target, e[measure]);
    }
    for (const a of otStart) bump(a.activity, a[measure]);
    for (const a of otEnd) bump(a.activity, a[measure]);

    const activityNames = new Set<string>(flow.keys());

    const localNodes: Node<ActivityNodeData>[] = [...activityNames].map((act) => ({
      id: act,
      type: "activity",
      position: { x: 0, y: 0 },
      data: {
        label: act,
        sub: `${formatNumber(flow.get(act) ?? 0)} ${measureLabel}`,
        isStart: startCount.has(act),
        isEnd: endCount.has(act),
        startCount: startCount.get(act),
        endCount: endCount.get(act),
        direction: "LR",
      },
    }));

    const localEdges: Edge[] = otEdges.map((e) => ({
      id: `${e.source}→${e.target}`,
      source: e.source,
      target: e.target,
      type: "elk",
      label: edgeLabel(e),
      labelStyle: { fill: "var(--muted-foreground)", fontSize: 10 },
      labelBgPadding: [4, 2] as [number, number],
      labelBgBorderRadius: 4,
      labelBgStyle: { fill: "var(--card)", stroke: "var(--border)", strokeWidth: 1 },
      style: {
        stroke: "var(--muted-foreground)",
        strokeWidth: 1 + (Math.log10(1 + edgeWeight(e)) / Math.log10(1 + maxWeight)) * 4,
      },
    }));

    return {
      nodes: localNodes,
      edges: localEdges,
      options: {
        edgeRouting: "ORTHOGONAL",
        nodeNode: 40,
        nodeNodeBetweenLayers: 90,
        nodeSize: { width: 200, height: 60 },
        pinNodeSize: true,
        // Straighter than the default, which averages four alignments into small steps.
        extra: { "elk.layered.nodePlacement.bk.fixedAlignment": "LEFTUP" },
      },
    };
  }, [data, objectType, measure, mode]);
  const elk = useElkGraph(graph);

  const settings = (
    <CanvasSettings>
      <CanvasSettingsSelect
        label="Object type"
        value={objectType ?? ""}
        onChange={setOt}
        options={data.object_types.map((t) => ({ value: t, label: t }))}
      />
      <CanvasSettingsSelect
        label="Measure"
        value={measure}
        onChange={setMeasure}
        disabled={mode === "performance"}
        options={OCDFG_MEASURES.map((m) => ({ value: m, label: OCDFG_MEASURE_LABELS[m] }))}
      />
      <CanvasSettingsSwitch
        label="Performance"
        checked={mode === "performance"}
        onChange={(on) => setMode(on ? "performance" : "frequency")}
        hint="Weight and label edges by mean duration instead of frequency"
      />
    </CanvasSettings>
  );

  if (elk.error)
    return (
      <CanvasMessage settings={settings} busy={elk.laying}>
        <PanelError error={elk.error} what="the OC-DFG" onRetry={elk.retry} />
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
