"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { Play, SearchX, Sparkles } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import {
  PanelBody,
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelProgress,
  PanelSection,
  usePanelJob,
} from "@/components/module-panel";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { plainReason } from "@/lib/format";

import { ChatPanel } from "./chat-panel";
import { DocumentManager } from "./document-manager";
import { DriftTable, DriftTypeLegend } from "./drift-table";
import { ExplanationView } from "./explanation-view";
import {
  cdeKeys,
  useCdeDocuments,
  useCdeDrifts,
  useCdeExplanations,
  useCdeSetup,
  useRunExplain,
} from "./queries";

export function ConceptDriftExplainerPanel({ logId, moduleId }: { logId: string; moduleId: string }) {
  const qc = useQueryClient();
  const driftsQ = useCdeDrifts(logId);
  const setupQ = useCdeSetup(logId);
  const docsQ = useCdeDocuments(logId);
  const explanationsQ = useCdeExplanations(logId);
  const runExplain = useRunExplain(logId);

  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  // The request returns when the job is queued; the explanation is there when the job is done.
  const job = usePanelJob((ok, error) => {
    if (ok) {
      void qc.invalidateQueries({ queryKey: cdeKeys.explanations(logId) });
      toast.success("Explanation ready");
    } else if (error !== "cancelled") {
      setFailure(plainReason(error ?? "unknown error"));
    }
  }, { type: `module.${moduleId}.explain`, logId });
  const running = job.jobId !== null || runExplain.isPending;

  const drifts = useMemo(() => driftsQ.data?.drifts ?? [], [driftsQ.data]);

  if (driftsQ.isLoading) return <PanelLoading />;
  if (!driftsQ.data) {
    return (
      <PanelError
        error={driftsQ.error}
        what="the detected drifts"
        onRetry={() => void driftsQ.refetch()}
      />
    );
  }
  if (drifts.length === 0) {
    return driftsQ.data.ran ? (
      <EmptyState
        icon={SearchX}
        title="No drifts to explain"
        description="CV4CDD checked this log and found no concept drift. To see weaker signals, lower its confidence threshold on the log's Settings tab."
      />
    ) : (
      <EmptyState
        icon={Sparkles}
        title="Drift detection has not run on this data"
        description="This module explains the drifts that CV4CDD detects. Reload the page to start the detection."
      />
    );
  }

  const missingKeys = setupQ.data?.missing_keys ?? [];
  // Only once the check has answered: a run without the keys can only fail.
  const ready = setupQ.data?.missing_keys.length === 0;
  const hasIndexable = (docsQ.data?.documents ?? []).some((d) => d.indexable);
  const driftKey = drifts.some((d) => d.drift_key === selectedKey)
    ? selectedKey!
    : drifts[0].drift_key;
  const explanation = explanationsQ.data?.explanations[driftKey];

  const run = () => {
    setFailure(null);
    runExplain.mutate(
      { drift_key: driftKey },
      {
        onSuccess: (r) => job.follow(r.job_id),
        onError: (e) => setFailure(e.message),
      },
    );
  };

  return (
    <PanelBody>
      {setupQ.isError && !setupQ.data && (
        <PanelNotice tone="error">
          Explanations are off: MATE could not check whether your API keys are saved.{" "}
          <Button
            variant="link"
            size="sm"
            className="h-auto p-0"
            onClick={() => void setupQ.refetch()}
          >
            Try again
          </Button>
        </PanelNotice>
      )}
      {missingKeys.length > 0 && (
        <PanelNotice tone="warning">
          <p className="font-medium">
            Explanations are off: no {missingKeys.join(" and no ")} API key is saved.
          </p>
          <p>
            The detected drifts below are complete. To explain them, this module needs your own OpenAI
            key (the AI model) and Pinecone key (the document search). Both services receive your
            documents, OpenAI also parts of the log, and both may charge you.{" "}
            <Link href={`/modules/${moduleId}`} className="font-medium underline underline-offset-4">
              Add the keys in the module settings
            </Link>
            .
          </p>
        </PanelNotice>
      )}

      <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)]">
        <PanelSection
          title="Detected drifts"
          description="Select the drift to explain."
          actions={<DriftTypeLegend drifts={drifts} />}
          contentClassName="space-y-3"
        >
          <DriftTable drifts={drifts} selectedKey={driftKey} onSelect={setSelectedKey} />
          <div className="flex flex-wrap items-center gap-3">
            <Button size="sm" onClick={run} busy={running} disabled={!running && (job.looking || !ready || !hasIndexable)}>
              <Play aria-hidden />
              {running ? "Running…" : "Run analysis"}
            </Button>
            {ready && docsQ.data && !hasIndexable && (
              <p className="text-xs text-muted-foreground">
                Upload and re-index at least one dated document before running.
              </p>
            )}
          </div>
          {job.jobId && <PanelProgress percent={job.percent} message={job.message} />}
          {failure && <PanelNotice tone="error">Explanation failed: {failure}</PanelNotice>}
        </PanelSection>

        <PanelSection
          title="Context documents"
          description={
            <>
              PDF, DOCX, PPTX, TXT, PNG or JPG. The name starts with the date the document applies to:{" "}
              <code>YYYY-MM-DD_</code>
            </>
          }
        >
          <DocumentManager logId={logId} ready={ready} />
        </PanelSection>
      </div>

      <PanelSection title="Explanation">
        {explanationsQ.isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : explanationsQ.isError && !explanationsQ.data ? (
          <PanelNotice tone="error">
            The stored explanations could not be loaded.{" "}
            <Button
              variant="link"
              size="sm"
              className="h-auto p-0"
              onClick={() => void explanationsQ.refetch()}
            >
              Try again
            </Button>
          </PanelNotice>
        ) : (
          <ExplanationView key={driftKey} stored={explanation} />
        )}
      </PanelSection>

      {explanation && (
        <PanelSection title="Follow-up chat">
          <ChatPanel key={driftKey} logId={logId} driftKey={driftKey} ready={ready} />
        </PanelSection>
      )}
    </PanelBody>
  );
}

export default ConceptDriftExplainerPanel;
