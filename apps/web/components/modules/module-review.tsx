"use client";

import { useState } from "react";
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
import type { ModuleReview, ModuleReviewStatus } from "@/lib/api-types";
import {
  useAdminModuleReview,
  useDecideModuleReview,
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
function ReviewReport({ review }: { review: ModuleReview }) {
  const { findings, packages, notes, routes } = review.report;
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
    private: "Only you can use this module. An administrator can release it for everyone.",
    requested: "An administrator will read the code and decide. Until then only you can use it.",
    approved: "Everyone on this platform can use this version.",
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
        <ReviewReport review={review} />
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
              Request release for everyone
            </Button>
          </div>
        )}
      </CardContent>
    </Card>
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

  const submit = (approve: boolean, done: string) =>
    decide.mutate(
      { approve, content_hash: review.content_hash, note: note.trim() || null },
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
        <h3 className="text-xs font-semibold">Review of version {review.version}</h3>
        <ReviewStatusBadge status={review.status} />
      </div>
      {review.request_note && (
        <p className="whitespace-pre-wrap text-xs">{review.request_note}</p>
      )}
      <ReviewReport review={review} />
      <ModuleSource key={review.content_hash} moduleId={moduleId} hash={review.content_hash} />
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
        {review.status === "approved" ? (
          <Button
            size="sm"
            variant="outline"
            disabled={decide.isPending}
            onClick={() => submit(false, "Approval withdrawn. Only the uploader keeps it.")}
          >
            Withdraw approval
          </Button>
        ) : (
          <>
            <Button
              size="sm"
              disabled={decide.isPending}
              onClick={() => submit(true, "Approved. Everyone has the module now.")}
            >
              Approve for everyone
            </Button>
            {review.status !== "rejected" && (
              <Button
                size="sm"
                variant="outline"
                disabled={decide.isPending}
                onClick={() => submit(false, "Not approved. It stays private.")}
              >
                Reject
              </Button>
            )}
          </>
        )}
      </div>
    </div>
  );
}

function ModuleSource({ moduleId, hash }: { moduleId: string; hash: string }) {
  const files = useModuleSourceFiles(moduleId, hash);
  const [picked, setPicked] = useState("module.py");
  const source = useModuleSourceText(moduleId, hash, picked);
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
