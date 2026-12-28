"use client";

/** The result of one simulation run: scores, distributions, downloads. */

import { useRef, useState, type ReactNode } from "react";
import { Download } from "lucide-react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip as RTooltip,
  XAxis,
  YAxis,
} from "recharts";
import { toast } from "sonner";

import { CHART_CHROME, CHART_TOOLTIP_STYLE, KpiGrid, KpiTile } from "@/components/dashboards/kit";
import { PanelSection } from "@/components/module-panel";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogMedia,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { api } from "@/lib/api";
import { formatDuration } from "@/lib/format";

import ArrivalsComparison from "../widgets/ArrivalsComparison";
import CycleTimeComparison from "../widgets/CycleTimeComparison";
import FidelityScorecard from "../widgets/FidelityScorecard";
import { COLORS, LegendDots } from "../widgets/_kit";
import { CANONICAL_RESULT_HEADERS, type AgentSimResult } from "./queries";

type ExportFormat = "csv" | "xes";

/** One simulated run as offered by the download picker. */
type DownloadEntry = { index: number; cases?: number; events?: number };

const EXPORT_FORMATS: { id: ExportFormat; label: string; hint: string }[] = [
  {
    id: "csv",
    label: "CSV",
    hint: "Flat table – opens in Excel and re-imports into Mate.",
  },
  {
    id: "xes",
    label: "XES",
    hint: "IEEE 1849 event log – the standard for process-mining tools.",
  },
];

async function download(logId: string, index: number, format: ExportFormat) {
  try {
    const r = await api<{ status: string; content?: string; filename?: string }>(
      `/api/v1/modules/agentsimulator/simulated-log?log_id=${encodeURIComponent(logId)}&run=${index}&format=${format}`,
      { headers: CANONICAL_RESULT_HEADERS },
    );
    if (r.status !== "ready" || !r.content) {
      toast("No simulated log to download yet.");
      return;
    }
    const mime = format === "xes" ? "application/xml" : "text/csv";
    const url = URL.createObjectURL(new Blob([r.content], { type: mime }));
    const a = document.createElement("a");
    a.href = url;
    a.download = r.filename ?? `simulated_log_${index + 1}.${format}`;
    a.click();
    URL.revokeObjectURL(url);
  } catch {
    toast.error("Download failed.");
  }
}

export function Results({ logId, data }: { logId: string; data: AgentSimResult }) {
  // The run whose format picker is open; `null` = dialog closed.
  const [picking, setPicking] = useState<DownloadEntry | null>(null);
  // Caches written before per-run downloads carry no `downloads` list but do
  // hold run 0 under the legacy cache key - offer that single download.
  const downloads: DownloadEntry[] = data.downloads?.length ? data.downloads : [{ index: 0 }];
  return (
    <>
      <PanelSection
        title="Simulation fidelity"
        description="Distance of each simulated log to the real test log, averaged over the runs (± std). Lower is better; useful above all for comparing configurations."
        actions={
          <>
            <Badge variant="secondary">{data.params?.mode}</Badge>
            <Badge variant="outline">{data.simulation?.num_logs ?? 0} logs</Badge>
            {data.runtime_seconds != null && (
              <Badge variant="outline">{formatDuration(data.runtime_seconds)}</Badge>
            )}
          </>
        }
        contentClassName="space-y-2"
      >
        <FidelityScorecard logId={logId} />
        <KpiGrid minTileWidth={115}>
          <KpiTile
            label="Test cases"
            value={`${data.test?.cases ?? "–"}`}
            hint={`${data.test?.events ?? "–"} events`}
          />
          <KpiTile label="Sim cases / run" value={`${data.simulation?.avg_cases ?? "–"}`} />
          <KpiTile
            label="Real cycle (median)"
            value={hours(data.cycle_time?.real_stats.median_h)}
          />
          <KpiTile
            label="Sim cycle (median)"
            value={hours(data.cycle_time?.sim_stats.median_h)}
          />
        </KpiGrid>
      </PanelSection>

      <PanelSection title="Real vs simulated distributions">
        <Tabs defaultValue="cycle">
          {/* Scrolls sideways on a phone; the list has a fixed height and cannot wrap. */}
          <div className="overflow-x-auto">
            <TabsList>
              <TabsTrigger value="cycle">Cycle time</TabsTrigger>
              <TabsTrigger value="arrivals">Arrivals</TabsTrigger>
              <TabsTrigger value="activities">Activity mix</TabsTrigger>
              <TabsTrigger value="circadian">Time of day</TabsTrigger>
              <TabsTrigger value="handover">Handovers</TabsTrigger>
            </TabsList>
          </div>
          <TabsContent value="cycle">
            <ChartBox caption={cycleCaption(data)}>
              <CycleTimeComparison logId={logId} />
            </ChartBox>
          </TabsContent>
          <TabsContent value="arrivals">
            <ChartBox caption="New cases started over elapsed time (each log from its own start).">
              <ArrivalsComparison logId={logId} />
            </ChartBox>
          </TabsContent>
          <TabsContent value="activities">
            <ChartBox caption="Activity execution counts (per-run average for simulated).">
              <WithLegend>
                <ActivityMix data={data} />
              </WithLegend>
            </ChartBox>
          </TabsContent>
          <TabsContent value="circadian">
            <ChartBox caption="Events by hour of day, in UTC – does the simulator respect working hours?">
              <WithLegend>
                <Circadian data={data} />
              </WithLegend>
            </ChartBox>
          </TabsContent>
          <TabsContent value="handover">
            <HandoverPanels data={data} />
          </TabsContent>
        </Tabs>
      </PanelSection>

      <PanelSection
        title={`Simulated ${downloads.length === 1 ? "log" : `logs (${downloads.length})`}`}
        description="Each run is one synthetic log generated by the same model; pick CSV or XES when downloading."
        contentClassName="space-y-3"
      >
        <div className="flex flex-wrap gap-1.5">
          {downloads.map((d) => (
            <Button key={d.index} onClick={() => setPicking(d)} size="sm" variant="outline">
              <Download className="h-4 w-4" aria-hidden />
              Run {d.index + 1}
              {d.cases != null && <span className="text-muted-foreground">· {d.cases} cases</span>}
            </Button>
          ))}
        </div>
        <PreviewTable data={data} />
      </PanelSection>

      <DownloadFormatDialog
        run={picking}
        onClose={() => setPicking(null)}
        onPick={(index, format) => {
          setPicking(null);
          void download(logId, index, format);
        }}
      />
    </>
  );
}

/** Format picker shown when a run's download button is clicked. */
function DownloadFormatDialog({
  run,
  onClose,
  onPick,
}: {
  run: DownloadEntry | null;
  onClose: () => void;
  onPick: (index: number, format: ExportFormat) => void;
}) {
  // Radix unmounts the content on close, so the label/counts are read from the
  // last non-null run to avoid text flicker during the exit animation.
  const shown = useRef<DownloadEntry | null>(null);
  if (run) shown.current = run;
  const entry = run ?? shown.current;

  return (
    <AlertDialog open={run != null} onOpenChange={(open) => !open && onClose()}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogMedia>
            <Download aria-hidden />
          </AlertDialogMedia>
          <AlertDialogTitle>Download run {(entry?.index ?? 0) + 1}</AlertDialogTitle>
          <AlertDialogDescription>
            {entry?.cases != null
              ? `${entry.cases} cases${entry.events != null ? `, ${entry.events} events` : ""} – choose a format.`
              : "Choose a format for the simulated log."}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="grid gap-2 sm:grid-cols-2">
          {EXPORT_FORMATS.map((f) => (
            <button
              key={f.id}
              type="button"
              onClick={() => entry && onPick(entry.index, f.id)}
              className="rounded-md border border-border/60 bg-card/40 p-3 text-left transition-colors hover:border-primary hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              <span className="flex items-center gap-1.5 text-sm font-medium">
                <Download className="h-4 w-4 text-primary" aria-hidden />
                {f.label}
              </span>
              <span className="mt-1 block text-xs text-muted-foreground">{f.hint}</span>
            </button>
          ))}
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel size="sm">Cancel</AlertDialogCancel>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

function ChartBox({ caption, children }: { caption?: string; children: ReactNode }) {
  return (
    <div className="space-y-2 pt-3">
      <div className="h-72 w-full">{children}</div>
      {caption && <p className="text-[11px] text-muted-foreground">{caption}</p>}
    </div>
  );
}

function WithLegend({ children }: { children: ReactNode }) {
  return (
    <div className="flex h-full min-h-0 flex-col gap-1">
      <LegendDots />
      <div className="min-h-0 flex-1">{children}</div>
    </div>
  );
}

function ActivityMix({ data }: { data: AgentSimResult }) {
  const rows = data.activities ?? [];
  return (
    <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
      <BarChart
        layout="vertical"
        data={rows}
        margin={{ left: 8, right: 16, top: 4, bottom: 4 }}
      >
        <CartesianGrid stroke={CHART_CHROME.grid} horizontal={false} />
        <XAxis
          type="number"
          tick={{ fontSize: 10 }}
          stroke="currentColor"
          className="text-muted-foreground"
        />
        <YAxis
          type="category"
          dataKey="activity"
          interval={0}
          width={120}
          tick={{ fontSize: 10 }}
          stroke="currentColor"
          className="text-muted-foreground"
          tickFormatter={(v: string) => (v.length > 36 ? `${v.slice(0, 35)}…` : v)}
        />
        <RTooltip contentStyle={CHART_TOOLTIP_STYLE} cursor={{ fillOpacity: 0.08 }} />
        <Bar dataKey="real" name="Real" fill={COLORS.real} radius={[0, 2, 2, 0]} isAnimationActive={false} />
        <Bar dataKey="sim" name="Simulated" fill={COLORS.sim} radius={[0, 2, 2, 0]} isAnimationActive={false} />
      </BarChart>
    </ResponsiveContainer>
  );
}

function Circadian({ data }: { data: AgentSimResult }) {
  const rows = data.circadian ?? [];
  return (
    <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 1, height: 1 }}>
      <BarChart data={rows} margin={{ left: 0, right: 8, top: 4, bottom: 0 }}>
        <CartesianGrid stroke={CHART_CHROME.grid} vertical={false} />
        <XAxis
          dataKey="hour"
          tick={{ fontSize: 10 }}
          stroke="currentColor"
          className="text-muted-foreground"
          tickFormatter={(v) => `${v}h`}
        />
        <YAxis
          tick={{ fontSize: 10 }}
          stroke="currentColor"
          className="text-muted-foreground"
          allowDecimals={false}
        />
        <RTooltip contentStyle={CHART_TOOLTIP_STYLE} cursor={{ fillOpacity: 0.08 }} />
        <Bar dataKey="real" name="Real" fill={COLORS.real} radius={[2, 2, 0, 0]} isAnimationActive={false} />
        <Bar dataKey="sim" name="Simulated" fill={COLORS.sim} radius={[2, 2, 0, 0]} isAnimationActive={false} />
      </BarChart>
    </ResponsiveContainer>
  );
}

function HandoverPanels({ data }: { data: AgentSimResult }) {
  const h = data.handover;
  if (!h || h.resources.length === 0) {
    return <p className="pt-3 text-xs text-muted-foreground">No handover data.</p>;
  }
  return (
    <div className="space-y-2 pt-3">
      <p className="text-[11px] text-muted-foreground">
        Resource → resource handover probability (top {h.resources.length}). A faithful agent model
        reproduces who passes work to whom.
      </p>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <HandoverMatrix title="Real (test)" resources={h.resources} matrix={h.real} color={COLORS.real} />
        <HandoverMatrix title="Simulated" resources={h.resources} matrix={h.sim} color={COLORS.sim} />
      </div>
    </div>
  );
}

function HandoverMatrix({
  title,
  resources,
  matrix,
  color,
}: {
  title: string;
  resources: string[];
  matrix: number[][];
  color: string;
}) {
  const short = (r: string) => (r.length > 10 ? `${r.slice(0, 9)}…` : r);
  return (
    <div className="space-y-1">
      <div className="text-xs font-medium">{title}</div>
      <div className="overflow-x-auto">
        <table className="border-collapse text-[10px]" aria-label={`Handovers, ${title}`}>
          <thead>
            <tr>
              <td />
              {resources.map((r) => (
                <th
                  key={r}
                  scope="col"
                  title={r}
                  className="pb-1 text-left font-normal text-muted-foreground"
                  style={{ writingMode: "vertical-rl" }}
                >
                  {short(r)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {matrix.map((row, i) => (
              <tr key={i}>
                <th
                  scope="row"
                  className="pr-1 text-right font-normal text-muted-foreground"
                  title={resources[i]}
                >
                  {short(resources[i])}
                </th>
                {row.map((v, j) => (
                  <td
                    key={j}
                    className="h-6 min-w-6 border border-border/30 text-center tabular-nums"
                    style={{ background: v ? shade(color, v) : undefined }}
                    title={`${resources[i]} → ${resources[j]}: ${v}`}
                  >
                    {v ? Math.round(v * 100) : ""}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/** `color` is a CSS variable, so its strength is mixed in, not appended as hex alpha.
 * Capped at 60 % to keep the number on the cell readable in both themes. */
const shade = (color: string, v: number) =>
  `color-mix(in srgb, ${color} ${Math.round(10 + 50 * v)}%, transparent)`;

function PreviewTable({ data }: { data: AgentSimResult }) {
  const pv = data.preview;
  if (!pv || pv.rows.length === 0) {
    return <p className="text-xs text-muted-foreground">No rows to preview.</p>;
  }
  return (
    <div className="space-y-2">
      <div
        role="region"
        aria-label="Preview of run 1"
        tabIndex={0}
        className="max-h-72 overflow-auto rounded-md border border-border/60 outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
      >
        <table className="w-full text-xs">
          <thead className="sticky top-0 bg-muted">
            <tr>
              {pv.columns.map((c) => (
                <th key={c} className="px-2 py-1 text-left font-medium">
                  {c}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {pv.rows.map((row, i) => (
              <tr key={i} className="border-t border-border/40">
                {row.map((cell, j) => (
                  <td key={j} className="whitespace-nowrap px-2 py-1 tabular-nums">
                    {cell}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-[11px] text-muted-foreground">
        Showing {pv.rows.length} of {pv.total} events from run 1.
      </p>
    </div>
  );
}

/** Hours as every other module shows a duration. */
const hours = (h: number | null | undefined) => formatDuration(h == null ? null : h * 3600);

function cycleCaption(data: AgentSimResult): string {
  const r = data.cycle_time?.real_stats;
  const s = data.cycle_time?.sim_stats;
  if (!r || !s) return "Case-duration distribution.";
  return `Case duration – real median ${hours(r.median_h)} / p90 ${hours(r.p90_h)} · simulated median ${hours(s.median_h)} / p90 ${hours(s.p90_h)}.`;
}
