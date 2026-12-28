"use client";

import { memo, useCallback, useEffect, useMemo, useRef, useState, type PointerEvent } from "react";

import { Button } from "@/components/ui/button";
import {
  CanvasBusyChip,
  CanvasControlCluster,
  CanvasSettings,
  CanvasSettingsActions,
  CanvasSettingsSelect,
  CanvasSettingsSlider,
  CanvasSettingsSwitch,
} from "@/components/visualizations/canvases/shared/canvas-toolbar";
import { useFullscreen } from "@/components/visualizations/canvases/shared/canvas-controls";
import { cn } from "@/lib/cn";

import type { Result, StateNode } from "./index";
import { type Layout, type Point, statePositions } from "./layouts";
import { type Palette, PALETTES, timeColor } from "./palette";

const LAYOUTS: { value: Layout; label: string }[] = [
  { value: "circular", label: "Circular" },
  { value: "grid", label: "Grid" },
  { value: "timeline", label: "Timeline" },
  { value: "kk", label: "Kamada–Kawai (KK)" },
  { value: "spring", label: "Spring (Fruchterman–Reingold)" },
];

const WIDTH = 880;
const HEIGHT = 540;
const HOME = { zoom: 0.39, x: 0, y: 0 };
const round = (v: number) => String(Math.round(v));

/** The states as circles, their connections as arrows; drag, pan, zoom. */
export function StateMap({
  result,
  busy,
  selectedId,
  onSelect,
  palette,
  onPalette,
}: {
  result: Result;
  busy: boolean;
  selectedId: string | null;
  onSelect: (state: StateNode) => void;
  palette: Palette;
  onPalette: (palette: Palette) => void;
}) {
  const frame = useRef<HTMLDivElement>(null);
  const { isFullscreen, toggle } = useFullscreen(frame);
  const [layout, setLayout] = useState<Layout>("spring");
  const [spacing, setSpacing] = useState(3);
  const [minRadius, setMinRadius] = useState(7);
  const [maxRadius, setMaxRadius] = useState(20);
  const [arrowSize, setArrowSize] = useState(9);
  const [showIds, setShowIds] = useState(false);
  const [view, setView] = useState(HOME);
  const [moved, setMoved] = useState<Record<string, Point>>({});
  const gesture = useRef<{ id: string | null; from: Point; origin: Point } | null>(null);

  const resetView = useCallback(() => {
    setView(HOME);
    setMoved({});
  }, []);
  useEffect(resetView, [result, resetView]);

  const first = Date.parse(result.periods[0]);
  const last = Date.parse(result.periods[result.periods.length - 1]);
  const dateLabel = (fraction: number) =>
    new Date(first + fraction * (last - first)).toISOString().slice(0, 10);

  const base = useMemo(() => statePositions(result, layout), [result, layout]);
  const positions = useMemo(
    () =>
      new Map(
        [...base].map(([id, p]) => [
          id,
          moved[id] ?? {
            x: WIDTH / 2 + (p.x - WIDTH / 2) * spacing,
            y: HEIGHT / 2 + (p.y - HEIGHT / 2) * spacing,
          },
        ]),
      ),
    [base, moved, spacing],
  );
  const sizes = useMemo(() => {
    const counts = result.nodes.map((n) => n.size);
    return { min: Math.min(...counts), max: Math.max(...counts) };
  }, [result]);
  const radii = useMemo(
    () =>
      new Map(
        result.nodes.map((n) => {
          const fraction = sizes.max === sizes.min ? 0 : (n.size - sizes.min) / (sizes.max - sizes.min);
          // Between the limits the area grows with the count, not the radius.
          return [n.id, Math.sqrt(minRadius ** 2 + fraction * (maxRadius ** 2 - minRadius ** 2))];
        }),
      ),
    [result, sizes, minRadius, maxRadius],
  );

  function fitView() {
    const points = [...positions.values()];
    const xs = points.map((p) => p.x);
    const ys = points.map((p) => p.y);
    const pad = maxRadius + 15;
    const [left, right] = [Math.min(...xs) - pad, Math.max(...xs) + pad];
    const [top, bottom] = [Math.min(...ys) - pad, Math.max(...ys) + pad];
    const zoom = Math.min(1, WIDTH / (right - left), HEIGHT / (bottom - top));
    setView({
      zoom,
      x: (WIDTH / 2 - (left + right) / 2) * zoom,
      y: (HEIGHT / 2 - (top + bottom) / 2) * zoom,
    });
  }

  const at = (e: PointerEvent<SVGSVGElement>): Point =>
    new DOMPoint(e.clientX, e.clientY).matrixTransform(e.currentTarget.getScreenCTM()!.inverse());

  return (
    <div ref={frame} className="relative flex flex-col gap-3 overflow-auto rounded-md border bg-background">
      <CanvasControlCluster
        onZoomIn={() => setView((v) => ({ ...v, zoom: Math.min(4, v.zoom * 1.25) }))}
        onZoomOut={() => setView((v) => ({ ...v, zoom: Math.max(0.25, v.zoom / 1.25) }))}
        onFit={fitView}
        onReset={resetView}
        isFullscreen={isFullscreen}
        onToggleFullscreen={toggle}
        settings={
          <CanvasSettings>
            <CanvasSettingsSelect
              label="Layout"
              value={layout}
              options={LAYOUTS}
              onChange={(value) => {
                setLayout(value);
                resetView();
              }}
            />
            <CanvasSettingsSelect label="Color palette" value={palette} options={PALETTES} onChange={onPalette} />
            <CanvasSettingsSlider
              label="Layout spacing"
              value={spacing}
              min={1}
              max={3}
              step={0.1}
              format={(v) => `${v.toFixed(1)}×`}
              onChange={(value) => {
                setSpacing(value);
                setMoved({});
              }}
            />
            <CanvasSettingsSlider
              label="Minimum radius"
              value={minRadius}
              min={3}
              max={48}
              step={1}
              format={round}
              onChange={(value) => {
                setMinRadius(value);
                setMaxRadius((current) => Math.max(current, value));
              }}
            />
            <CanvasSettingsSlider
              label="Maximum radius"
              value={maxRadius}
              min={3}
              max={48}
              step={1}
              format={round}
              onChange={(value) => {
                setMaxRadius(value);
                setMinRadius((current) => Math.min(current, value));
              }}
            />
            <CanvasSettingsSlider
              label="Arrow size"
              value={arrowSize}
              min={2}
              max={20}
              step={1}
              format={round}
              onChange={setArrowSize}
            />
            <CanvasSettingsSwitch label="Show state IDs" checked={showIds} onChange={setShowIds} />
            <CanvasSettingsActions>
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  setMinRadius(7);
                  setMaxRadius(20);
                }}
              >
                Reset sizes
              </Button>
            </CanvasSettingsActions>
          </CanvasSettings>
        }
      />
      {busy && <CanvasBusyChip label="Building map…" />}
      <svg
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        className={cn(
          "w-full cursor-grab touch-none active:cursor-grabbing",
          isFullscreen ? "min-h-0 flex-1" : "min-h-80",
        )}
        role="group"
        aria-label="Temporal Mapper state graph. Select a state to inspect its periods."
        onPointerDown={(e) => {
          if (e.button !== 0) return;
          const id = (e.target as Element).closest("[data-node-id]")?.getAttribute("data-node-id") ?? null;
          gesture.current = { id, from: at(e), origin: id ? positions.get(id)! : view };
          e.currentTarget.setPointerCapture(e.pointerId);
        }}
        onPointerMove={(e) => {
          const g = gesture.current;
          if (!g) return;
          const point = at(e);
          const [dx, dy] = [point.x - g.from.x, point.y - g.from.y];
          if (g.id) {
            const id = g.id;
            setMoved((m) => ({
              ...m,
              [id]: { x: g.origin.x + dx / view.zoom, y: g.origin.y + dy / view.zoom },
            }));
          } else {
            setView((v) => ({ ...v, x: g.origin.x + dx, y: g.origin.y + dy }));
          }
        }}
        onPointerUp={(e) => {
          const g = gesture.current;
          gesture.current = null;
          if (!g) return;
          const point = at(e);
          const state = result.nodes.find((n) => n.id === g.id);
          if (state && Math.hypot(point.x - g.from.x, point.y - g.from.y) < 3) onSelect(state);
          e.currentTarget.releasePointerCapture(e.pointerId);
        }}
        onPointerCancel={() => {
          gesture.current = null;
        }}
      >
        <g
          transform={`translate(${view.x} ${view.y}) translate(${WIDTH / 2} ${HEIGHT / 2}) scale(${view.zoom}) translate(${-WIDTH / 2} ${-HEIGHT / 2})`}
        >
          {layout === "timeline" && (
            <g fill="currentColor" fontSize="12">
              <line x1="80" y1="490" x2="800" y2="490" stroke="var(--border)" />
              <text x="80" y="515">
                {dateLabel(0)}
              </text>
              <text x="800" y="515" textAnchor="end">
                {dateLabel(1)}
              </text>
            </g>
          )}
          <Arrows edges={result.edges} positions={positions} radii={radii} size={arrowSize} />
          <States
            nodes={result.nodes}
            positions={positions}
            radii={radii}
            first={first}
            last={last}
            palette={palette}
            selectedId={selectedId}
            showIds={showIds}
            onSelect={onSelect}
          />
        </g>
      </svg>
      <div className="space-y-3 px-4 pb-4 text-xs text-muted-foreground">
        <div className="space-y-1.5">
          <p className="font-medium text-foreground">Mean date of member periods (UTC)</p>
          <div
            role="img"
            aria-label={`Time colors from ${dateLabel(0)} to ${dateLabel(1)}`}
            className="h-3 w-full rounded"
            style={{
              background: `linear-gradient(to right, ${Array.from({ length: 21 }, (_, i) => timeColor(palette, last === first ? 0 : i / 20)).join(", ")})`,
            }}
          />
          <div className="flex justify-between gap-2 tabular-nums">
            <span>{dateLabel(0)}</span>
            {last !== first && (
              <>
                <span>{dateLabel(0.5)}</span>
                <span>{dateLabel(1)}</span>
              </>
            )}
          </div>
        </div>
        <p>
          Size = number of periods ({sizes.min}–{sizes.max}) · Color = mean calendar date ·{" "}
          {layout === "timeline"
            ? "Horizontal position = mean date; the lanes only separate states."
            : layout === "kk" || layout === "spring"
              ? "Position follows the connections; distances on screen are not exact."
              : "States are ordered by mean date; distance has no meaning."}{" "}
          Drag a state to move it, drag the background to pan. Zoom: {Math.round(view.zoom * 100)}%.
        </p>
      </div>
    </div>
  );
}

/**
 * All connections as two paths. A map can have tens of thousands of them (loop size 1), and
 * one element each would freeze the page. Memoised, so panning only moves the group around it.
 */
const Arrows = memo(function Arrows({
  edges,
  positions,
  radii,
  size,
}: {
  edges: Result["edges"];
  positions: Map<string, Point>;
  radii: Map<string, number>;
  size: number;
}) {
  const { lines, heads } = useMemo(() => {
    const lines: string[] = [];
    const heads: string[] = [];
    const length = size * 1.5;
    const n = (v: number) => v.toFixed(1);
    for (const { source, target } of edges) {
      const a = positions.get(source)!;
      const b = positions.get(target)!;
      const [dx, dy] = [b.x - a.x, b.y - a.y];
      const len = Math.sqrt(dx * dx + dy * dy) || 1;
      const gap = radii.get(target)! + 5;
      const end = { x: b.x - (dx / len) * gap, y: b.y - (dy / len) * gap };
      const bend = { x: (a.x + b.x) / 2 - dy * 0.13, y: (a.y + b.y) / 2 + dx * 0.13 };
      lines.push(`M${n(a.x)} ${n(a.y)}Q${n(bend.x)} ${n(bend.y)} ${n(end.x)} ${n(end.y)}`);
      // The head points along the curve's last stretch, from the bend to the end.
      const [tx, ty] = [end.x - bend.x, end.y - bend.y];
      const t = Math.sqrt(tx * tx + ty * ty) || 1;
      const [ux, uy] = [(tx / t) * length, (ty / t) * length];
      heads.push(
        `M${n(end.x)} ${n(end.y)}L${n(end.x - ux - uy / 2)} ${n(end.y - uy + ux / 2)}L${n(end.x - ux + uy / 2)} ${n(end.y - uy - ux / 2)}Z`,
      );
    }
    return { lines: lines.join(""), heads: heads.join("") };
  }, [edges, positions, radii, size]);
  return (
    <g pointerEvents="none">
      <path d={lines} fill="none" stroke="#94a3b8" strokeWidth="1.5" />
      <path d={heads} fill="#94a3b8" />
    </g>
  );
});

const States = memo(function States({
  nodes,
  positions,
  radii,
  first,
  last,
  palette,
  selectedId,
  showIds,
  onSelect,
}: {
  nodes: StateNode[];
  positions: Map<string, Point>;
  radii: Map<string, number>;
  first: number;
  last: number;
  palette: Palette;
  selectedId: string | null;
  showIds: boolean;
  onSelect: (state: StateNode) => void;
}) {
  return nodes.map((node) => {
    const p = positions.get(node.id)!;
    const mean = node.members.reduce((sum, date) => sum + Date.parse(date), 0) / node.members.length;
    const isSelected = node.id === selectedId;
    return (
      <g
        key={node.id}
        data-node-id={node.id}
        role="button"
        tabIndex={0}
        aria-pressed={isSelected}
        aria-label={`State ${node.id}, ${node.size} periods`}
        className="cursor-pointer"
        onClick={() => onSelect(node)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onSelect(node);
          }
        }}
      >
        <circle
          cx={p.x}
          cy={p.y}
          r={radii.get(node.id)}
          fill={timeColor(palette, last === first ? 0 : (mean - first) / (last - first))}
          stroke={isSelected ? "var(--foreground)" : "var(--background)"}
          strokeWidth={isSelected ? 5 : 2}
        />
        {showIds && (
          <text
            x={p.x}
            y={p.y + 4}
            textAnchor="middle"
            fill="white"
            stroke="#111827"
            strokeWidth="3"
            paintOrder="stroke"
            fontSize="12"
          >
            {node.id}
          </text>
        )}
        <title>{node.members.join(", ")}</title>
      </g>
    );
  });
});
