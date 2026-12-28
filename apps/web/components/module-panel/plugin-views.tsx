"use client";

import { lazy, Suspense, useMemo, useState } from "react";
import { ArrowDown, ArrowUp } from "lucide-react";

import { PanelNotice } from "@/components/module-panel";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { cn } from "@/lib/cn";

/**
 * Draws what a third-party plugin (Ocelescope, ProM) returned.
 *
 * Everything in a view comes from code the platform did not write. It reaches the page as
 * React text, or as an image the browser does not run scripts in; never as markup.
 */

export interface GraphNodeView {
  id: string;
  label?: string | null;
  shape: "circle" | "triangle" | "rectangle" | "diamond" | "hexagon";
  color?: string | null;
  border_color?: string | null;
  width?: number | null;
  height?: number | null;
  label_pos?: "top" | "center" | "bottom";
  double_border?: boolean;
  tokens?: number | null;
}

export interface GraphEdgeView {
  id: string;
  source: string;
  target: string;
  label?: string | null;
  color?: string | null;
  dashed?: boolean;
  bold?: boolean;
  start_arrow?: string | null;
  end_arrow?: string | null;
}

export interface PlotlyTrace {
  type?: string;
  name?: string;
  x?: unknown[];
  y?: unknown[];
  labels?: unknown[];
  values?: unknown[];
  mode?: string;
  orientation?: "v" | "h";
}

export interface PlotlyFigure {
  data?: PlotlyTrace[];
  layout?: Record<string, unknown>;
}

interface TableColumnView {
  id: string;
  label?: string | null;
  data_type: string;
  visible?: boolean;
}

export type PluginViewData =
  | { type: "graph"; nodes: GraphNodeView[]; edges: GraphEdgeView[] }
  | { type: "table"; caption?: string | null; columns: TableColumnView[]; rows: Record<string, unknown>[] }
  | { type: "plotly"; figure: PlotlyFigure }
  | { type: "svg"; svg: string }
  | { type: "dot"; dot: string; svg: string | null }
  | { type: "json"; text: string; truncated?: boolean }
  | { type: "error"; message: string };

// React Flow with ELK, and recharts: fetched by the first result that needs them.
const PluginGraph = lazy(() => import("@/components/module-panel/plugin-graph"));
const PluginChart = lazy(() => import("@/components/module-panel/plugin-chart"));

export function PluginView({ view }: { view: PluginViewData }) {
  switch (view.type) {
    case "graph":
      return (
        <Suspense fallback={<Skeleton className="h-[560px] w-full rounded-xl" />}>
          <PluginGraph nodes={view.nodes} edges={view.edges} />
        </Suspense>
      );
    case "table":
      return (
        <div className="space-y-2">
          {view.caption && <p className="text-sm text-muted-foreground">{view.caption}</p>}
          <PluginTable columns={view.columns} rows={view.rows} />
        </div>
      );
    case "plotly":
      return (
        <Suspense fallback={<Skeleton className="h-[360px] w-full" />}>
          <PluginChart figure={view.figure} />
        </Suspense>
      );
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
          <SourceText text={view.dot} />
        </div>
      );
    case "json":
      return (
        <div className="space-y-2">
          <p className="text-xs text-muted-foreground">
            The plugin gives this result no visualization; it is shown as data.
            {view.truncated && " (Cut off - download the result for all of it.)"}
          </p>
          <SourceText text={view.text} />
        </div>
      );
    case "error":
      return <PanelNotice tone="error">{view.message}</PanelNotice>;
  }
}

export function SourceText({ text }: { text: string }) {
  return (
    <pre
      tabIndex={0}
      className="max-h-[480px] overflow-auto rounded-md border bg-muted/40 p-3 font-mono text-xs leading-relaxed"
    >
      {text}
    </pre>
  );
}

/**
 * Plugin SVG as an <img>: scripts and external loads inside it never run. A `data:` address,
 * not `blob:`, because a blob opened in a new tab runs its scripts with this site's rights.
 */
function SvgImage({ svg }: { svg: string }) {
  const src = useMemo(() => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`, [svg]);
  const [failed, setFailed] = useState(false);
  if (failed) return <PanelNotice tone="error">The plugin returned an image that cannot be drawn.</PanelNotice>;
  return (
    <div className="overflow-auto rounded-md border bg-white p-2">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={src} alt="Plugin result" className="mx-auto max-w-full" onError={() => setFailed(true)} />
    </div>
  );
}

/** At most this many cells are in the page, whatever the plugin returns. */
const MAX_CELLS = 3_000;
const MAX_CELL_CHARS = 300;

/** One long text must not push the other columns out of sight. */
function LongText({ text }: { text: string }) {
  return text.length > 60 ? <div className="w-96 whitespace-normal break-words">{text}</div> : text;
}

export function PluginTable({ columns, rows }: { columns: TableColumnView[]; rows: Record<string, unknown>[] }) {
  const cols = useMemo(() => columns.filter((c) => c.visible !== false), [columns]);
  const [sort, setSort] = useState<{ id: string; dir: 1 | -1 } | null>(null);
  const [page, setPage] = useState(0);
  const size = Math.max(10, Math.min(100, Math.floor(MAX_CELLS / Math.max(1, cols.length))));
  const sorted = useMemo(() => {
    if (!sort) return rows;
    const collator = new Intl.Collator();
    return [...rows].sort((a, b) => {
      const x = a[sort.id];
      const y = b[sort.id];
      if (x === y) return 0;
      if (x === null || x === undefined) return 1;
      if (y === null || y === undefined) return -1;
      return (typeof x === "number" && typeof y === "number" ? x - y : collator.compare(String(x), String(y))) * sort.dir;
    });
  }, [rows, sort]);

  if (rows.length === 0) return <p className="text-sm text-muted-foreground">The table has no rows.</p>;
  const from = page * size;
  const to = Math.min(rows.length, from + size);
  return (
    <div className="space-y-2">
      <div className="overflow-hidden rounded-md border [&>[data-slot=table-container]]:max-h-[520px]">
        <Table>
          <TableHeader className="sticky top-0 z-10 bg-card">
            <TableRow>
              {cols.map((c) => {
                const dir = sort?.id === c.id ? sort.dir : null;
                const Arrow = dir === -1 ? ArrowDown : ArrowUp;
                return (
                  <TableHead
                    key={c.id}
                    aria-sort={dir === null ? undefined : dir === 1 ? "ascending" : "descending"}
                    className={cn(c.data_type === "number" && "text-right")}
                  >
                    <button
                      type="button"
                      className="inline-flex cursor-pointer items-center gap-1 rounded-sm font-medium outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring"
                      onClick={() => {
                        setSort({ id: c.id, dir: dir === 1 ? -1 : 1 });
                        setPage(0);
                      }}
                    >
                      {c.label ?? c.id}
                      {dir !== null && <Arrow className="size-3" aria-hidden />}
                    </button>
                  </TableHead>
                );
              })}
            </TableRow>
          </TableHeader>
          <TableBody>
            {sorted.slice(from, to).map((r, i) => (
              <TableRow key={from + i}>
                {cols.map((c) => (
                  <TableCell key={c.id} className={cn(c.data_type === "number" && "text-right tabular-nums")}>
                    <LongText text={cellText(r[c.id])} />
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span role="status" className="tabular-nums">
          Rows {(from + 1).toLocaleString()}–{to.toLocaleString()} of {rows.length.toLocaleString()}
        </span>
        {rows.length > size && (
          <span className="flex gap-2">
            <Button size="sm" variant="outline" disabled={page === 0} onClick={() => setPage((p) => p - 1)}>
              Previous
            </Button>
            <Button size="sm" variant="outline" disabled={to === rows.length} onClick={() => setPage((p) => p + 1)}>
              Next
            </Button>
          </span>
        )}
      </div>
    </div>
  );
}

function cellText(v: unknown): string {
  if (v === null || v === undefined) return "";
  if (typeof v === "number") return v.toLocaleString(undefined, { maximumFractionDigits: 4 });
  const text = typeof v === "object" ? JSON.stringify(v) : String(v);
  return text.length > MAX_CELL_CHARS ? `${text.slice(0, MAX_CELL_CHARS)}…` : text;
}
