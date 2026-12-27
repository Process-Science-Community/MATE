"use client";

import { useState } from "react";
import { Trash2 } from "lucide-react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import type { ModuleReviewReport, ModuleReviewStatus } from "@/lib/api-types";
import {
  useAdminFeedback,
  useAdminModuleReview,
  useAuthorFeedback,
  useDecideModuleReview,
  useDeleteFeedback,
  useModuleReview,
  useModuleSourceFiles,
  useModuleSourceText,
  useRequestModuleReview,
} from "@/lib/module-review-queries";
import { toastError } from "@/lib/toast";

const TEXTAREA =
  "block w-full rounded-md border border-input bg-background px-3 py-2 text-xs shadow-xs outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/20";

const STATUS_LABEL: Record<ModuleReviewStatus, string> = {
  private: "Private",
  requested: "Review requested",
  approved: "Approved",
  rejected: "Not approved",
};

export function ReviewStatusBadge({ status }: { status: ModuleReviewStatus }) {
  return (
    <Badge variant={status === "requested" ? "default" : "outline"}>{STATUS_LABEL[status]}</Badge>
  );
}

/** What the upload checks found. */
function ReviewReport({ report }: { report: ModuleReviewReport }) {
  const { findings, packages, notes, routes } = report;
  return (
    <div className="space-y-3 text-xs">
      <div>
        <h4 className="font-medium">Security scan</h4>
        {findings.length === 0 ? (
          <p className="text-muted-foreground">Nothing to look at.</p>
        ) : (
          <ul className="mt-1 space-y-1">
            {findings.map((f, i) => (
              <li key={i} className="break-words">
                {f.file && (
                  <code className="mr-1.5 rounded bg-muted px-1 py-0.5">
                    {f.file}
                    {f.line > 0 && `:${f.line}`}
                  </code>
                )}
                <span className="text-muted-foreground">{f.message}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      {notes.length > 0 && (
        <div>
          <h4 className="font-medium">Left out in the sandbox</h4>
          <ul className="mt-1 list-disc space-y-1 pl-4 text-muted-foreground">
            {notes.map((note) => (
              <li key={note}>{note}</li>
            ))}
          </ul>
        </div>
      )}
      {packages.length > 0 && (
        <div>
          <h4 className="font-medium">Installed packages</h4>
          <p className="break-words text-muted-foreground">
            {packages.map((p) => `${p.name} ${p.version}`).join(", ")}
          </p>
        </div>
      )}
      {routes.length > 0 && (
        <div>
          <h4 className="font-medium">Routes</h4>
          <p className="break-words font-mono text-[11px] text-muted-foreground">
            {routes.join(", ")}
          </p>
        </div>
      )}
    </div>
  );
}

/** The uploader's card on the module page; nothing for a module of the platform. */
export function ModuleReviewCard({ moduleId }: { moduleId: string }) {
  const { data: review } = useModuleReview(moduleId);
  const request = useRequestModuleReview(moduleId);
  const [note, setNote] = useState("");
  if (!review) return null;

  const explanation = {
    private: "Only you can use this module. An administrator can make it available to others.",
    requested: "An administrator will read the code and decide. Until then only you can use it.",
    approved: review.is_uploader
      ? "Everyone on this platform can add this version under Modules."
      : "An administrator reviewed this version for safety. That says nothing about its results.",
    rejected: "This version stays private. Upload a new version or ask again.",
  }[review.status];

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          Uploaded module
          <ReviewStatusBadge status={review.status} />
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <p className="text-sm text-muted-foreground">
          {explanation} It runs apart from the platform and sees only the event logs you open with
          it.
        </p>
        {review.review_note && (
          <p className="whitespace-pre-wrap rounded-md border border-border p-3 text-sm">
            {review.review_note}
          </p>
        )}
        {review.pending && (
          <div className="space-y-1 rounded-md border border-border p-3 text-sm">
            <p>
              {review.pending.status === "requested"
                ? `Version ${review.pending.version} waits for review. Version ${review.version} keeps running for everyone.`
                : `Version ${review.pending.version} was not approved. Version ${review.version} keeps running. Upload a new version to ask again.`}
            </p>
            {review.pending.review_note && (
              <p className="whitespace-pre-wrap text-muted-foreground">
                {review.pending.review_note}
              </p>
            )}
          </div>
        )}
        {review.is_uploader && <ReviewReport report={review.report} />}
        {review.is_uploader && <AuthorFeedbackList moduleId={moduleId} />}
        {(review.status === "private" || review.status === "rejected") && (
          <div className="space-y-2">
            <textarea
              rows={2}
              className={TEXTAREA}
              aria-label="Note for the reviewer"
              placeholder="What does the module do, and who is it for?"
              value={note}
              maxLength={2000}
              onChange={(e) => setNote(e.target.value)}
            />
            <Button
              size="sm"
              disabled={request.isPending}
              onClick={() =>
                request.mutate(note, {
                  onSuccess: () => toast.success("Review requested"),
                  onError: (e) => toastError(`Could not request the review: ${e.message}`),
                })
              }
            >
              Ask for review
            </Button>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function AuthorFeedbackList({ moduleId }: { moduleId: string }) {
  const { data } = useAuthorFeedback(moduleId);
  if (!data || data.length === 0) return null;
  return (
    <div data-no-track className="space-y-2">
      <h4 className="text-xs font-medium">Feedback ({data.length})</h4>
      <ul className="max-h-80 divide-y divide-border overflow-auto rounded-md border border-border">
        {data.map((f, i) => (
          <li key={i} className="space-y-1 p-3">
            <p className="whitespace-pre-wrap break-words text-sm">{f.text}</p>
            <p className="text-xs text-muted-foreground">
              {f.day} · version {f.module_version} · {f.filter_active ? "with" : "without"} a filter
            </p>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Admin → Modules: what was written about a module, with the account. */
export function AdminFeedbackList({ moduleId }: { moduleId: string }) {
  const { data } = useAdminFeedback(moduleId);
  const remove = useDeleteFeedback(moduleId);
  if (!data || data.length === 0) return null;
  return (
    <div data-no-track className="space-y-2">
      <h3 className="text-xs font-semibold text-muted-foreground">Feedback ({data.length})</h3>
      <ul className="max-h-80 divide-y divide-border overflow-auto rounded-md border border-border bg-background">
        {data.map((f) => (
          <li key={f.id} className="flex items-start justify-between gap-3 px-3 py-2">
            <div className="min-w-0 space-y-1">
              <p className="whitespace-pre-wrap break-words text-xs">{f.text}</p>
              <p className="text-[11px] text-muted-foreground">
                {f.sender} · {new Date(f.created_at).toLocaleString()} · version {f.module_version}
                {f.data_revision !== null && ` · data revision ${f.data_revision}`} ·{" "}
                {f.filter_active ? "with" : "without"} a filter
                {f.computed_at && ` · computed ${new Date(f.computed_at).toLocaleString()}`}
              </p>
            </div>
            <Button
              size="icon-sm"
              variant="ghost"
              className="shrink-0 text-muted-foreground hover:text-destructive"
              aria-label="Delete this feedback"
              disabled={remove.isPending}
              onClick={() =>
                remove.mutate(f.id, {
                  onError: (e) => toastError(`Could not delete it: ${e.message}`),
                })
              }
            >
              <Trash2 className="h-3.5 w-3.5" />
            </Button>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Admin → Modules: read the report and the source, then decide. */
export function AdminReviewPanel({ moduleId }: { moduleId: string }) {
  const { data: review, isLoading } = useAdminModuleReview(moduleId);
  const decide = useDecideModuleReview(moduleId);
  const [note, setNote] = useState("");

  if (isLoading) return <Skeleton className="h-24 w-full" />;
  if (!review)
    return (
      <p className="text-xs text-muted-foreground">
        Uploaded before modules were reviewed. Its owner has to upload it again before it can be
        approved.
      </p>
    );

  // A new version of an approved module is what there is to decide about.
  const waiting = review.pending?.status === "requested" ? review.pending : null;
  const shown = waiting ?? review;

  const submit = (approve: boolean, contentHash: string, done: string) =>
    decide.mutate(
      { approve, content_hash: contentHash, note: note.trim() || null },
      {
        onSuccess: () => {
          setNote("");
          toast.success(done);
        },
        onError: (e) => toastError(e.message),
      },
    );

  return (
    <div className="space-y-3 rounded-md border border-border bg-background p-3">
      <div className="flex items-center gap-2">
        <h3 className="text-xs font-semibold">Review of version {shown.version}</h3>
        <ReviewStatusBadge status={shown.status} />
      </div>
      {waiting && (
        <p className="text-xs text-muted-foreground">
          Update of an approved module. Version {review.version} keeps running until you approve
          this one, and stays if you reject it.
        </p>
      )}
      {!waiting && review.request_note && (
        <p className="whitespace-pre-wrap text-xs">{review.request_note}</p>
      )}
      <ReviewReport report={shown.report} />
      <ModuleSource
        key={shown.content_hash}
        moduleId={moduleId}
        hash={shown.content_hash}
        pending={waiting !== null}
      />
      <textarea
        rows={2}
        className={TEXTAREA}
        aria-label="Note for the uploader"
        placeholder="Note for the uploader (optional)"
        value={note}
        maxLength={2000}
        onChange={(e) => setNote(e.target.value)}
      />
      <div className="flex flex-wrap items-center gap-2">
        {(waiting || review.status !== "approved") && (
          <Button
            size="sm"
            disabled={decide.isPending}
            onClick={() =>
              submit(
                true,
                shown.content_hash,
                waiting
                  ? "Approved. Everyone who has the module now runs this version."
                  : "Approved. Every account can add the module now.",
              )
            }
          >
            {waiting ? "Approve update" : "Approve (available to add)"}
          </Button>
        )}
        {(waiting || review.status === "private" || review.status === "requested") && (
          <Button
            size="sm"
            variant="outline"
            disabled={decide.isPending}
            onClick={() =>
              submit(
                false,
                shown.content_hash,
                waiting
                  ? `Not approved. Version ${review.version} keeps running.`
                  : "Not approved. It stays private.",
              )
            }
          >
            {waiting ? "Reject update" : "Reject"}
          </Button>
        )}
        {review.status === "approved" && (
          <Button
            size="sm"
            variant="outline"
            disabled={decide.isPending}
            onClick={() =>
              submit(false, review.content_hash, "Approval withdrawn. Only the uploader keeps it.")
            }
          >
            Withdraw approval
          </Button>
        )}
      </div>
    </div>
  );
}

function ModuleSource({
  moduleId,
  hash,
  pending,
}: {
  moduleId: string;
  hash: string;
  /** Read the version that waits, not the one that runs. */
  pending: boolean;
}) {
  const files = useModuleSourceFiles(moduleId, hash, pending);
  const [picked, setPicked] = useState("module.py");
  const source = useModuleSourceText(moduleId, hash, picked, pending);
  return (
    <div className="space-y-2">
      <Select value={picked} onValueChange={setPicked}>
        <SelectTrigger className="h-8 w-full text-xs sm:w-80" aria-label="Source file">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {(files.data ?? []).map((f) => (
            <SelectItem key={f.path} value={f.path} className="text-xs">
              {f.path}
              {f.change && f.change !== "unchanged" && ` (${f.change})`}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {source.isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : (
        <pre className="max-h-96 overflow-auto rounded-md border border-border bg-muted/40 p-3 text-[11px] leading-relaxed">
          {source.isError
            ? "The file could not be read."
            : (source.data?.text ?? "This file is not text.")}
          {source.data?.truncated && "\n… (cut off, the file is larger than 512 KB)"}
        </pre>
      )}
    </div>
  );
}
