"use client";

import { memo, useEffect, useMemo, useState } from "react";
import {
  Handle,
  MarkerType,
  Position,
  useEdgesState,
  useNodesState,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import ELK from "elkjs/lib/elk.bundled.js";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { CanvasShell } from "@/components/visualizations/canvases/shared/canvas-shell";
import { CanvasLayoutSkeleton } from "@/components/visualizations/canvases/shared/canvas-skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";

import type { GraphEdgeView, GraphNodeView, PlotlyTrace, View } from "./api";

export function ViewRenderer({ view }: { view: View }) {
  switch (view.type) {
    case "graph":
      return <GraphView nodes={view.nodes} edges={view.edges} />;
    case "table":
      return (
        <div className="space-y-2">
          {view.caption && <p className="text-sm text-muted-foreground">{view.caption}</p>}
          <TableView columns={view.columns} rows={view.rows} />
        </div>
      );
    case "plotly":
      return <PlotlyView figure={view.figure} />;
    case "svg":
      return <SvgImage svg={view.svg} />;
    case "dot":
      return view.svg ? (
        <SvgImage svg={view.svg} />
      ) : (
        <div className="space-y-2">
          <p className="text-xs text-muted-foreground">
            This result is a Graphviz diagram, and the server has no Graphviz installed to draw it. Its DOT source:
          </p>
          <Pre text={view.dot} />
        </div>
      );
    case "json":
      return (
        <div className="space-y-2">
          <p className="text-xs text-muted-foreground">
            The plugin gives this result no visualization; it is shown as data.
            {view.truncated && " (Cut off - download the result for all of it.)"}
          </p>
          <Pre text={view.text} />
        </div>
      );
    case "error":
      return <p className="text-sm text-destructive">{view.message}</p>;
  }
}

function Pre({ text }: { text: string }) {
  return (
    <pre className="overflow-auto rounded-md border bg-muted/40 p-3 font-mono text-xs leading-relaxed" style={{ maxHeight: 480 }}>
      {text}
    </pre>
  );
}

/** Plugin SVG as an <img>: scripts and external loads inside it never run. */
function SvgImage({ svg }: { svg: string }) {
  const src = useMemo(() => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`, [svg]);
  return (
    <div className="overflow-auto rounded-md border bg-white p-2">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={src} alt="Plugin result" className="mx-auto max-w-full" />
    </div>
  );
}

// ---------------------------------------------------------------- table

const PAGE = 100;

function TableView({
  columns,
  rows,
}: {
  columns: { id: string; label?: string | null; data_type: string; visible?: boolean }[];
  rows: Record<string, unknown>[];
}) {
  const cols = columns.filter((c) => c.visible !== false);
  const [sort, setSort] = useState<{ id: string; dir: 1 | -1 } | null>(null);
  const [limit, setLimit] = useState(PAGE);
  const sorted = useMemo(() => {
    if (!sort) return rows;
    return [...rows].sort((a, b) => {
      const x = a[sort.id];
      const y = b[sort.id];
      if (x === y) return 0;
      if (x === null || x === undefined) return 1;
      if (y === null || y === undefined) return -1;
      return (typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y))) * sort.dir;
    });
  }, [rows, sort]);

  return (
    <div className="space-y-2">
      <div className="overflow-auto rounded-md border" style={{ maxHeight: 520 }}>
        <Table>
          <TableHeader className="sticky top-0 bg-background">
            <TableRow>
              {cols.map((c) => (
                <TableHead key={c.id} className={c.data_type === "number" ? "text-right" : undefined}>
                  <button
                    type="button"
                    className="cursor-pointer font-medium hover:underline"
                    onClick={() => setSort((s) => (s?.id === c.id ? { id: c.id, dir: s.dir === 1 ? -1 : 1 } : { id: c.id, dir: 1 }))}
                  >
                    {c.label ?? c.id}
                    {sort?.id === c.id ? (sort.dir === 1 ? " ↑" : " ↓") : ""}
                  </button>
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {sorted.slice(0, limit).map((r, i) => (
              <TableRow key={i}>
                {cols.map((c) => (
                  <TableCell key={c.id} className={c.data_type === "number" ? "text-right tabular-nums" : undefined}>
                    {cell(r[c.id])}
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
      <div className="flex items-center justify-between text-xs text-muted-foreground">
        <span>
          {Math.min(limit, rows.length)} of {rows.length} rows
        </span>
        {limit < rows.length && (
          <button type="button" className="cursor-pointer hover:underline" onClick={() => setLimit((l) => l + PAGE * 5)}>
            Show more
          </button>
        )}
      </div>
    </div>
  );
}

function cell(v: unknown): string {
  if (v === null || v === undefined) return "";
  if (typeof v === "number") return Number.isInteger(v) ? v.toLocaleString() : v.toLocaleString(undefined, { maximumFractionDigits: 4 });
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

// ---------------------------------------------------------------- plotly (subset via recharts)

const PALETTE = ["#2563eb", "#f97316", "#16a34a", "#dc2626", "#9333ea", "#0891b2", "#ca8a04", "#db2777"];

function layoutText(v: unknown): string | undefined {
  if (typeof v === "string") return v;
  if (v && typeof v === "object" && "text" in v) return String((v as { text: unknown }).text ?? "");
  return undefined;
}

/**
 * Plotly figures, drawn with the platform's chart library. Covers the trace
 * types plugins use for analysis charts (bar, histogram, scatter/line, pie);
 * other traces are listed as their data so nothing is silently dropped.
 */
function PlotlyView({ figure }: { figure: { data?: PlotlyTrace[]; layout?: Record<string, unknown> } }) {
  const traces = figure.data ?? [];
  const layout = figure.layout ?? {};
  const title = layoutText(layout.title);
  const xTitle = layoutText((layout.xaxis as Record<string, unknown> | undefined)?.title);
  const yTitle = layoutText((layout.yaxis as Record<string, unknown> | undefined)?.title);
  const kinds = new Set(traces.map((t) => t.type ?? "scatter"));

  let chart: React.ReactNode = null;
  if (kinds.size === 1 && kinds.has("pie")) chart = <PieTraces traces={traces} />;
  else if ([...kinds].every((k) => k === "bar" || k === "histogram"))
    chart = <BarTraces traces={traces} stacked={layout.barmode === "stack" || layout.barmode === "relative"} xTitle={xTitle} yTitle={yTitle} />;
  else if ([...kinds].every((k) => k === "scatter" || k === "scattergl"))
    chart = <ScatterTraces traces={traces} xTitle={xTitle} yTitle={yTitle} />;

  return (
    <div className="space-y-2">
      {title && <h4 className="text-sm font-medium">{title}</h4>}
      {chart ? (
        <div className="w-full" style={{ height: 360 }}>
          <ResponsiveContainer width="100%" height="100%">
            {chart as React.ReactElement}
          </ResponsiveContainer>
        </div>
      ) : (
        <div className="space-y-2">
          <p className="text-xs text-muted-foreground">
            Chart type {[...kinds].join(", ")} cannot be drawn here; its data:
          </p>
          <Pre text={JSON.stringify(traces, null, 2).slice(0, 100_000)} />
        </div>
      )}
    </div>
  );
}

function arr(v: unknown): unknown[] {
  return Array.isArray(v) ? v : [];
}

function histogram(values: unknown[]): { x: string; y: number }[] {
  const nums = values.filter((v): v is number => typeof v === "number");
  if (nums.length !== values.length || nums.length === 0) {
    const counts = new Map<string, number>();
    for (const v of values) counts.set(String(v), (counts.get(String(v)) ?? 0) + 1);
    return [...counts].map(([x, y]) => ({ x, y }));
  }
  const min = Math.min(...nums);
  const max = Math.max(...nums);
  const bins = Math.min(30, Math.max(1, Math.ceil(Math.sqrt(nums.length))));
  const width = (max - min) / bins || 1;
  const out = Array.from({ length: bins }, (_, i) => ({ x: `${+(min + i * width).toFixed(2)}`, y: 0 }));
  for (const n of nums) out[Math.min(bins - 1, Math.floor((n - min) / width))].y += 1;
  return out;
}

function BarTraces({ traces, stacked, xTitle, yTitle }: { traces: PlotlyTrace[]; stacked: boolean; xTitle?: string; yTitle?: string }) {
  const horizontal = traces.every((t) => t.orientation === "h");
  const rows = new Map<string, Record<string, unknown>>();
  traces.forEach((t, i) => {
    const key = t.name || `series ${i + 1}`;
    const points =
      t.type === "histogram"
        ? histogram(arr(t.x).length ? arr(t.x) : arr(t.y))
        : arr(horizontal ? t.y : t.x).map((x, j) => ({ x: String(x), y: Number(arr(horizontal ? t.x : t.y)[j] ?? 0) }));
    for (const p of points) {
      const row = rows.get(p.x) ?? { __x: p.x };
      row[key] = p.y;
      rows.set(p.x, row);
    }
  });
  const names = traces.map((t, i) => t.name || `series ${i + 1}`);
  return (
    <BarChart data={[...rows.values()]} layout={horizontal ? "vertical" : "horizontal"}>
      <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
      {horizontal ? (
        <>
          <XAxis type="number" label={axisLabel(yTitle)} />
          <YAxis type="category" dataKey="__x" width={120} />
        </>
      ) : (
        <>
          <XAxis dataKey="__x" label={axisLabel(xTitle)} />
          <YAxis label={axisLabel(yTitle, true)} />
        </>
      )}
      <Tooltip />
      {names.length > 1 && <Legend />}
      {names.map((n, i) => (
        <Bar key={n} dataKey={n} stackId={stacked ? "s" : undefined} fill={PALETTE[i % PALETTE.length]} />
      ))}
    </BarChart>
  );
}

function ScatterTraces({ traces, xTitle, yTitle }: { traces: PlotlyTrace[]; xTitle?: string; yTitle?: string }) {
  const lines = traces.every((t) => (t.mode ?? "lines").includes("lines"));
  const series = traces.map((t, i) => ({
    name: t.name || `series ${i + 1}`,
    points: arr(t.x).map((x, j) => ({ x: typeof x === "number" ? x : String(x), y: Number(arr(t.y)[j]) })),
  }));
  if (lines) {
    const rows = new Map<string, Record<string, unknown>>();
    for (const s of series) for (const p of s.points) {
      const row = rows.get(String(p.x)) ?? { __x: p.x };
      row[s.name] = p.y;
      rows.set(String(p.x), row);
    }
    return (
      <LineChart data={[...rows.values()]}>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
        <XAxis dataKey="__x" label={axisLabel(xTitle)} />
        <YAxis label={axisLabel(yTitle, true)} />
        <Tooltip />
        {series.length > 1 && <Legend />}
        {series.map((s, i) => (
          <Line key={s.name} dataKey={s.name} stroke={PALETTE[i % PALETTE.length]} dot={false} connectNulls />
        ))}
      </LineChart>
    );
  }
  const numericX = series.every((s) => s.points.every((p) => typeof p.x === "number"));
  return (
    <ScatterChart>
      <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
      <XAxis dataKey="x" type={numericX ? "number" : "category"} label={axisLabel(xTitle)} allowDuplicatedCategory={false} />
      <YAxis dataKey="y" label={axisLabel(yTitle, true)} />
      <Tooltip />
      {series.length > 1 && <Legend />}
      {series.map((s, i) => (
        <Scatter key={s.name} name={s.name} data={s.points} fill={PALETTE[i % PALETTE.length]} />
      ))}
    </ScatterChart>
  );
}

function PieTraces({ traces }: { traces: PlotlyTrace[] }) {
  const t = traces[0];
  const data = arr(t.labels).map((l, i) => ({ name: String(l), value: Number(arr(t.values)[i] ?? 0) }));
  return (
    <PieChart>
      <Tooltip />
      <Legend />
      <Pie data={data} dataKey="value" nameKey="name" outerRadius="80%">
        {data.map((_, i) => (
          <Cell key={i} fill={PALETTE[i % PALETTE.length]} />
        ))}
      </Pie>
    </PieChart>
  );
}

function axisLabel(text: string | undefined, vertical = false) {
  if (!text) return undefined;
  return vertical
    ? { value: text, angle: -90, position: "insideLeft" as const, style: { fontSize: 11 } }
    : { value: text, position: "insideBottom" as const, offset: -2, style: { fontSize: 11 } };
}

// ---------------------------------------------------------------- graph

const elk = new ELK();

type ShapeData = GraphNodeView & { w: number; h: number } & Record<string, unknown>;

const ShapeNode = memo(function ShapeNode({ data }: NodeProps<Node<ShapeData>>) {
  const { w, h, shape, color, border_color, label, label_pos, double_border, tokens } = data;
  const fill = color ?? "var(--card)";
  const stroke = border_color ?? "var(--foreground)";
  const inside = label && (label_pos ?? "center") === "center";
  return (
    <div style={{ width: w, height: h }} className="relative">
      <Handle type="target" position={Position.Left} className="!opacity-0" />
      <svg width={w} height={h} className="absolute inset-0 overflow-visible">
        <ShapePath shape={shape} w={w} h={h} fill={fill} stroke={stroke} />
        {double_border && <ShapePath shape={shape} w={w} h={h} fill="none" stroke={stroke} inset={4} />}
        {typeof tokens === "number" && tokens > 0 && (
          <text x={w / 2} y={h / 2 + 4} textAnchor="middle" fontSize={12} fill="var(--foreground)">
            {tokens === 1 ? "●" : tokens}
          </text>
        )}
      </svg>
      {inside && (
        <div
          className="absolute inset-0 flex items-center justify-center px-1 text-center text-[11px] leading-tight"
          style={{ color: readableOn(fill) }}
        >
          {label}
        </div>
      )}
      {label && !inside && (
        <div
          className="absolute left-1/2 -translate-x-1/2 whitespace-nowrap text-[10px] text-muted-foreground"
          style={label_pos === "top" ? { bottom: h + 2 } : { top: h + 2 }}
        >
          {label}
        </div>
      )}
      <Handle type="source" position={Position.Right} className="!opacity-0" />
    </div>
  );
});

function ShapePath({ shape, w, h, fill, stroke, inset = 0 }: { shape: string; w: number; h: number; fill: string; stroke: string; inset?: number }) {
  const x0 = inset + 0.5;
  const y0 = inset + 0.5;
  const x1 = w - inset - 0.5;
  const y1 = h - inset - 0.5;
  const cx = w / 2;
  const cy = h / 2;
  const common = { fill, stroke, strokeWidth: 1.2 };
  switch (shape) {
    case "circle":
      return <ellipse cx={cx} cy={cy} rx={(x1 - x0) / 2} ry={(y1 - y0) / 2} {...common} />;
    case "diamond":
      return <polygon points={`${cx},${y0} ${x1},${cy} ${cx},${y1} ${x0},${cy}`} {...common} />;
    case "triangle":
      return <polygon points={`${cx},${y0} ${x1},${y1} ${x0},${y1}`} {...common} />;
    case "hexagon": {
      const d = (x1 - x0) / 4;
      return <polygon points={`${x0 + d},${y0} ${x1 - d},${y0} ${x1},${cy} ${x1 - d},${y1} ${x0 + d},${y1} ${x0},${cy}`} {...common} />;
    }
    default:
      return <rect x={x0} y={y0} width={x1 - x0} height={y1 - y0} rx={4} {...common} />;
  }
}

/** Black or white text, whichever reads better on a hex fill. */
function readableOn(fill: string): string {
  const m = /^#?([0-9a-f]{6})$/i.exec(fill.trim());
  if (!m) return "var(--foreground)";
  const n = parseInt(m[1], 16);
  const lum = (0.299 * ((n >> 16) & 255) + 0.587 * ((n >> 8) & 255) + 0.114 * (n & 255)) / 255;
  return lum > 0.55 ? "#111" : "#fff";
}

const nodeTypes = { shape: ShapeNode };

function sizeOf(n: GraphNodeView): { w: number; h: number } {
  const label = n.label ?? "";
  const round = n.shape === "circle";
  const w = n.width ?? (round ? 36 : Math.max(60, label.length * 7 + 24));
  const h = n.height ?? (round ? 36 : 40);
  return { w, h };
}

function GraphView({ nodes: raw, edges: rawEdges }: { nodes: GraphNodeView[]; edges: GraphEdgeView[] }) {
  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const [laid, setLaid] = useState(false);
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    let cancelled = false;
    const ids = new Set(raw.map((n) => n.id));
    const valid = rawEdges.filter((e) => ids.has(e.source) && ids.has(e.target));
    const sized = raw.map((n) => ({ ...n, ...sizeOf(n) }));
    elk
      .layout({
        id: "root",
        layoutOptions: {
          "elk.algorithm": "layered",
          "elk.direction": "RIGHT",
          "elk.edgeRouting": "SPLINES",
          "elk.spacing.nodeNode": "40",
          "elk.layered.spacing.nodeNodeBetweenLayers": "70",
          "elk.spacing.componentComponent": "60",
        },
        children: sized.map((n) => ({ id: n.id, width: n.w, height: n.h })),
        edges: valid.map((e) => ({ id: e.id, sources: [e.source], targets: [e.target] })),
      })
      .then((res) => {
        if (cancelled) return;
        const pos = new Map((res.children ?? []).map((c) => [c.id, { x: c.x ?? 0, y: c.y ?? 0 }]));
        setNodes(
          sized.map((n) => ({
            id: n.id,
            type: "shape",
            position: pos.get(n.id) ?? { x: 0, y: 0 },
            data: n as unknown as Record<string, unknown>,
          })),
        );
        setEdges(
          valid.map((e) => {
            const color = e.color ?? "var(--muted-foreground)";
            return {
              id: e.id,
              source: e.source,
              target: e.target,
              label: e.label ?? undefined,
              type: "default",
              style: { stroke: color, strokeWidth: e.bold ? 3 : 1.4, strokeDasharray: e.dashed ? "5 4" : undefined },
              labelStyle: { fontSize: 10 },
              markerEnd: e.end_arrow === null ? undefined : { type: MarkerType.ArrowClosed, color, width: 16, height: 16 },
            };
          }),
        );
        setLaid(true);
      })
      .catch(() => setLaid(true));
    return () => {
      cancelled = true;
    };
  }, [raw, rawEdges, nonce, setNodes, setEdges]);

  if (raw.length === 0) return <p className="text-sm text-muted-foreground">The graph is empty.</p>;
  if (!laid) return <CanvasLayoutSkeleton />;
  return (
    <div className="w-full" style={{ height: 560 }}>
      <CanvasShell
        className="h-full w-full overflow-hidden rounded-xl border bg-card"
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        fitViewKey={`${raw.length}-${nonce}`}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        onReset={() => setNonce((n) => n + 1)}
      />
    </div>
  );
}
