"use client";

import { useRef, useState } from "react";
import { FileText, Trash2, Upload } from "lucide-react";
import { toast } from "sonner";

import { PanelNotice, PanelProgress, usePanelJob } from "@/components/module-panel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { plainReason } from "@/lib/format";

import { useCdeDocuments, useDeleteDocument, useRunIngest, useUploadDocument } from "./queries";

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

export function DocumentManager({
  logId,
  ready,
}: {
  logId: string;
  /** Both provider keys are saved: without them nothing can be indexed. */
  ready: boolean;
}) {
  const docsQ = useCdeDocuments(logId);
  const upload = useUploadDocument(logId);
  const remove = useDeleteDocument(logId);
  const ingest = useRunIngest(logId);
  const inputRef = useRef<HTMLInputElement>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const job = usePanelJob((ok, error) => {
    if (ok) toast.success("Documents indexed");
    else if (error !== "cancelled") {
      setErrors([`Indexing failed: ${plainReason(error ?? "unknown error")}`]);
    }
  }, { type: "module.concept_drift_explainer.ingest", logId });
  const indexing = job.jobId !== null || ingest.isPending;

  const documents = docsQ.data?.documents ?? [];
  const hasIndexable = documents.some((d) => d.indexable);

  async function uploadAll(files: File[]) {
    const failed: string[] = [];
    for (const file of files) {
      try {
        await upload.mutateAsync(file);
      } catch (e) {
        failed.push(`${file.name}: ${e instanceof Error ? e.message : String(e)}`);
      }
    }
    setErrors(failed);
    if (inputRef.current) inputRef.current.value = "";
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <input
          ref={inputRef}
          type="file"
          accept=".pdf,.docx,.txt,.pptx,.png,.jpg,.jpeg"
          multiple
          hidden
          onChange={(e) => void uploadAll(Array.from(e.target.files ?? []))}
        />
        <Button
          size="sm"
          variant="outline"
          onClick={() => inputRef.current?.click()}
          disabled={upload.isPending}
        >
          <Upload aria-hidden />
          {upload.isPending ? "Uploading…" : "Upload"}
        </Button>
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            setErrors([]);
            ingest.mutate(undefined, {
              onSuccess: (r) => job.follow(r.job_id),
              onError: (e) => setErrors([`Indexing failed: ${e.message}`]),
            });
          }}
          busy={indexing}
          disabled={!indexing && (job.looking || !ready || !hasIndexable)}
        >
          {indexing ? "Indexing…" : "Re-index"}
        </Button>
      </div>

      {job.jobId && <PanelProgress percent={job.percent} message={job.message} />}
      {errors.length > 0 && (
        <PanelNotice tone="error">
          {errors.map((e) => (
            <p key={e}>{e}</p>
          ))}
        </PanelNotice>
      )}

      {docsQ.isLoading ? (
        <Skeleton className="h-20 w-full" />
      ) : docsQ.isError && !docsQ.data ? (
        <PanelNotice tone="error">
          The documents could not be loaded.{" "}
          <Button variant="link" size="sm" className="h-auto p-0" onClick={() => void docsQ.refetch()}>
            Try again
          </Button>
        </PanelNotice>
      ) : documents.length === 0 ? (
        <p className="rounded-md border border-dashed py-6 text-center text-sm text-muted-foreground">
          No documents uploaded yet.
        </p>
      ) : (
        <ul className="max-h-80 divide-y overflow-y-auto rounded-md border">
          {documents.map((doc) => (
            <li key={doc.name} className="flex items-center gap-2 px-3 py-2 text-xs">
              <FileText className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
              <span className="min-w-0 truncate font-mono" title={doc.name}>
                {doc.name}
              </span>
              {!doc.indexable && <Badge variant="outline">no valid date</Badge>}
              <span className="ml-auto shrink-0 tabular-nums text-muted-foreground">
                {fmtBytes(doc.size_bytes)}
              </span>
              <Button
                size="icon"
                variant="ghost"
                className="size-7 shrink-0"
                onClick={() =>
                  remove.mutate(doc.name, {
                    onError: (e) => setErrors([`${doc.name} was not removed: ${e.message}`]),
                  })
                }
                disabled={remove.isPending}
                aria-label={`Remove ${doc.name}`}
                title="Remove document"
              >
                <Trash2 className="size-3.5" aria-hidden />
              </Button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
