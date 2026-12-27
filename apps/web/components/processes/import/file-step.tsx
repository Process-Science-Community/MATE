"use client";

import { useState } from "react";
import Link from "next/link";
import { Database, ExternalLink, FileText, FileUp, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/cn";
import { useHubStatus } from "@/lib/hub-queries";
import { formatBytes, importProblem, useStorageQuota } from "@/lib/quota-queries";

const ACCEPT =
  ".xes,.xes.gz,.csv,.tsv,.txt,.xml,.json,.jsonocel,.xmlocel,.sqlite,.gz,.gzip,.bz2,.xz,.lzma,.zip," +
  ".tar,.tgz,.tbz2,.tbz,.txz," +
  "application/xml,text/xml,text/csv,application/json,application/zip,application/gzip," +
  "application/x-tar";

/** The drop target. Collapses into a one-line file chip once a file is picked. */
export function DropZone({
  file,
  onDrop,
  onClear,
  busy = false,
}: {
  file: File | null;
  onDrop: (file: File) => void;
  onClear: () => void;
  /** While the upload runs the file can't be swapped out. */
  busy?: boolean;
}) {
  const [dragOver, setDragOver] = useState(false);

  if (file) {
    return (
      <div className="flex items-center gap-3 rounded-xl border border-border bg-surface px-4 py-3">
        <FileText className="h-5 w-5 shrink-0 text-muted-foreground" />
        <div className="min-w-0 flex-1">
          <div className="truncate text-sm font-medium">{file.name}</div>
          <div className="text-xs text-muted-foreground">{formatBytes(file.size)}</div>
        </div>
        {!busy && (
          <Button
            variant="ghost"
            size="icon"
            onClick={onClear}
            className="cursor-pointer"
            aria-label="Remove file"
          >
            <X className="h-4 w-4" />
          </Button>
        )}
      </div>
    );
  }

  return (
    <label
      onDragOver={(e) => {
        e.preventDefault();
        setDragOver(true);
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={(e) => {
        e.preventDefault();
        setDragOver(false);
        const f = e.dataTransfer.files?.[0];
        if (f) onDrop(f);
      }}
      className={cn(
        "flex cursor-pointer flex-col items-center justify-center gap-2 rounded-xl border border-dashed bg-surface p-6 text-center transition-colors sm:p-12",
        // The file input itself is invisible; show where the keyboard is.
        "has-[:focus-visible]:border-primary has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring",
        dragOver
          ? "border-primary/60 bg-accent"
          : "border-border hover:border-primary/40 hover:bg-accent/40",
      )}
    >
      <FileUp className="h-8 w-8 text-muted-foreground" />
      <div className="text-sm font-medium">Drop an event log here or click to choose a file</div>
      <div className="text-xs text-muted-foreground">
        Supports XES, CSV, XML, JSON, and OCEL - plain or compressed (.gz, .bz2, .xz, .zip)
      </div>
      <div className="text-xs text-muted-foreground">
        Excel workbooks: save the sheet as CSV first
      </div>
      <div className="text-xs text-muted-foreground">
        Archives with several logs (.zip, .tar.gz) let you pick which ones to import
      </div>
      <input
        type="file"
        className="sr-only"
        accept={ACCEPT}
        onChange={(e) => {
          const f = e.target.files?.[0];
          if (f) onDrop(f);
        }}
      />
    </label>
  );
}

/** What the account may still import, or why it may not. */
export function ImportLimits() {
  const { data: quota } = useStorageQuota();
  if (!quota) return null;
  const problem = importProblem(quota);
  if (problem) {
    return (
      <p
        role="alert"
        className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive"
      >
        {problem}
      </p>
    );
  }
  const parts = [`Files up to ${formatBytes(quota.max_upload_bytes)}`];
  if (quota.max_bytes !== null) {
    parts.push(`you use ${formatBytes(quota.used_bytes)} of ${formatBytes(quota.max_bytes)}`);
  }
  if (quota.max_event_logs !== null) {
    parts.push(`${quota.event_logs} of ${quota.max_event_logs} event logs`);
  }
  return <p className="text-center text-xs text-muted-foreground">{parts.join(" · ")}</p>;
}

/** Shown under an empty dropzone – a way in for people with no log at hand. */
export function SampleDataHint() {
  const hubEnabled = useHubStatus().data?.enabled === true;
  return (
    <div className="flex flex-wrap items-center justify-center">
      <a
        href="https://www.processmining.org/event-data.html"
        target="_blank"
        rel="noreferrer"
        className="inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground"
      >
        <ExternalLink className="h-3.5 w-3.5" />
        Just exploring? Get public event logs from processmining.org
      </a>
      {hubEnabled && (
        <Link
          href="/datasets"
          className="inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground"
        >
          <Database className="h-3.5 w-3.5" />
          Or start from a published dataset →
        </Link>
      )}
    </div>
  );
}

/** "log.csv.gz" → "log" – the default display name for an imported log. */
export function displayNameFor(filename: string): string {
  return filename
    .replace(/\.(tar\.(gz|bz2|xz)|tgz|tbz2?|txz|tar)$/i, "")
    .replace(/\.(gz|gzip|bz2|xz|lzma|zip)$/i, "")
    .replace(/\.(xes|csv|tsv|txt|xml|json|jsonocel|xmlocel|sqlite)$/i, "");
}
