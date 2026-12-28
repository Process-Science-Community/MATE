"use client";

import { memo, useEffect, useMemo, useRef, useState } from "react";

import { SelectField } from "@/components/module-panel";

import { periodDistances } from "./geodesic";

const MARGIN = 100;
const UNREACHABLE = "#9ca3af";
// Hundreds of periods to choose from: only a new choice may render the list again.
const PeriodField = memo(SelectField);

export default function DistanceHeatmap({
  ids,
  nodes,
  edges,
  timeColor,
}: {
  ids: string[];
  nodes: { id: string; members: string[] }[];
  edges: { source: string; target: string }[];
  timeColor: (fraction: number) => string;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const distances = useMemo(() => periodDistances(ids, nodes, edges), [ids, nodes, edges]);
  const options = useMemo(() => ids.map((id, i) => ({ value: String(i), label: id })), [ids]);
  const [source, setSource] = useState("0");
  const [target, setTarget] = useState("0");
  const [hovered, setHovered] = useState<string | null>(null);
  const [row, col] = (hovered ?? `${source},${target}`).split(",").map(Number);
  const max = useMemo(
    () => distances.reduce((m, r) => r.reduce((n, d) => (Number.isFinite(d) ? Math.max(n, d) : n), m), 0),
    [distances],
  );
  const cell = Math.max(1, Math.min(36, Math.floor(640 / ids.length)));
  const side = ids.length * cell + MARGIN + 10;

  useEffect(() => {
    const ctx = canvas.current?.getContext("2d");
    if (!ctx) return;
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, side, side);
    ctx.font = "11px sans-serif";
    ctx.lineJoin = "round";
    distances.forEach((r, i) =>
      r.forEach((d, j) => {
        ctx.fillStyle = Number.isFinite(d) ? timeColor(d / Math.max(1, max)) : UNREACHABLE;
        ctx.fillRect(MARGIN + j * cell, MARGIN + i * cell, cell, cell);
        if (cell < 24) return;
        const text = Number.isFinite(d) ? String(d) : "∞";
        const [x, y] = [MARGIN + (j + 0.5) * cell, MARGIN + (i + 0.5) * cell + 4];
        ctx.fillStyle = "white";
        ctx.strokeStyle = "#111827";
        ctx.lineWidth = 3;
        ctx.textAlign = "center";
        ctx.strokeText(text, x, y);
        ctx.fillText(text, x, y);
      }),
    );
    ctx.fillStyle = "#111827";
    const stride = Math.max(1, Math.ceil(24 / cell));
    ids.forEach((id, i) => {
      const beforeLast = ids.length - 1 - i;
      if (beforeLast > 0 && (i % stride !== 0 || beforeLast < stride)) return;
      const middle = MARGIN + (i + 0.5) * cell;
      ctx.textAlign = "right";
      ctx.fillText(id, MARGIN - 8, middle + 4);
      ctx.save();
      ctx.translate(middle + 4, MARGIN - 8);
      ctx.rotate(-Math.PI / 2);
      ctx.textAlign = "left";
      ctx.fillText(id, 0, 0);
      ctx.restore();
    });
  }, [distances, ids, cell, side, max, timeColor]);

  const value = distances[row][col];
  return (
    <div className="space-y-4">
      <p className="max-w-prose text-xs text-muted-foreground">
        Each cell is the shortest directed path, counted in arrows, from the state of the source period
        (row) to the state of the destination period (column). Periods in the same state have distance 0.
        Dates are period starts (UTC); periods with no recorded patterns are left out.
      </p>
      <div className="flex flex-wrap items-end gap-4">
        <PeriodField label="Source period" value={source} options={options} onChange={setSource} />
        <PeriodField label="Destination period" value={target} options={options} onChange={setTarget} />
        <output className="flex min-h-9 items-center text-sm font-medium tabular-nums">
          {ids[row]} → {ids[col]}: {Number.isFinite(value) ? `${value} ${value === 1 ? "arrow" : "arrows"}` : "∞ (unreachable)"}
        </output>
      </div>
      <div className="overflow-auto rounded-md border bg-white">
        <canvas
          ref={canvas}
          width={side}
          height={side}
          role="img"
          aria-label="Directed time-to-time distance heatmap. Use the source and destination selectors to read any value."
          onMouseMove={(e) => {
            const rect = e.currentTarget.getBoundingClientRect();
            const c = Math.floor((((e.clientX - rect.left) * side) / rect.width - MARGIN) / cell);
            const r = Math.floor((((e.clientY - rect.top) * side) / rect.height - MARGIN) / cell);
            const inside = r >= 0 && c >= 0 && r < ids.length && c < ids.length;
            setHovered(inside ? `${r},${c}` : null);
          }}
          onMouseLeave={() => setHovered(null)}
        />
      </div>
      <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
        <span>0</span>
        <div
          className="h-3 min-w-40 flex-1 rounded-full"
          style={{
            background: `linear-gradient(to right, ${Array.from({ length: 21 }, (_, i) => timeColor(i / 20)).join(", ")})`,
          }}
        />
        <span>
          {max} {max === 1 ? "arrow" : "arrows"}
        </span>
        <span className="inline-block h-3 w-5 rounded-sm" style={{ background: UNREACHABLE }} />
        <span>∞ Unreachable</span>
      </div>
    </div>
  );
}
