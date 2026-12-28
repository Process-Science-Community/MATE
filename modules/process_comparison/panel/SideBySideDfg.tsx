"use client";

import { useMemo, type ReactNode } from "react";
import type { Edge } from "@xyflow/react";

import { formatNumber } from "@/lib/format";

import { DfgCanvas, STATUS_COLOR, activityNode, byWeight } from "./DiffDfgCanvas";
import type { DfgDiffData, DiffStatus } from "./types";

/** Render ONE log of the diff as a standalone single-log DFG (discovery style):
 *  keep the activities/edges present on that side and size edges by frequency.
 *  Two of these sit side by side so A and B can be read independently. */
export function SideBySideDfg({
  data,
  side,
  settings,
}: {
  data: DfgDiffData;
  side: "a" | "b";
  /** Popover body of the canvas control cluster (see `canvas-toolbar.tsx`). */
  settings?: ReactNode;
}) {
  const { nodes, edges } = useMemo(() => {
    // An element is on side A unless it's comparison-only, and vice versa.
    const onSide = (e: { status: DiffStatus }) => e.status !== (side === "a" ? "only_b" : "only_a");
    const freqOf = (e: { freq_a: number; freq_b: number }) => (side === "a" ? e.freq_a : e.freq_b);
    const color = side === "a" ? STATUS_COLOR.only_a : STATUS_COLOR.only_b;
    const kept = byWeight(data.edges.filter(onSide), freqOf);
    const maxFreq = Math.max(1, ...kept.slice(0, 1).map(freqOf));

    return {
      nodes: data.activities
        .filter(onSide)
        .map((a) => activityNode(a.id, a.label, formatNumber(freqOf(a)), color)),
      edges: kept.map((e): Edge => {
        const ratio = freqOf(e) / maxFreq;
        return {
          type: "elk",
          id: e.id,
          source: e.source,
          target: e.target,
          label: formatNumber(freqOf(e)),
          style: { stroke: color, strokeWidth: 1 + 2.5 * ratio, opacity: 0.45 + 0.55 * ratio },
        };
      }),
    };
  }, [data, side]);

  return (
    <DfgCanvas
      nodes={nodes}
      edges={edges}
      fitKey={`${data.baseline_log_id}-${data.other_log_id}-${nodes.length}-${edges.length}`}
      className="h-[min(520px,70vh)] w-full"
      settings={settings}
    />
  );
}
