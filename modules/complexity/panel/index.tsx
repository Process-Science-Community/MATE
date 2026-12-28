"use client";

import {
  PanelBody,
  PanelError,
  PanelLoading,
  PanelSection,
} from "@/components/module-panel";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { formatDuration, formatNumber } from "@/lib/format";

import { MetricInfoHint } from "./metric-info";
import { useComplexityMetrics, type ComplexityMetrics } from "./queries";

export default function ComplexityPanel({ logId }: { logId: string; moduleId: string }) {
  const q = useComplexityMetrics(logId);

  if (q.isLoading) return <PanelLoading />;
  if (!q.data) {
    return (
      <PanelError error={q.error} what="the complexity measures" onRetry={() => void q.refetch()} />
    );
  }

  const { basic, enriched, enriched_supported } = q.data;
  if (!enriched || !enriched_supported) return <MetricsView metrics={basic} basicOnly />;

  return (
    <Tabs defaultValue="basic" className="gap-4">
      <TabsList>
        <TabsTrigger value="basic">Basic</TabsTrigger>
        <TabsTrigger value="enriched">Enriched EPA</TabsTrigger>
      </TabsList>
      <TabsContent value="basic">
        <MetricsView metrics={basic} />
      </TabsContent>
      <TabsContent value="enriched">
        <MetricsView metrics={enriched} />
      </TabsContent>
    </Tabs>
  );
}

function MetricsView({
  metrics,
  basicOnly = false,
}: {
  metrics: ComplexityMetrics;
  /** The log lacks the XES attributes the enriched view needs. */
  basicOnly?: boolean;
}) {
  return (
    <PanelBody className="xl:grid xl:grid-cols-2 xl:items-start">
      <EntropyTable metrics={metrics} basicOnly={basicOnly} />
      <StructuralTable metrics={metrics} />
    </PanelBody>
  );
}

// ── Detailed tables ──────────────────────────────────────────────────────────

function EntropyTable({ metrics, basicOnly }: { metrics: ComplexityMetrics; basicOnly: boolean }) {
  const k = metrics.exponential_k;
  const rows: { key: string; label: string; raw: number | null; norm: number | null }[] = [
    {
      key: "variant_entropy",
      label: "Variant entropy",
      raw: metrics.variant_entropy,
      norm: metrics.normalized_variant_entropy,
    },
    {
      key: "sequence_entropy",
      label: "Sequence entropy",
      raw: metrics.sequence_entropy,
      norm: metrics.normalized_sequence_entropy,
    },
    {
      key: "sequence_entropy_linear",
      label: "Sequence entropy (linear forgetting)",
      raw: metrics.sequence_entropy_linear,
      norm: metrics.normalized_sequence_entropy_linear,
    },
    {
      key: "sequence_entropy_exponential",
      label: `Sequence entropy (exponential forgetting, k=${formatK(k)})`,
      raw: metrics.sequence_entropy_exponential,
      norm: metrics.normalized_sequence_entropy_exponential,
    },
  ];

  return (
    <PanelSection
      title="Entropy measures"
      description={
        basicOnly
          ? "Basic only: the log lacks the XES standard attributes the enriched view needs."
          : undefined
      }
    >
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="pl-0">Measure</TableHead>
            <TableHead className="text-right">Value</TableHead>
            <TableHead className="pr-0 text-right whitespace-normal">Normalised (0–1)</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((r) => (
            <TableRow key={r.key}>
              <TableCell className="w-full pl-0 whitespace-normal">
                {r.label} <MetricInfoHint metricKey={r.key} className="align-middle" />
              </TableCell>
              <TableCell className="text-right tabular-nums">{fmt(r.raw, 3)}</TableCell>
              <TableCell className="pr-0 text-right tabular-nums">{fmt(r.norm, 3)}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </PanelSection>
  );
}

function StructuralTable({ metrics }: { metrics: ComplexityMetrics }) {
  const rows: { key: string; label: string; value: string; description: string }[] = [
    {
      key: "magnitude",
      label: "Magnitude",
      value: formatNumber(metrics.magnitude),
      description: "Total events",
    },
    {
      key: "support",
      label: "Support",
      value: formatNumber(metrics.support),
      description: "Cases",
    },
    {
      key: "variety",
      label: "Variety",
      value: formatNumber(metrics.variety),
      description: "Distinct activities",
    },
    {
      key: "level_of_detail",
      label: "Level of detail",
      value: fmt(metrics.level_of_detail, 3),
      description: "Avg distinct activities per case",
    },
    {
      key: "time_granularity",
      label: "Time granularity",
      value: formatDuration(metrics.time_granularity_s),
      description: "Mean per-case min inter-event gap",
    },
    {
      key: "structure",
      label: "Structure",
      value: fmt(metrics.structure, 3),
      description: "1 − |DF edges| / variety²",
    },
    {
      key: "affinity",
      label: "Affinity",
      value: fmt(metrics.affinity, 3),
      description: "Weighted Jaccard on DF patterns",
    },
    {
      key: "trace_length",
      label: "Trace length",
      value: `${fmt(metrics.trace_length_min, 0)} / ${fmt(
        metrics.trace_length_avg,
        2,
      )} / ${fmt(metrics.trace_length_max, 0)}`,
      description: "min / avg / max",
    },
    {
      key: "distinct_traces_pct",
      label: "Distinct traces",
      value: `${fmt(metrics.distinct_traces_pct, 2)} %`,
      description: "Unique variants / cases",
    },
    {
      key: "deviation_from_random",
      label: "Deviation from random",
      value: fmt(metrics.deviation_from_random, 3),
      description: "1 − ‖transition – uniform‖",
    },
    {
      key: "lempel_ziv",
      label: "Lempel-Ziv complexity",
      value: formatNumber(metrics.lempel_ziv),
      description: "LZ78 phrases (time-ordered)",
    },
    {
      key: "pentland_task",
      label: "Pentland's task complexity",
      value: formatNumber(metrics.pentland_task),
      description: "Sum of the path lengths to the leaf states of the prefix automaton",
    },
    {
      key: "pentland_process",
      label: "Pentland's process complexity",
      value: fmt(metrics.pentland_process, 3),
      description: "10^(0.08·(1 + |DF edges| − variety))",
    },
  ];

  return (
    <PanelSection title="Selected measures">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="pl-0">Measure</TableHead>
            <TableHead className="pr-0 text-right">Value</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((r) => (
            <TableRow key={r.key}>
              <TableCell className="w-full pl-0 whitespace-normal">
                {r.label} <MetricInfoHint metricKey={r.key} className="align-middle" />
                <div className="text-xs text-muted-foreground">{r.description}</div>
              </TableCell>
              <TableCell className="pr-0 text-right align-top tabular-nums">{r.value}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </PanelSection>
  );
}

// ── Formatting helpers ───────────────────────────────────────────────────────

function fmt(v: number | null | undefined, d: number): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "–";
  if (!Number.isFinite(v)) return "–";
  if (Math.abs(v) >= 1e12) return v.toExponential(2);
  return v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
}

function formatK(k: number | undefined): string {
  if (k === undefined || k === null || Number.isNaN(k)) return "1";
  return Number.isInteger(k) ? k.toString() : k.toFixed(2);
}
