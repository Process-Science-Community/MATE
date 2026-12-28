"use client";

import { useEffect, useRef, useState } from "react";
import { Position, useEdgesState, useNodesState, type Edge, type Node } from "@xyflow/react";
import type { ELK, ElkNode, LayoutOptions } from "elkjs/lib/elk-api";

/**
 * Every ELK layout of the app. Each runs in a Web Worker of its own: on the page's thread a net
 * of 80 nodes freezes a slow laptop for many seconds, and in one shared worker a huge graph
 * holds up all the others.
 */

const LAYOUT_LIMIT_MS = 60_000;
const CACHED_LAYOUTS = 20;
/** Layouts at the same time; the next ones wait, and their time limit starts when they do. */
const MAX_RUNNING = 3;
/** Without a worker a larger graph is refused: it would freeze the page for minutes. */
const MAX_NODES_ON_PAGE = 500;

interface LayoutWorker {
  elk: ELK;
  /** Rejects when the worker crashes. */
  failed: Promise<never>;
  stop: () => void;
}

/** Set when this browser refuses the worker: layouts then run on the page's thread. */
let noWorker = false;
/** A worker that has finished, for the next layout: starting one costs about 1.5 MB of script. */
let idle: LayoutWorker | null = null;
let running = 0;
const queue: (() => void)[] = [];

/** `null` when this browser refuses the worker. */
async function startWorker(signal: AbortSignal): Promise<LayoutWorker | null> {
  if (idle) {
    const ready = idle;
    idle = null;
    return ready;
  }
  const { default: Elk } = await import("elkjs/lib/elk-api.js");
  signal.throwIfAborted();
  let thread: Worker | undefined;
  try {
    const elk = new Elk({
      workerFactory: () => (thread = new Worker(new URL("elkjs/lib/elk-worker.min.js", import.meta.url))),
    });
    const failed = new Promise<never>((_, reject) => {
      thread!.addEventListener("error", () => reject(new Error("The layout worker crashed.")));
    });
    failed.catch(() => null); // reported by the layout that waits for it
    // Its first answer tells a worker that never started from one that a graph brought down.
    await Promise.race([elk.knownLayoutAlgorithms(), failed]);
    return { elk, failed, stop: () => thread!.terminate() };
  } catch {
    thread?.terminate();
    noWorker = true;
    return null;
  }
}

/** Takes one of the places, or waits for it until `signal` gives up. */
function takePlace(signal: AbortSignal): Promise<void> {
  if (running < MAX_RUNNING) {
    running += 1;
    return Promise.resolve();
  }
  return new Promise((resolve, reject) => {
    const take = () => {
      signal.removeEventListener("abort", leave);
      resolve();
    };
    const leave = () => {
      queue.splice(queue.indexOf(take), 1);
      reject(signal.reason as Error);
    };
    queue.push(take);
    signal.addEventListener("abort", leave, { once: true });
  });
}

/** Hands the place to the next in line. */
function leavePlace() {
  const next = queue.shift();
  if (next) next();
  else running -= 1;
}

async function solve(graph: ElkNode, signal: AbortSignal): Promise<ElkNode> {
  await takePlace(signal);
  try {
    signal.throwIfAborted();
    const worker = noWorker ? null : await startWorker(signal);
    if (!worker) {
      if ((graph.children?.length ?? 0) > MAX_NODES_ON_PAGE) throw new Error("The graph is too large to arrange.");
      const { default: Elk } = await import("elkjs/lib/elk.bundled.js");
      return await new Elk().layout(graph);
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    let finished = false;
    try {
      const over = new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error("The graph is too large to arrange.")), LAYOUT_LIMIT_MS);
        signal.addEventListener("abort", () => reject(signal.reason as Error), { once: true });
      });
      const result = await Promise.race([worker.elk.layout(graph), worker.failed, over]);
      finished = true;
      return result;
    } finally {
      clearTimeout(timer);
      if (finished && !idle) idle = worker;
      else worker.stop();
    }
  } finally {
    leavePlace();
  }
}

interface Layout {
  result: Promise<ElkNode>;
  stop: AbortController;
  /** Canvases that asked for it and did not leave; the last one to leave stops the run. */
  wanted: number;
}

const cache = new Map<string, Layout>();

/**
 * Lay out a raw ELK graph. The same graph is solved once: going back to a tab, or changing a
 * setting that moves nothing, costs no second run. Do not change the result. Abort `signal`
 * when the canvas closes, or a graph nobody looks at keeps a worker busy.
 */
export function layoutElkGraph(graph: ElkNode, signal: AbortSignal): Promise<ElkNode> {
  const key = JSON.stringify(graph);
  let layout = cache.get(key);
  if (!layout) {
    const stop = new AbortController();
    layout = { result: solve(graph, stop.signal), stop, wanted: 0 };
    cache.set(key, layout);
    if (cache.size > CACHED_LAYOUTS) cache.delete(cache.keys().next().value!);
  }
  const mine = layout;
  const forget = () => {
    if (cache.get(key) === mine) cache.delete(key);
  };
  mine.wanted += 1;
  return new Promise((resolve, reject) => {
    const leave = () => {
      reject(signal.reason as Error);
      mine.wanted -= 1;
      if (mine.wanted > 0) return;
      // Before the run notices: a canvas that asks again right now needs a new one.
      forget();
      mine.stop.abort();
    };
    signal.addEventListener("abort", leave, { once: true });
    mine.result
      .then(resolve, (err: unknown) => {
        forget();
        reject(err as Error);
      })
      .finally(() => signal.removeEventListener("abort", leave));
  });
}

interface NodeSize {
  width: number;
  height: number;
}

export interface LayeredOptions {
  direction?: "RIGHT" | "DOWN" | "LEFT" | "UP";
  edgeRouting?: "ORTHOGONAL" | "POLYLINE" | "SPLINES";
  /** Gap between nodes of one layer. */
  nodeNode?: number;
  /** Gap between layers. */
  nodeNodeBetweenLayers?: number;
  /**
   * Size of a node, or one size for all. Pass the size that is drawn: ELK routes edges
   * straight through space it did not reserve.
   */
  nodeSize: NodeSize | ((node: Node) => NodeSize);
  /**
   * Stamp that size onto `node.style`, so the DOM box cannot disagree with the layout. Node
   * components must then size themselves `h-full w-full`.
   */
  pinNodeSize?: boolean;
  /** Edges out of one node share a trunk and branch late. */
  mergeEdges?: boolean;
  /** Further ELK options; they win over the ones set here. */
  extra?: LayoutOptions;
}

interface Point {
  x: number;
  y: number;
}

/**
 * ELK's route for one edge, as `edge.data.elkRoute`. `points` are absolute layout coordinates;
 * the offsets let a renderer re-anchor the ends to the live node rects, and `expected` (the
 * node top-lefts at layout time) tells a stale route from a current one.
 *
 * The points are the corners of a polyline only under `ORTHOGONAL` routing. Under `SPLINES`
 * they are cubic control points, and `POLYLINE` emits none.
 */
export interface ElkRoute {
  points: Point[];
  sourceOffset: Point;
  targetOffset: Point;
  expected: { sx: number; sy: number; tx: number; ty: number };
}

const HANDLES = {
  RIGHT: { sourcePosition: Position.Right, targetPosition: Position.Left },
  DOWN: { sourcePosition: Position.Bottom, targetPosition: Position.Top },
  LEFT: { sourcePosition: Position.Left, targetPosition: Position.Right },
  UP: { sourcePosition: Position.Top, targetPosition: Position.Bottom },
};

/** Layered layout of React Flow nodes and edges. Rejects when ELK cannot arrange the graph. */
async function elkLayout<N extends Node, E extends Edge>(
  nodes: N[],
  edges: E[],
  opts: LayeredOptions,
  signal: AbortSignal,
): Promise<{ nodes: N[]; edges: E[] }> {
  const direction = opts.direction ?? "RIGHT";
  const { nodeSize } = opts;
  const sizes = nodes.map((n) => (typeof nodeSize === "function" ? nodeSize(n) : nodeSize));

  const result = await layoutElkGraph(
    {
      id: "root",
      layoutOptions: {
        "elk.algorithm": "layered",
        "elk.direction": direction,
        "elk.edgeRouting": opts.edgeRouting ?? "ORTHOGONAL",
        "elk.spacing.nodeNode": String(opts.nodeNode ?? 40),
        "elk.layered.spacing.nodeNodeBetweenLayers": String(opts.nodeNodeBetweenLayers ?? 80),
        "elk.layered.nodePlacement.strategy": "BRANDES_KOEPF",
        "elk.layered.feedbackEdges": "true",
        "elk.layered.crossingMinimization.strategy": "LAYER_SWEEP",
        // More sweeps than the default: fewer crossings, at little cost at this size.
        "elk.layered.thoroughness": "30",
        // Room for parallel runs, so orthogonal segments do not coincide.
        "elk.spacing.edgeEdge": "12",
        "elk.spacing.edgeNode": "16",
        "elk.layered.spacing.edgeEdgeBetweenLayers": "12",
        "elk.layered.spacing.edgeNodeBetweenLayers": "20",
        ...(opts.mergeEdges ? { "elk.layered.mergeEdges": "true" } : {}),
        ...opts.extra,
      },
      children: nodes.map((n, i) => ({ id: n.id, ...sizes[i]! })),
      edges: edges.map((e) => ({ id: e.id, sources: [e.source], targets: [e.target] })),
    },
    signal,
  );

  const at = new Map((result.children ?? []).map((c) => [c.id, { x: c.x ?? 0, y: c.y ?? 0 }]));
  const routes = new Map(
    (result.edges ?? []).map((e) => [
      e.id,
      (e.sections ?? []).flatMap((s) => [s.startPoint, ...(s.bendPoints ?? []), s.endPoint]),
    ]),
  );

  return {
    nodes: nodes.map((n, i) => ({
      ...n,
      ...HANDLES[direction],
      position: at.get(n.id) ?? n.position,
      ...(opts.pinNodeSize ? { style: { ...n.style, ...sizes[i] } } : {}),
    })),
    edges: edges.map((e) => {
      const points = routes.get(e.id) ?? [];
      const s = at.get(e.source);
      const t = at.get(e.target);
      const first = points[0];
      const last = points[points.length - 1];
      if (!first || !last || points.length < 2 || !s || !t) return e;
      const elkRoute: ElkRoute = {
        points,
        sourceOffset: { x: first.x - s.x, y: first.y - s.y },
        targetOffset: { x: last.x - t.x, y: last.y - t.y },
        expected: { sx: s.x, sy: s.y, tx: t.x, ty: t.y },
      };
      return { ...e, data: { ...e.data, elkRoute } };
    }),
  };
}

export interface ElkGraph {
  nodes: Node[];
  edges: Edge[];
  options: LayeredOptions;
}

/**
 * The state of a canvas whose graph ELK arranges. Memoize `graph`: each new one is laid out,
 * while the previous one stays on screen. `moved` are saved positions of dragged nodes; they
 * are applied when a layout lands and do not start one.
 */
export function useElkGraph(graph: ElkGraph | null, moved?: Record<string, Point>) {
  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  /** Counts the layouts that landed: 0 until there is something to show. */
  const [version, setVersion] = useState(0);
  const [laying, setLaying] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [attempt, setAttempt] = useState(0);
  const arranged = useRef<Node[]>([]);
  const saved = useRef(moved);
  useEffect(() => {
    saved.current = moved;
  }, [moved]);

  useEffect(() => {
    if (!graph) return;
    const stop = new AbortController();
    setLaying(true);
    setError(null);
    elkLayout(graph.nodes, graph.edges, graph.options, stop.signal)
      .then((result) => {
        if (stop.signal.aborted) return;
        arranged.current = result.nodes;
        setNodes(
          result.nodes.map((n) => ({ ...n, position: saved.current?.[n.id] ?? n.position })),
        );
        setEdges(result.edges);
        setVersion((v) => v + 1);
      })
      .catch((err: unknown) => {
        if (!stop.signal.aborted) setError(err);
      })
      .finally(() => {
        if (!stop.signal.aborted) setLaying(false);
      });
    return () => stop.abort();
  }, [graph, attempt, setNodes, setEdges]);

  return {
    nodes,
    edges,
    onNodesChange,
    onEdgesChange,
    version,
    laying,
    error,
    retry: () => setAttempt((n) => n + 1),
    /** Puts every node back where the layout had it. */
    reset: () => {
      setNodes([...arranged.current]);
      setVersion((v) => v + 1);
    },
  };
}
