"use client";

import { lazy, Suspense, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { HardDriveUpload, Loader2, Play, Upload } from "lucide-react";
import { toast } from "sonner";

import { ChartFrame, InfoHint, KpiGrid, KpiTile } from "@/components/dashboards/kit";
import { EmptyState } from "@/components/empty-state";
import {
  PanelBody,
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelProgress,
  PanelSection,
  PanelToolbar,
  SelectField,
  usePanelJob,
} from "@/components/module-panel";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  CanvasSettings,
  CanvasSettingsSwitch,
} from "@/components/visualizations/canvases/shared/canvas-toolbar";
import { formatNumber } from "@/lib/format";

import { CONF_COLORS, DEV_BUCKETS, devColor } from "./colors";
import { DeviationChart, worstActivities } from "./deviation-chart";
import { DeviationTable } from "./deviation-table";
import { LabelReportBanner } from "./label-report";
import { ModelField } from "./model-manager";
import {
  useConformanceModels,
  useConformanceResults,
  useRunConformance,
  useRunTechnique,
  useUploadModel,
} from "./queries";
import type { ConformanceResults, Technique } from "./types";

// bpmn-js is most of this bundle; it is only evaluated once there is a diagram to draw.
const ConformanceBpmnCanvas = lazy(() => import("./canvases/ConformanceBpmnCanvas"));

const TECHNIQUES = [
  { value: "token_replay", label: "Token-based replay" },
  { value: "alignments", label: "Alignments (precise)" },
] as const;

/** One shared definition of "deviation" (KPI info + breakdown subtitle). */
const DEVIATION_EXPLAINER =
  "Steps where the recorded process differs from the reference model — either an " +
  "activity happened that the model doesn't allow, or a required activity was skipped.";

export default function ConformancePanel({ logId }: { logId: string; moduleId: string }) {
  const qc = useQueryClient();
  const [technique, setTechnique] = useState<Technique>("token_replay");
  const [problem, setProblem] = useState<string | null>(null);
  // A check has just ended and its result is on the way.
  const [landing, setLanding] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const modelsQ = useConformanceModels(logId);
  const resultsQ = useConformanceResults(logId, technique);
  const upload = useUploadModel(logId);
  const run = useRunConformance(logId);
  const job = usePanelJob(
    (ok, error) => {
      if (ok) toast.success("Conformance check complete");
      else if (error !== "cancelled") setProblem(`The check failed: ${error ?? "unknown error"}`);
      setLanding(ok);
      void qc
        .invalidateQueries({ queryKey: ["modules", "conformance", "results", logId] })
        .finally(() => setLanding(false));
    },
    { type: "module.conformance.run", logId },
  );
  // A check found again after a reload may run with the other technique.
  const { data: runs } = useRunTechnique(job.jobId);
  useEffect(() => {
    if (runs) setTechnique(runs);
  }, [runs]);
  const running = Boolean(job.jobId) || run.isPending;

  const startRun = () => {
    setProblem(null);
    run.mutate(technique, {
      onSuccess: (r) => job.follow(r.job_id),
      onError: (e) => setProblem(`The check could not start: ${e.message}`),
    });
  };

  const addModel = (file: File | undefined) => {
    if (fileRef.current) fileRef.current.value = ""; // the same file can be picked again
    if (!file) return;
    setProblem(null);
    upload.mutate(file, {
      onSuccess: (m) => {
        toast.success(`Reference model "${m.name}" ready (${m.tasks} tasks)`);
        startRun();
      },
      onError: (e) => setProblem(`“${file.name}” was not added. ${e.message}`),
    });
  };

  if (modelsQ.isLoading) return <PanelLoading toolbar />;
  if (modelsQ.isError && !modelsQ.data) {
    return (
      <PanelError
        error={modelsQ.error}
        what="the reference models"
        onRetry={() => void modelsQ.refetch()}
      />
    );
  }

  const models = modelsQ.data?.models ?? [];
  const active = modelsQ.data?.active;
  const data = resultsQ.data;

  const uploadButton = (variant: "default" | "outline") => (
    <Button
      variant={variant}
      disabled={upload.isPending || running || job.looking}
      onClick={() => fileRef.current?.click()}
    >
      {upload.isPending ? <Loader2 className="animate-spin" aria-hidden /> : <HardDriveUpload aria-hidden />}
      {upload.isPending ? "Uploading…" : "Upload BPMN"}
    </Button>
  );

  return (
    <PanelBody>
      <input
        ref={fileRef}
        type="file"
        accept=".bpmn,.xml"
        className="hidden"
        aria-label="BPMN file"
        onChange={(e) => addModel(e.target.files?.[0])}
      />

      {active && (
        <PanelToolbar
          actions={
            <>
              {uploadButton("outline")}
              <Button busy={running} disabled={job.looking} onClick={startRun}>
                {running ? <Loader2 className="animate-spin" aria-hidden /> : <Play aria-hidden />}
                {running ? "Running…" : "Run conformance"}
              </Button>
            </>
          }
        >
          <ModelField logId={logId} models={models} active={active} disabled={running} />
          <SelectField
            label="Technique"
            className="w-52"
            value={technique}
            options={TECHNIQUES}
            disabled={running}
            onChange={setTechnique}
          />
        </PanelToolbar>
      )}

      {problem && <PanelNotice tone="error">{problem}</PanelNotice>}
      {running && (
        <PanelSection>
          <PanelProgress percent={job.percent} message={job.message ?? "Waiting to start"} />
        </PanelSection>
      )}

      {!active && running ? null : !active ? (
        <EmptyState
          icon={Upload}
          title="Upload a reference BPMN"
          description="The process model you expect the log to follow, as a .bpmn or .xml file. The check starts right after the upload and shows where the cases differ from it. No model yet? Mine one in Discovery and save it with Download BPMN."
          primaryAction={uploadButton("default")}
          secondaryAction={
            <Button asChild variant="outline">
              <Link href={`/processes/${logId}/modules/discovery`}>Open Discovery</Link>
            </Button>
          }
        />
      ) : resultsQ.isLoading || (landing && !data?.ran) ? (
        <PanelLoading />
      ) : resultsQ.isError && !data?.ran ? (
        <PanelError
          error={resultsQ.error}
          what="the conformance results"
          onRetry={() => void resultsQ.refetch()}
        />
      ) : data?.ran ? (
        <Results
          key={`${data.model_hash ?? "m"}-${technique}`}
          logId={logId}
          data={data}
          technique={technique}
        />
      ) : data?.has_model === false ? (
        <EmptyState
          icon={Upload}
          title="The model's file is missing"
          description={`Upload “${active}” again, or delete it above and choose another model.`}
          primaryAction={uploadButton("default")}
        />
      ) : running ? null : (
        <EmptyState
          icon={Play}
          title={data?.stale ? "Run the check again" : "Reference model ready"}
          description={
            data?.stale
              ? "The log's data or this module has changed since the last result. Run the check again to update it."
              : "Run a conformance check to compute fitness, precision and per-activity deviations."
          }
          primaryAction={<Button onClick={startRun}>Run conformance</Button>}
        />
      )}
    </PanelBody>
  );
}

function Results({
  logId,
  data,
  technique,
}: {
  logId: string;
  data: ConformanceResults;
  technique: Technique;
}) {
  const alignments = technique === "alignments";
  const [heatmap, setHeatmap] = useState(true);
  const [labels, setLabels] = useState(true);
  const decor = useMemo(() => ({ heatmap, labels, alignments }), [heatmap, labels, alignments]);
  const kpis = data.kpis;
  const perActivity = data.per_activity ?? [];
  const worst = worstActivities(perActivity, 10);

  return (
    <>
      <LabelReportBanner report={data.label_report} />

      <PanelSection>
        <KpiGrid>
          <KpiTile
            label="Fitness"
            value={pct(kpis?.log_fitness)}
            info="How much of the recorded behaviour the model can replay. 100% means all of it."
          />
          <KpiTile
            label="Precision"
            value={pct(kpis?.precision)}
            info="How little the model allows beyond what happened. A low value means a permissive model."
          />
          <KpiTile
            label="Conforming traces"
            value={kpis ? `${kpis.perc_fit_traces.toFixed(1)}%` : "–"}
            info="The share of cases that follow the model."
          />
          <KpiTile
            label="Deviations"
            value={formatNumber(kpis?.total_deviations ?? 0)}
            info={DEVIATION_EXPLAINER}
          />
        </KpiGrid>
      </PanelSection>
      {data.precision_skipped && <PanelNotice>{data.precision_skipped}</PanelNotice>}

      <PanelSection title="Deviations on the model" contentClassName="space-y-3">
        <div className="relative h-[min(640px,70vh)] w-full overflow-hidden rounded-xl border bg-card">
          <Suspense fallback={<Skeleton className="h-full w-full" />}>
            {data.bpmn_xml && (
              <ConformanceBpmnCanvas
                xml={data.bpmn_xml}
                perActivity={perActivity}
                decor={decor}
                // Overlay toggles live in the canvas control cluster, like
                // every other canvas – never in a bar above it.
                settings={
                  <CanvasSettings>
                    <CanvasSettingsSwitch label="Heatmap" checked={heatmap} onChange={setHeatmap} />
                    <CanvasSettingsSwitch
                      label="Deviation counts"
                      checked={labels}
                      onChange={setLabels}
                    />
                  </CanvasSettings>
                }
              />
            )}
          </Suspense>
        </div>
        <Legend {...decor} />
      </PanelSection>

      {worst.length > 0 && (
        <PanelSection title="Most deviating activities" contentClassName="h-72">
          <ChartFrame>
            <DeviationChart rows={worst} />
          </ChartFrame>
        </PanelSection>
      )}

      <PanelSection
        title="Deviation breakdown"
        hint={<InfoHint label="What is a deviation?">{DEVIATION_EXPLAINER}</InfoHint>}
      >
        <DeviationTable
          logId={logId}
          perActivity={perActivity}
          perVariant={data.per_variant ?? []}
          technique={technique}
        />
      </PanelSection>
    </>
  );
}

function pct(value: number | null | undefined): string {
  return value == null ? "–" : `${(value * 100).toFixed(1)}%`;
}

/**
 * Legend mirroring exactly what the canvas paints: same colours (via
 * `CONF_COLORS` / `devColor`, the source of truth for the injected canvas CSS),
 * same discrete red buckets, and only the entries whose toggle is on.
 */
function Legend({
  heatmap,
  labels,
  alignments,
}: {
  heatmap: boolean;
  labels: boolean;
  alignments: boolean;
}) {
  if (!heatmap && !labels) return null;
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs text-muted-foreground">
      {heatmap ? (
        <>
          <LegendSwatch
            style={{ background: CONF_COLORS.ok.fill, borderColor: CONF_COLORS.ok.stroke }}
            label="Conforming — in the model and replayed without deviations"
          />
          <span className="inline-flex items-center gap-1.5">
            <span
              className="inline-flex h-3 w-10 overflow-hidden rounded-sm border"
              style={{ borderColor: devColor(1).stroke }}
              aria-hidden
            >
              {Array.from({ length: DEV_BUCKETS }, (_, i) => (
                <span
                  key={i}
                  className="h-full flex-1"
                  style={{ background: devColor((i + 1) / DEV_BUCKETS).fill }}
                />
              ))}
            </span>
            Deviating — the log breaks from the model here (darker = more deviations)
          </span>
          <LegendSwatch
            dashed
            style={{
              background: CONF_COLORS.unmatched.fill,
              borderColor: CONF_COLORS.unmatched.stroke,
            }}
            label="In the model but never in the log — check the activity name"
          />
        </>
      ) : null}
      {labels ? (
        <span className="inline-flex items-center gap-1.5">
          <span
            className="rounded-md px-1 py-px text-[10px] font-semibold leading-none text-white"
            style={{ background: CONF_COLORS.badge }}
            aria-hidden
          >
            {alignments ? "+2 −1" : "12"}
          </span>
          {alignments
            ? "+n happened in the log but not allowed by the model · −n required by the model but skipped in the log"
            : "Deviation count at this step"}
        </span>
      ) : null}
    </div>
  );
}

function LegendSwatch({
  style,
  label,
  dashed,
}: {
  style: CSSProperties;
  label: string;
  dashed?: boolean;
}) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <span
        className="h-3 w-4 rounded-sm border"
        style={{ ...style, ...(dashed ? { borderStyle: "dashed" } : null) }}
        aria-hidden
      />
      {label}
    </span>
  );
}
