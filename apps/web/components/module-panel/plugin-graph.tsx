"use client";

import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  useEdgesState,
  useNodesState,
  type Edge,
  type Node,
  type NodeProps,
  type ReactFlowInstance,
} from "@xyflow/react";
import type { ElkNode } from "elkjs/lib/elk-api";

import { PanelNotice } from "@/components/module-panel";
import { PluginTable, type GraphEdgeView, type GraphNodeView } from "@/components/module-panel/plugin-views";
import { Skeleton } from "@/components/ui/skeleton";
import { useFullscreen } from "@/components/visualizations/canvases/shared/canvas-controls";
import { CanvasShell } from "@/components/visualizations/canvases/shared/canvas-shell";
import { CanvasControlCluster } from "@/components/visualizations/canvases/shared/canvas-toolbar";
import { layoutElkGraph } from "@/components/visualizations/canvases/shared/elk-layout";

/** Up to this size every node is an element that can be selected and moved; a larger graph is one image. */
const MAX_LIVE_NODES = 400;
const MAX_LIVE_EDGES = 1_000;

const FRAME = "h-[min(560px,75vh)] w-full overflow-hidden rounded-xl border bg-card";

type SizedNode = GraphNodeView & { w: number; h: number };

interface Laid {
  nodes: Node[];
  edges: Edge[];
}

/** A graph as one image. */
interface Picture {
  src: string;
  w: number;
  h: number;
}

export default function PluginGraph({ nodes, edges }: { nodes: GraphNodeView[]; edges: GraphEdgeView[] }) {
  const [laid, setLaid] = useState<Laid | Picture | "failed" | null>(null);

  useEffect(() => {
    const stop = new AbortController();
    const ids = new Set(nodes.map((n) => n.id));
    const valid = edges.filter((e) => ids.has(e.source) && ids.has(e.target));
    const sized = nodes.map((n) => ({ ...n, ...sizeOf(n) }));
    setLaid(null);
    if (nodes.length === 0) return;
    layout(sized, valid, stop.signal)
      .then((res) => {
        if (stop.signal.aborted) return;
        const live = sized.length <= MAX_LIVE_NODES && valid.length <= MAX_LIVE_EDGES;
        setLaid(live ? liveGraph(sized, valid, res) : pictureGraph(sized, valid, res));
      })
      .catch(() => {
        if (!stop.signal.aborted) setLaid("failed");
      });
    return () => stop.abort();
  }, [nodes, edges]);

  if (nodes.length === 0) return <p className="text-sm text-muted-foreground">The graph is empty.</p>;
  const size = `${nodes.length.toLocaleString()} nodes and ${edges.length.toLocaleString()} edges`;
  if (laid === "failed") {
    return (
      <div className="space-y-3">
        <PanelNotice tone="warning">This graph could not be laid out ({size}). Its edges and nodes as tables:</PanelNotice>
        <GraphTables nodes={nodes} edges={edges} />
      </div>
    );
  }
  if (!laid) {
    return (
      <div role="status" className="space-y-2">
        <p className="text-xs text-muted-foreground">Laying out {size}…</p>
        <Skeleton className="h-[560px] w-full rounded-xl" />
      </div>
    );
  }
  return (
    <div className="space-y-2">
      {"src" in laid ? (
        <>
          <PanelNotice>This graph is large ({size}), so it is drawn as one image. Zoom in to read it.</PanelNotice>
          <PictureCanvas picture={laid} alt={`Graph with ${size}. The tables below it list them.`} />
          <details>
            <summary className="cursor-pointer text-xs text-muted-foreground">Edges and nodes as tables</summary>
            <div className="mt-2">
              <GraphTables nodes={nodes} edges={edges} />
            </div>
          </details>
        </>
      ) : (
        <Canvas laid={laid} />
      )}
    </div>
  );
}

/** Owns the node positions, so moving a node does not render the rest of the result again. */
function Canvas({ laid }: { laid: Laid }) {
  const [nodes, setNodes, onNodesChange] = useNodesState(laid.nodes);
  const [edges, , onEdgesChange] = useEdgesState(laid.edges);
  const [resets, setResets] = useState(0);
  return (
    <CanvasShell
      className={FRAME}
      nodes={nodes}
      edges={edges}
      nodeTypes={nodeTypes}
      fitViewKey={resets}
      onNodesChange={onNodesChange}
      onEdgesChange={onEdgesChange}
      onReset={() => {
        setNodes(laid.nodes);
        setResets((n) => n + 1);
      }}
    />
  );
}

/**
 * Not `CanvasShell`: its zoom ends at a tenth, where a graph of a thousand nodes is still many
 * times larger than the page, so it could never be seen whole.
 */
function PictureCanvas({ picture, alt }: { picture: Picture; alt: string }) {
  const { w, h } = picture;
  const container = useRef<HTMLDivElement>(null);
  const flow = useRef<ReactFlowInstance | null>(null);
  const { isFullscreen, toggle } = useFullscreen(container);
  const nodes = useMemo<Node[]>(
    () => [{ id: "picture", type: "picture", position: { x: 0, y: 0 }, data: { ...picture, alt } }],
    [picture, alt],
  );
  // From the first pan or zoom on, a new size of the frame keeps the view.
  const moved = useRef(false);
  const fit = useCallback(() => {
    moved.current = false;
    void flow.current?.fitView({ padding: 0.04 });
  }, []);
  useEffect(() => {
    if (!container.current) return;
    const sizes = new ResizeObserver(() => {
      if (!moved.current) requestAnimationFrame(fit);
    });
    sizes.observe(container.current);
    return () => sizes.disconnect();
  }, [fit]);
  const zoom = (factor: number) => {
    moved.current = true;
    void flow.current?.zoomTo(flow.current.getZoom() * factor);
  };
  return (
    <div ref={container} className={`relative ${FRAME}`}>
      <ReactFlow
        nodes={nodes}
        nodeTypes={nodeTypes}
        onInit={(instance) => {
          flow.current = instance;
        }}
        onMoveStart={(event) => {
          // `null` when the code moves the view, not a person.
          if (event) moved.current = true;
        }}
        fitView
        fitViewOptions={{ padding: 0.04 }}
        minZoom={Math.min(0.1, 250 / Math.max(w, h))}
        maxZoom={2}
        panOnScroll
        nodesDraggable={false}
        nodesFocusable={false}
        elementsSelectable={false}
        proOptions={{ hideAttribution: true }}
      />
      <CanvasControlCluster
        onZoomIn={() => zoom(1.6)}
        onZoomOut={() => zoom(1 / 1.6)}
        onFit={fit}
        isFullscreen={isFullscreen}
        onToggleFullscreen={() => {
          moved.current = false;
          toggle();
        }}
      />
    </div>
  );
}

function GraphTables({ nodes, edges }: { nodes: GraphNodeView[]; edges: GraphEdgeView[] }) {
  const name = new Map(nodes.map((n) => [n.id, n.label || n.id]));
  return (
    <div className="space-y-3">
      <PluginTable
        columns={[
          { id: "from", label: "From", data_type: "string" },
          { id: "to", label: "To", data_type: "string" },
          { id: "label", label: "Label", data_type: "string" },
        ]}
        rows={edges.map((e) => ({ from: name.get(e.source) ?? e.source, to: name.get(e.target) ?? e.target, label: e.label }))}
      />
      <PluginTable
        columns={[
          { id: "node", label: "Node", data_type: "string" },
          { id: "tokens", label: "Tokens", data_type: "number" },
        ]}
        rows={nodes.map((n) => ({ node: n.label || n.id, tokens: n.tokens }))}
      />
    </div>
  );
}

// ---------------------------------------------------------------- layout

function layout(nodes: SizedNode[], edges: GraphEdgeView[], signal: AbortSignal): Promise<ElkNode> {
  return layoutElkGraph(
    {
      id: "root",
      layoutOptions: {
        "elk.algorithm": "layered",
        "elk.direction": "RIGHT",
        "elk.edgeRouting": "SPLINES",
        "elk.spacing.nodeNode": "40",
        "elk.layered.spacing.nodeNodeBetweenLayers": "70",
        "elk.spacing.componentComponent": "60",
      },
      children: nodes.map((n) => ({ id: n.id, width: n.w, height: n.h })),
      // By position: a plugin may repeat an edge id, which ELK refuses.
      edges: edges.map((e, i) => ({ id: `e${i}`, sources: [e.source], targets: [e.target] })),
    },
    signal,
  );
}

function sizeOf(n: GraphNodeView): { w: number; h: number } {
  const round = n.shape === "circle";
  return {
    w: n.width ?? (round ? 36 : Math.max(60, (n.label ?? "").length * 7 + 24)),
    h: n.height ?? (round ? 36 : 40),
  };
}

function positions(res: ElkNode) {
  return new Map((res.children ?? []).map((c) => [c.id, { x: c.x ?? 0, y: c.y ?? 0 }]));
}

/** A colour from a plugin, or `null`: `url(…)` in a fill would load an address of its choice. */
function safeColor(color: string | null | undefined): string | null {
  const c = color?.trim() ?? "";
  const known = /^(#[0-9a-f]{3,8}|[a-z]+|(rgb|hsl)a?\([\d\s.,%/-]+\))$/i.test(c) && CSS.supports("color", c);
  return known ? c : null;
}

// ---------------------------------------------------------------- live graph

function liveGraph(nodes: SizedNode[], edges: GraphEdgeView[], res: ElkNode): Laid {
  const at = positions(res);
  return {
    nodes: nodes.map((n) => ({
      id: n.id,
      type: "shape",
      position: at.get(n.id) ?? { x: 0, y: 0 },
      ariaLabel: n.label || undefined,
      data: n as unknown as Record<string, unknown>,
    })),
    edges: edges.map((e, i) => {
      const color = safeColor(e.color) ?? "var(--muted-foreground)";
      const arrow = { type: MarkerType.ArrowClosed, color, width: 16, height: 16 };
      return {
        id: `e${i}`,
        source: e.source,
        target: e.target,
        label: e.label ?? undefined,
        style: { stroke: color, strokeWidth: e.bold ? 3 : 1.4, strokeDasharray: e.dashed ? "5 4" : undefined },
        labelStyle: { fontSize: 10, fill: "var(--foreground)" },
        labelBgStyle: { fill: "var(--card)" },
        markerStart: e.start_arrow ? arrow : undefined,
        markerEnd: e.end_arrow === null ? undefined : arrow,
      };
    }),
  };
}

const ShapeNode = memo(function ShapeNode({ data }: NodeProps<Node<SizedNode & Record<string, unknown>>>) {
  const { w, h, shape, label, label_pos, double_border, tokens } = data;
  const color = safeColor(data.color);
  const fill = color ?? "var(--card)";
  const stroke = safeColor(data.border_color) ?? "var(--foreground)";
  const text = textOn(color) ?? "var(--foreground)";
  const inside = (label_pos ?? "center") === "center";
  return (
    <div style={{ width: w, height: h }} className="relative">
      <Handle type="target" position={Position.Left} className="!opacity-0" />
      <svg width={w} height={h} className="absolute inset-0 overflow-visible" aria-hidden>
        <ShapePath shape={shape} w={w} h={h} fill={fill} stroke={stroke} />
        {double_border && <ShapePath shape={shape} w={w} h={h} fill="none" stroke={stroke} inset={4} />}
        {typeof tokens === "number" && tokens > 0 && (
          <text x={w / 2} y={h / 2 + 4} textAnchor="middle" fontSize={12} fill={text}>
            {tokens === 1 ? "●" : tokens}
          </text>
        )}
      </svg>
      {label && inside && (
        <div
          className="absolute inset-0 flex items-center justify-center overflow-hidden px-1 text-center text-[11px] leading-tight"
          style={{ color: text }}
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

function ShapePath({
  shape,
  w,
  h,
  fill,
  stroke,
  inset = 0,
}: {
  shape: string;
  w: number;
  h: number;
  fill: string;
  stroke: string;
  inset?: number;
}) {
  const { tag, attrs } = shapeOf(shape, w, h, inset);
  const Tag = tag;
  return <Tag {...attrs} fill={fill} stroke={stroke} strokeWidth={1.2} />;
}

function shapeOf(shape: string, w: number, h: number, inset = 0) {
  const x0 = inset + 0.5;
  const y0 = inset + 0.5;
  const x1 = w - inset - 0.5;
  const y1 = h - inset - 0.5;
  const cx = w / 2;
  const cy = h / 2;
  const polygon = (points: string) => ({ tag: "polygon" as const, attrs: { points } });
  switch (shape) {
    case "circle":
      return { tag: "ellipse" as const, attrs: { cx, cy, rx: (x1 - x0) / 2, ry: (y1 - y0) / 2 } };
    case "diamond":
      return polygon(`${cx},${y0} ${x1},${cy} ${cx},${y1} ${x0},${cy}`);
    case "triangle":
      return polygon(`${cx},${y0} ${x1},${y1} ${x0},${y1}`);
    case "hexagon": {
      const d = (x1 - x0) / 4;
      return polygon(`${x0 + d},${y0} ${x1 - d},${y0} ${x1},${cy} ${x1 - d},${y1} ${x0 + d},${y1} ${x0},${cy}`);
    }
    default:
      return { tag: "rect" as const, attrs: { x: x0, y: y0, width: x1 - x0, height: y1 - y0, rx: 4 } };
  }
}

let probe: CanvasRenderingContext2D | null | undefined;

/** Black or white, whichever reads better on `fill`; `null` without a fill one can rely on. */
function textOn(fill: string | null): string | null {
  probe ??= document.createElement("canvas").getContext("2d");
  if (!fill || !probe) return null;
  // The browser knows every notation: it hands back `#rrggbb`, or `rgba(…)` for a see-through one.
  probe.fillStyle = "#000";
  probe.fillStyle = fill;
  const m = /^#([0-9a-f]{6})$/.exec(probe.fillStyle);
  const [r, g, b, a = 1] = m
    ? [0, 2, 4].map((i) => parseInt(m[1].slice(i, i + 2), 16))
    : (probe.fillStyle.match(/[\d.]+/g) ?? []).map(Number);
  // Mostly the card behind it is seen.
  if (a < 0.5) return null;
  return (0.299 * r + 0.587 * g + 0.114 * b) / 255 > 0.55 ? "#111" : "#fff";
}

// ---------------------------------------------------------------- large graph

const esc = (s: unknown) =>
  // Control characters are not allowed in XML; one would make the whole image unreadable.
  String(s).replace(/[\u0000-\u001f]/g, " ").replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

/** The whole graph as one SVG image: thousands of shapes, one element in the page. */
function pictureGraph(nodes: SizedNode[], edges: GraphEdgeView[], res: ElkNode): Picture {
  const at = positions(res);
  const w = Math.ceil(res.width ?? 0);
  const h = Math.ceil(res.height ?? 0);
  const parts: string[] = [];
  edges.forEach((e, i) => {
    const s = res.edges?.[i]?.sections?.[0];
    if (!s) return;
    const p = [s.startPoint, ...(s.bendPoints ?? []), s.endPoint].map((q) => `${q.x.toFixed(1)} ${q.y.toFixed(1)}`);
    // ELK's splines are cubic: start, then three points per piece.
    let d = `M${p[0]}`;
    if ((p.length - 1) % 3 === 0) for (let k = 1; k < p.length; k += 3) d += `C${p[k]} ${p[k + 1]} ${p[k + 2]}`;
    else d += `L${p.slice(1).join(" ")}`;
    const color = safeColor(e.color) ?? "#52525b";
    parts.push(
      `<path d="${d}" fill="none" stroke="${color}" stroke-width="${e.bold ? 3 : 1.4}"${e.dashed ? ' stroke-dasharray="5 4"' : ""}/>`,
    );
    // Edges run left to right, so an arrow head that points right is close enough.
    const head = (q: { x: number; y: number }, dir: 1 | -1) =>
      `<path d="M${q.x} ${q.y}l${-8 * dir} -4v8z" fill="${color}"/>`;
    if (e.end_arrow !== null) parts.push(head(s.endPoint, 1));
    if (e.start_arrow) parts.push(head(s.startPoint, -1));
    if (e.label) {
      const x = (s.startPoint.x + s.endPoint.x) / 2;
      const y = (s.startPoint.y + s.endPoint.y) / 2;
      parts.push(`<text x="${x}" y="${y}" font-size="10" text-anchor="middle" fill="#111">${esc(e.label)}</text>`);
    }
  });
  for (const n of nodes) {
    const { x, y } = at.get(n.id) ?? { x: 0, y: 0 };
    // Filled, because of an outline nothing is left when the whole graph is in view.
    const color = safeColor(n.color) ?? "#a1a1aa";
    const stroke = safeColor(n.border_color) ?? "#111";
    const text = textOn(color) ?? "#111";
    const draw = (fill: string, inset = 0) => {
      const { tag, attrs } = shapeOf(n.shape, n.w, n.h, inset);
      const list = Object.entries(attrs).map(([k, v]) => `${k}="${v}"`).join(" ");
      return `<${tag} ${list} fill="${fill}" stroke="${stroke}" stroke-width="1.2"/>`;
    };
    parts.push(`<g transform="translate(${x} ${y})">`, draw(color));
    if (n.double_border) parts.push(draw("none", 4));
    if (n.tokens) {
      parts.push(
        `<text x="${n.w / 2}" y="${n.h / 2 + 4}" font-size="12" text-anchor="middle" fill="${text}">${n.tokens === 1 ? "●" : esc(n.tokens)}</text>`,
      );
    }
    if (n.label) {
      const place = n.label_pos ?? "center";
      const ty = place === "top" ? -4 : place === "bottom" ? n.h + 12 : n.h / 2 + 4;
      const fill = place === "center" ? text : "#52525b";
      parts.push(`<text x="${n.w / 2}" y="${ty}" font-size="11" text-anchor="middle" fill="${fill}">${esc(n.label)}</text>`);
    }
    parts.push("</g>");
  }
  const svg =
    `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" font-family="sans-serif">` +
    `<rect width="100%" height="100%" fill="#fff"/>${parts.join("")}</svg>`;
  return { src: `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`, w, h };
}

const PictureNode = memo(function PictureNode({ data }: NodeProps<Node<Picture & { alt: string } & Record<string, unknown>>>) {
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img src={data.src} width={data.w} height={data.h} alt={data.alt} className="max-w-none" draggable={false} />
  );
});

const nodeTypes = { shape: ShapeNode, picture: PictureNode };
