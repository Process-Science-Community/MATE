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
import { Skeleton } from "@/components/ui/skeleton";
import { formatNumber } from "@/lib/format";
import { useVizSettings } from "@/lib/stores/visualization-settings";

import type { DfgDiffData, DiffStatus } from "./types";

export type DfgColorMode = "presence" | "delta";

// Presence palette: baseline-only blue, comparison-only amber, shared neutral.
// Single source of truth for the canvas + the legend in index.tsx.
export const STATUS_COLOR: Record<DiffStatus, string> = {
  shared: "var(--muted-foreground)",
  only_a: "rgb(37, 99, 235)", // blue-600 – baseline
  only_b: "rgb(217, 119, 6)", // amber-600 – comparison
};

// Delta palette: green = more / only in B, red = less / only in A, neutral = flat.
export const DELTA_COLOR = {
  up: "rgb(22, 163, 74)", // green-600
  down: "rgb(220, 38, 38)", // red-600
  same: "var(--muted-foreground)",
};

/** Edge/node colour for the chosen mode. In delta mode a *shared* element is
 *  green when it grew (freq_b > freq_a), red when it shrank, neutral when flat. */
function colorFor(mode: DfgColorMode, status: DiffStatus, fa: number, fb: number): string {
  if (mode === "presence") return STATUS_COLOR[status];
  if (status === "only_b") return DELTA_COLOR.up;
  if (status === "only_a") return DELTA_COLOR.down;
  if (fb > fa) return DELTA_COLOR.up;
  if (fb < fa) return DELTA_COLOR.down;
  return DELTA_COLOR.same;
}

/** ` (Δ+3)` / ` (Δ-3)` suffix for shared elements in delta mode; empty otherwise. */
function deltaSuffix(mode: DfgColorMode, status: DiffStatus, fa: number, fb: number): string {
  if (mode !== "delta" || status !== "shared") return "";
  const d = fb - fa;
  if (d === 0) return "";
  return ` (Δ${d > 0 ? "+" : ""}${formatNumber(d)})`;
}

const NODE_W = 200;
const NODE_H = 56;

const edgeTypes = { elk: ElkEdge };
const LAYOUT: ElkGraph["options"] = {
  direction: "DOWN",
  nodeNode: 50,
  nodeNodeBetweenLayers: 70,
  // Half a label, so that no activity covers the count of a connection beside it.
  extra: { "elk.spacing.edgeNode": "50" },
  nodeSize: { width: NODE_W, height: NODE_H },
};

/** The heaviest first, as `DfgCanvas` wants its edges. */
export function byWeight<T>(items: T[], weight: (item: T) => number): T[] {
  return [...items].sort((a, b) => weight(b) - weight(a));
}

/** A box of the map: the activity's name over its count. */
export function activityNode(id: string, name: string, count: string, color: string): Node {
  return {
    id,
    position: { x: 0, y: 0 },
    data: {
      label: (
        <div className="flex flex-col items-center gap-0.5 px-1 text-center" title={name}>
          <span className="truncate text-xs font-medium" style={{ maxWidth: NODE_W - 24 }}>
            {name}
          </span>
          <span className="text-[10px] text-muted-foreground tabular-nums">{count}</span>
        </div>
      ),
    },
    style: {
      width: NODE_W,
      height: NODE_H,
      borderRadius: 8,
      border: `2px solid ${color}`,
      background: "var(--card)",
      color: "var(--foreground)",
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
    },
  };
}

/** With more connections per activity than this, routing each one blows the map up to ten screens. */
const DENSE = 3;

/**
 * The connections the arrangement follows, and the rest. In a dense map these are the most
 * frequent one into and out of each activity, so that the main flow runs top to bottom.
 */
export function mainFlow<E extends Pick<Edge, "source" | "target">>(
  activities: number,
  strongestFirst: E[],
): [E[], E[]] {
  if (strongestFirst.length <= activities * DENSE) return [strongestFirst, []];
  const left = new Set<string>();
  const entered = new Set<string>();
  const main: E[] = [];
  const rest: E[] = [];
  for (const e of strongestFirst) {
    const loop = e.source === e.target;
    if (!loop && left.has(e.source) && entered.has(e.target)) {
      rest.push(e);
      continue;
    }
    main.push(e);
    if (loop) continue;
    left.add(e.source);
    entered.add(e.target);
  }
  return [main, rest];
}

/** Arranges and draws one map. Memoize `nodes` and `edges`: new ones are arranged again. */
export function DfgCanvas({
  nodes,
  edges,
  fitKey,
  className,
  settings,
}: {
  nodes: Node[];
  /** The most frequent first. */
  edges: Edge[];
  /** Another value brings the whole map into view. */
  fitKey: string;
  className: string;
  settings?: ReactNode;
}) {
  const general = useVizSettings((s) => s.general);
  const [graph, rest] = useMemo<[ElkGraph, Edge[]]>(() => {
    const [main, others] = mainFlow(nodes.length, edges);
    // Fainter than the main flow, and still by frequency where the caller draws them so.
    const faint = others.map((e) => ({
      ...e,
      style: { ...e.style, opacity: 0.35 * Number(e.style?.opacity ?? 1) },
    }));
    return [{ nodes, edges: main, options: LAYOUT }, faint];
  }, [nodes, edges]);
  const elk = useElkGraph(graph);
  // Without a route from the layout an edge is a curve. The main flow is drawn on top.
  const drawn = useMemo(() => [...rest, ...elk.edges], [rest, elk.edges]);

  if (elk.error) {
    return (
      <CanvasMessage settings={settings} busy={elk.laying}>
        <PanelError error={elk.error} what="the process map" onRetry={elk.retry} />
      </CanvasMessage>
    );
  }
  if (elk.version === 0) return <Skeleton className={className} />;
  return (
    <CanvasShell
      nodes={elk.nodes}
      edges={drawn}
      edgeTypes={edgeTypes}
      className={`${className} overflow-hidden rounded-xl border bg-card`}
      fitViewKey={fitKey}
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

export function DiffDfgCanvas({
  data,
  mode,
  settings,
}: {
  data: DfgDiffData;
  mode: DfgColorMode;
  /** Popover body of the canvas control cluster (see `canvas-toolbar.tsx`) –
   *  where the layout / colour-mode switches live. */
  settings?: ReactNode;
}) {
  const { nodes, edges } = useMemo(() => {
    const maxFreq = data.edges.reduce((m, e) => Math.max(m, e.freq_a, e.freq_b), 1);
    const change = (e: { status: DiffStatus; freq_a: number; freq_b: number }) =>
      `${formatNumber(e.freq_a)} → ${formatNumber(e.freq_b)}${deltaSuffix(mode, e.status, e.freq_a, e.freq_b)}`;
    return {
      nodes: data.activities.map((a) =>
        activityNode(
          a.id,
          a.label,
          a.status === "shared"
            ? change(a)
            : a.status === "only_a"
              ? `${formatNumber(a.freq_a)} · baseline only`
              : `${formatNumber(a.freq_b)} · comparison only`,
          colorFor(mode, a.status, a.freq_a, a.freq_b),
        ),
      ),
      edges: byWeight(data.edges, (e) => Math.max(e.freq_a, e.freq_b)).map((e): Edge => {
        const weight = Math.max(e.freq_a, e.freq_b);
        return {
          type: "elk",
          id: e.id,
          source: e.source,
          target: e.target,
          label: e.status === "shared" ? change(e) : formatNumber(weight),
          style: {
            stroke: colorFor(mode, e.status, e.freq_a, e.freq_b),
            strokeWidth: 1 + 2.5 * (weight / maxFreq),
            strokeDasharray: e.status === "shared" ? undefined : "6 4",
          },
        };
      }),
    };
  }, [data, mode]);

  return (
    <DfgCanvas
      nodes={nodes}
      edges={edges}
      fitKey={`${data.baseline_log_id}-${data.other_log_id}-${nodes.length}-${edges.length}`}
      className="h-[min(640px,70vh)] w-full"
      settings={settings}
    />
  );
}
