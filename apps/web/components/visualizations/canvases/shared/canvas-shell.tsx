"use client";

import { useCallback, useEffect, useRef, type ReactNode } from "react";
import {
  Background,
  BackgroundVariant,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  SelectionMode,
  useNodesInitialized,
  useReactFlow,
  useStore,
  useStoreApi,
  type Edge,
  type EdgeMouseHandler,
  type EdgeTypes,
  type Node,
  type NodeMouseHandler,
  type NodeTypes,
  type OnEdgesChange,
  type OnNodeDrag,
  type OnNodesChange,
  type ReactFlowProps,
  type Rect,
  type Viewport,
} from "@xyflow/react";

import "@xyflow/react/dist/style.css";

import { cn } from "@/lib/cn";
import { saveBlob } from "@/lib/download";
import { toastError } from "@/lib/toast";
import { CANVAS_HEIGHT, useCanvasIdleVisibility, useFullscreen } from "./canvas-controls";
import {
  CanvasBusyChip,
  CanvasControlCluster,
  type CanvasResetSlotProps,
  type CanvasSettingsSlotProps,
} from "./canvas-toolbar";

// Module panels reach the layout and its edges through this file: it is on their import list.
export * from "./edge-common";
export { ElkEdge } from "./elk-edge";
export { useElkGraph, type ElkGraph, type ElkRoute, type LayeredOptions } from "./elk-layout";

interface CanvasShellProps extends CanvasSettingsSlotProps, CanvasResetSlotProps {
  nodes: Node[];
  edges: Edge[];
  nodeTypes?: NodeTypes;
  edgeTypes?: EdgeTypes;
  fitViewKey?: string | number;
  className?: string;
  miniMap?: boolean;
  showGrid?: boolean;
  /** A refetch/re-layout is in flight while the current graph stays mounted →
   *  a small "Working…" chip instead of unmounting the canvas (which would
   *  close the settings popover the user just changed something in). */
  busy?: boolean;
  /** Rare canvas-specific toolbar buttons, appended after settings + reset and
   *  before the fullscreen toggle (which always stays rightmost). */
  toolbarSlot?: ReactNode;
  /** Optional content rendered as an absolute-positioned overlay on top of
   *  the canvas – used for the click-to-inspect details panel. */
  overlay?: ReactNode;
  proOptions?: ReactFlowProps["proOptions"];
  onNodeClick?: NodeMouseHandler;
  /** Right-click on a node – e.g. to open a canvas context menu. The handler
   *  is responsible for `event.preventDefault()` to suppress the browser menu. */
  onNodeContextMenu?: NodeMouseHandler;
  onEdgeClick?: EdgeMouseHandler;
  onPaneClick?: (event: React.MouseEvent) => void;
  // The canvas component (DfgCanvas, etc.) parameterises its own state with
  // a specific `Node<TData>` – the shell doesn't need to know which, so we
  // accept the generic-erased forms.
  onNodesChange?: OnNodesChange<Node>;
  onEdgesChange?: OnEdgesChange<Edge>;
  onNodeDragStop?: OnNodeDrag<Node>;
  /** Enable rubber-band (drag-to-select) on the canvas pane. When true,
   *  left-drag creates a selection rectangle; panning moves to middle/right drag. */
  selectionOnDrag?: boolean;
  /** Override pan-on-drag buttons. Defaults to `true` (left button).
   *  Pass `[1, 2]` to restrict panning to middle + right buttons. */
  panOnDrag?: boolean | number[];
  onSelectionChange?: (params: { nodes: Node[]; edges: Edge[] }) => void;
}

// All minimap nodes use a single neutral grey so the minimap reads as a
// structural overview rather than adding a second colour legend.
// Pre-resolved RGB – CSS vars and oklch() in SVG presentation attributes are
// inconsistent across browsers.
const minimapNodeColor = (_node: Node): string => "rgb(148, 163, 184)"; // slate-400

/** Movement below this (px, canvas space) is a click, not a drag – see below. */
const DRAG_PERSIST_THRESHOLD_PX = 2;

const FIT_PADDING = 0.1;
/** Below this zoom node labels can no longer be read. */
const READABLE_ZOOM = 0.6;
const EDGE_MARGIN_PX = 24;

/** Where to open a graph that would be unreadable if fitted whole; `null` if it fits. */
function readableViewport(
  bounds: Rect,
  nodes: Rect[],
  pane: { width: number; height: number },
): Viewport | null {
  const zoom = READABLE_ZOOM;
  const room = 1 - 2 * FIT_PADDING;
  if (bounds.width * zoom <= pane.width * room && bounds.height * zoom <= pane.height * room) {
    return null;
  }
  const centred = (size: number, start: number, length: number) =>
    size / 2 - (start + length / 2) * zoom;
  const tooTall = bounds.height * zoom > pane.height - 2 * EDGE_MARGIN_PX;
  const tooWide = bounds.width * zoom > pane.width - 2 * EDGE_MARGIN_PX;
  // Too big both ways: the topmost node is where a top-down graph starts.
  const top = nodes.reduce((a, b) => (b.y < a.y ? b : a));
  return {
    zoom,
    x: !tooWide
      ? centred(pane.width, bounds.x, bounds.width)
      : tooTall
        ? centred(pane.width, top.x, top.width)
        : EDGE_MARGIN_PX - bounds.x * zoom,
    y: tooTall
      ? EDGE_MARGIN_PX - bounds.y * zoom
      : centred(pane.height, bounds.y, bounds.height),
  };
}

function CanvasInner({
  nodes,
  edges,
  nodeTypes,
  edgeTypes,
  fitViewKey,
  miniMap = true,
  showGrid = true,
  busy = false,
  toolbarSlot,
  overlay,
  proOptions,
  onNodeClick,
  onNodeContextMenu,
  onEdgeClick,
  onPaneClick,
  onNodesChange,
  onEdgesChange,
  onNodeDragStop,
  selectionOnDrag = false,
  panOnDrag = true,
  onSelectionChange,
  settings,
  settingsLabel,
  settingsClassName,
  onReset,
  resetLabel,
  resetTitle,
  resetDescription,
  resetConfirmLabel,
  isFullscreen,
  onToggleFullscreen,
}: Omit<CanvasShellProps, "className"> & {
  isFullscreen: boolean;
  onToggleFullscreen: () => void;
}) {
  const { fitView, zoomIn, zoomOut, getNodes, getNodesBounds, setViewport } = useReactFlow();
  const store = useStoreApi();
  const lastKey = useRef<string | number | undefined>(undefined);

  // Minimap is hidden by default and fades in only while the user actively
  // pans/zooms/drags (see the activity handlers below), auto-hiding on idle.
  const { visible: minimapVisible, notifyActivity } = useCanvasIdleVisibility({ idleMs: 1200 });

  // How a graph is framed when it opens: whole if its labels stay readable, else its
  // start at a readable zoom (a long chain fitted whole is a thin line of dots). The
  // toolbar's "Fit to view" still shows everything.
  const frame = useCallback(
    (duration = 0) => {
      const graph = getNodes();
      const { width, height } = store.getState();
      if (graph.length === 0 || width === 0 || height === 0) return;
      const viewport = readableViewport(
        getNodesBounds(graph),
        graph.map((n) => getNodesBounds([n])),
        { width, height },
      );
      if (viewport) void setViewport(viewport, { duration });
      else void fitView({ duration, padding: FIT_PADDING });
    },
    [fitView, getNodes, getNodesBounds, setViewport, store],
  );

  // Set once a person pans or zooms: from then on the view is theirs to keep.
  const moved = useRef(false);

  useEffect(() => {
    if (fitViewKey !== lastKey.current) {
      lastKey.current = fitViewKey;
      moved.current = false;
      // Defer to next paint so dagre positions are committed first.
      const id = requestAnimationFrame(() => frame(200));
      return () => cancelAnimationFrame(id);
    }
  }, [fitViewKey, frame]);

  // Exact initial framing. The `fitView` prop (and any mount-time rAF) can run
  // before React Flow's ResizeObserver has measured node dimensions — the fit
  // then uses zero/stale heights and leaves the graph mis-framed. Re-fit once
  // when all nodes report measured; gated to a single run so later node
  // additions (e.g. filter sliders) never yank the user's viewport.
  const nodesInitialized = useNodesInitialized();
  const didInitFit = useRef(false);
  useEffect(() => {
    if (!nodesInitialized || didInitFit.current) return;
    didInitFit.current = true;
    const id = requestAnimationFrame(() => frame());
    return () => cancelAnimationFrame(id);
  }, [nodesInitialized, frame]);

  // Re-fit when entering/leaving fullscreen (the viewport just resized). Skip
  // the initial run – the `fitView` prop already frames the graph on mount.
  const didMountFs = useRef(false);
  useEffect(() => {
    if (!didMountFs.current) {
      didMountFs.current = true;
      return;
    }
    const id = requestAnimationFrame(() => frame(200));
    return () => cancelAnimationFrame(id);
  }, [isFullscreen, frame]);

  // A card that is resized, or a side panel that opens, would leave the graph half
  // outside its frame.
  const paneWidth = useStore((state) => state.width);
  useEffect(() => {
    if (!didInitFit.current || moved.current || paneWidth === 0) return;
    const id = setTimeout(() => frame(200), 150);
    return () => clearTimeout(id);
  }, [paneWidth, frame]);

  const onFit = useCallback(() => fitView({ duration: 200, padding: FIT_PADDING }), [fitView]);

  const paneRef = useRef<HTMLDivElement>(null);
  const onDownloadImage = useCallback(async () => {
    const viewport = paneRef.current?.querySelector<HTMLElement>(".react-flow__viewport");
    if (!viewport) return;
    try {
      const { graphToPng } = await import("@/lib/graph-image");
      const background = getComputedStyle(document.body).backgroundColor;
      saveBlob(await graphToPng(viewport, getNodesBounds(getNodes()), background), "graph.png");
    } catch {
      toastError("This browser could not draw the graph as an image. Try Chrome, Edge or Firefox.");
    }
  }, [getNodes, getNodesBounds]);

  // Persist-on-drag guard, applied for every canvas. A plain click can end as a
  // zero-distance "drag" (React Flow still fires onNodeDragStop), and a canvas
  // that persists dragged positions would freeze the node wherever it happened
  // to sit – including mid-layout-animation. Only forward drags that actually
  // moved the node; belt to `nodeDragThreshold` below.
  const dragStartPos = useRef<{ x: number; y: number } | null>(null);
  const handleNodeDragStart = useCallback<OnNodeDrag<Node>>((_, node) => {
    dragStartPos.current = { x: node.position.x, y: node.position.y };
  }, []);
  const handleNodeDragStop = useCallback<OnNodeDrag<Node>>(
    (event, node, dragged) => {
      const from = dragStartPos.current;
      dragStartPos.current = null;
      if (
        from &&
        Math.abs(from.x - node.position.x) <= DRAG_PERSIST_THRESHOLD_PX &&
        Math.abs(from.y - node.position.y) <= DRAG_PERSIST_THRESHOLD_PX
      ) {
        return;
      }
      onNodeDragStop?.(event, node, dragged);
    },
    [onNodeDragStop],
  );

  return (
    // Fade the whole canvas in once it mounts with data – charts/graphs land
    // softly instead of popping. Opacity-only, so xyflow's own layout math is
    // unaffected; runtime external => module canvases inherit this free.
    <div
      ref={paneRef}
      // Handles never transition: our reduced-motion rule gives every element a transition of
      // 0.01ms, and React Flow would measure a handle that changes side at its old place.
      className="relative h-full w-full animate-in fade-in-0 duration-300 [&_[data-handlepos]]:transition-none"
      // Wheel-zoom and pointer-pan are extra activity signals that RF's
      // onMove* may not cover on every browser; capture-phase so RF can't
      // swallow them first.
      onWheelCapture={notifyActivity}
      onPointerDownCapture={notifyActivity}
    >
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        proOptions={proOptions ?? { hideAttribution: true }}
        onMoveStart={(event) => {
          // `event` is null when the code moves the view, not a person.
          if (event) moved.current = true;
          notifyActivity();
        }}
        onMove={notifyActivity}
        onNodeDrag={notifyActivity}
        nodesDraggable
        // Without a threshold a plain CLICK counts as a drag (React Flow
        // default 0) and fires onNodeDragStop — canvases that persist dragged
        // positions then freeze a node wherever it happened to be, including
        // mid-layout-animation. Require real movement before drag semantics.
        nodeDragThreshold={2}
        nodesConnectable={false}
        nodesFocusable
        edgesFocusable
        elementsSelectable
        selectNodesOnDrag={false}
        selectionOnDrag={selectionOnDrag}
        selectionMode={SelectionMode.Partial}
        panOnDrag={panOnDrag}
        zoomOnScroll
        panOnScroll
        fitView
        fitViewOptions={{ padding: FIT_PADDING }}
        minZoom={0.1}
        maxZoom={2}
        onNodeClick={onNodeClick}
        onNodeContextMenu={onNodeContextMenu}
        onEdgeClick={onEdgeClick}
        onPaneClick={onPaneClick}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        onNodeDragStart={handleNodeDragStart}
        onNodeDragStop={handleNodeDragStop}
        onSelectionChange={onSelectionChange}
        defaultEdgeOptions={{
          interactionWidth: 24,
          focusable: true,
          selectable: true,
        }}
      >
        {showGrid && (
          <Background variant={BackgroundVariant.Dots} gap={20} size={1} className="!bg-background" />
        )}
        {miniMap && (
          // `miniMap` is the enable flag (store gate via `general.showMinimap`);
          // opacity is the interaction gate. `<MiniMap>` positions itself
          // absolutely, so the static wrapper only fades the subtree.
          <div
            className={cn(
              "transition-opacity duration-300",
              minimapVisible ? "opacity-100" : "pointer-events-none opacity-0",
            )}
          >
            <MiniMap
              pannable
              zoomable
              className="!border !border-border !bg-card !rounded-md overflow-hidden shadow-sm"
              maskColor="rgba(0, 0, 0, 0.15)"
              maskStrokeColor="rgba(0, 0, 0, 0.4)"
              maskStrokeWidth={1}
              nodeColor={minimapNodeColor}
              nodeStrokeColor="rgba(0, 0, 0, 0.6)"
              nodeStrokeWidth={2}
              nodeBorderRadius={3}
              offsetScale={4}
            />
          </div>
        )}
      </ReactFlow>

      <CanvasControlCluster
        onZoomIn={() => {
          moved.current = true;
          void zoomIn({ duration: 150 });
        }}
        onZoomOut={() => {
          moved.current = true;
          void zoomOut({ duration: 150 });
        }}
        onFit={onFit}
        onDownloadImage={nodes.length > 0 ? onDownloadImage : undefined}
        isFullscreen={isFullscreen}
        onToggleFullscreen={onToggleFullscreen}
        settings={settings}
        settingsLabel={settingsLabel}
        settingsClassName={settingsClassName}
        onReset={onReset}
        resetLabel={resetLabel}
        resetTitle={resetTitle}
        resetDescription={resetDescription}
        resetConfirmLabel={resetConfirmLabel}
        extra={toolbarSlot}
      />

      {busy && <CanvasBusyChip />}

      {overlay}
    </div>
  );
}

export function CanvasShell(props: CanvasShellProps) {
  // The sized outer div is the fullscreen target, so the toolbar + minimap go
  // fullscreen with the canvas.
  const containerRef = useRef<HTMLDivElement>(null);
  const { isFullscreen, toggle } = useFullscreen(containerRef);
  return (
    <div
      ref={containerRef}
      className={props.className ?? cn(CANVAS_HEIGHT, "w-full overflow-hidden rounded-xl border bg-card")}
    >
      <ReactFlowProvider>
        <CanvasInner {...props} isFullscreen={isFullscreen} onToggleFullscreen={toggle} />
      </ReactFlowProvider>
    </div>
  );
}

const NOTHING: never[] = [];

/**
 * A message where the graph would be. The settings stay in reach, because another choice
 * there is often the way out.
 */
export function CanvasMessage({
  settings,
  busy,
  children,
}: {
  settings?: ReactNode;
  busy?: boolean;
  children: ReactNode;
}) {
  return (
    <CanvasShell
      nodes={NOTHING}
      edges={NOTHING}
      miniMap={false}
      settings={settings}
      busy={busy}
      overlay={
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center p-4">
          <div className="pointer-events-auto max-h-full max-w-full overflow-y-auto">{children}</div>
        </div>
      }
    />
  );
}
