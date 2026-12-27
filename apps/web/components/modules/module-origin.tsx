"use client";

import { useState } from "react";
import { useIsFetching } from "@tanstack/react-query";
import { Copy, Download, MessageSquare } from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import type { ModuleOrigin, ModuleSummary } from "@/lib/api-types";
import {
  computedVersion,
  describeComputed,
  formatStamp,
  useModuleOrigin,
  useResultMethod,
  useSendFeedback,
} from "@/lib/module-origin";
import { toastError } from "@/lib/toast";

// Everything here carries `data-no-track`: click tracking records the text of what was
// clicked, and these texts can name a log or quote feedback. Dialogs carry it themselves
// because they render in a portal.

function OriginText({ origin }: { origin: ModuleOrigin }) {
  const version = computedVersion(origin);
  const outdated = version !== null && version !== origin.module_version;
  return (
    <>
      {origin.module_name} {version ?? "(version not recorded)"}
      {outdated && ` (now installed: ${origin.module_version})`} · {describeComputed(origin)}
      {!origin.filter_recorded
        ? " · filter at that time: not recorded"
        : origin.filter_active && " · with a filter"}
    </>
  );
}

/** The quiet last line of a module page. Rendered inside the page's filter provider. */
export function ModuleOriginLine({ logId, mod }: { logId: string; mod: ModuleSummary }) {
  // A module may compute while its page loads: ask once its requests are done.
  const loading =
    useIsFetching({ predicate: (q) => q.queryKey[0] !== "module-origin" }) > 0;
  const { data: origin } = useModuleOrigin(logId, mod.id, { enabled: !loading });
  if (!origin) return null;
  return (
    <div
      data-no-track
      className="mt-6 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-border pt-3 text-xs text-muted-foreground"
    >
      <p className="min-w-0">
        <OriginText origin={origin} />
      </p>
      <div className="ml-auto flex items-center gap-1">
        <CiteResultDialog origin={origin} logId={logId} />
        <FeedbackDialog origin={origin} hasAuthor={mod.has_author} />
      </div>
    </div>
  );
}

/** The same facts for one dashboard card; mounted, and so loaded, when its ⓘ opens. */
export function ModuleOriginSection({
  logId,
  moduleId,
  filterHeader,
}: {
  logId: string;
  moduleId: string;
  /** The card's own filter, when it has one that applies. */
  filterHeader: string | null;
}) {
  const { data: origin, isError } = useModuleOrigin(logId, moduleId, { filterHeader });
  return (
    <div data-no-track className="mt-3 space-y-1.5 border-t border-border pt-3 text-xs">
      <div className="font-medium">Origin</div>
      {origin ? (
        <>
          <p className="text-muted-foreground">
            <OriginText origin={origin} />
          </p>
          <CiteResultDialog origin={origin} logId={logId} filterHeader={filterHeader} />
        </>
      ) : isError ? (
        <p className="text-muted-foreground">Could not be loaded.</p>
      ) : (
        <Skeleton className="h-8 w-full" />
      )}
    </div>
  );
}

function CiteResultDialog({
  origin,
  logId,
  filterHeader = null,
}: {
  origin: ModuleOrigin;
  logId: string;
  filterHeader?: string | null;
}) {
  const [open, setOpen] = useState(false);
  const [logName, setLogName] = useState(false);
  const [filterValues, setFilterValues] = useState(false);
  const { data: method, isError, isPlaceholderData } = useResultMethod(logId, origin.module_id, {
    enabled: open,
    filterHeader,
    logName,
    filterValues,
  });
  // While a checkbox is being applied the old text is still there; do not hand it out.
  const ready = method !== undefined && !isPlaceholderData;
  const hasValues = origin.filter_recorded && origin.filter_active && origin.filter !== null;

  const download = () => {
    const blob = new Blob([JSON.stringify(method, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `mate-method-${origin.module_id}.json`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const copy = async () => {
    if (!method) return;
    try {
      await navigator.clipboard.writeText(method.text);
      toast.success("Copied");
    } catch {
      toastError("Your browser did not allow copying. Select the text instead.");
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) return;
        setLogName(false);
        setFilterValues(false);
      }}
    >
      <DialogTrigger asChild>
        <Button size="sm" variant="ghost" className="h-7 gap-1.5 px-2 text-xs">
          <Copy className="h-3.5 w-3.5" />
          Cite this result
        </Button>
      </DialogTrigger>
      <DialogContent data-no-track>
        <DialogHeader>
          <DialogTitle>How this result was produced</DialogTitle>
          <DialogDescription>
            For a report or a paper, or for someone who wants to repeat it. Check it before you
            pass it on.
          </DialogDescription>
        </DialogHeader>
        <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-muted/40 p-3 text-xs">
          {isError ? "Could not be loaded." : (method?.text ?? "Loading…")}
        </pre>
        {(origin.log_name !== null || hasValues) && (
          <div className="space-y-2">
            {origin.log_name !== null && (
              <div className="flex items-center gap-2">
                <Checkbox
                  id="origin-log-name"
                  checked={logName}
                  onCheckedChange={(v) => setLogName(v === true)}
                />
                <Label htmlFor="origin-log-name">Include the name of the log</Label>
              </div>
            )}
            {hasValues && (
              <div className="flex items-center gap-2">
                <Checkbox
                  id="origin-filter-values"
                  checked={filterValues}
                  onCheckedChange={(v) => setFilterValues(v === true)}
                />
                <Label htmlFor="origin-filter-values">Include the values of the filter</Label>
              </div>
            )}
          </div>
        )}
        <DialogFooter>
          <Button size="sm" variant="outline" disabled={!ready} onClick={download}>
            <Download className="h-3.5 w-3.5" />
            Download JSON
          </Button>
          <Button size="sm" disabled={!ready} onClick={copy}>
            Copy text
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

const MAX_TEXT = 2000;

function FeedbackDialog({ origin, hasAuthor }: { origin: ModuleOrigin; hasAuthor: boolean }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const send = useSendFeedback(origin.module_id);

  const version = computedVersion(origin) ?? origin.module_version;
  const revision = origin.computed ? origin.computed.data_revision : origin.data_revision;
  const computedAt = origin.computed?.last_at ?? null;

  const submit = () =>
    send.mutate(
      {
        text: text.trim(),
        module_version: version,
        data_revision: revision,
        filter_active: origin.filter_active,
        computed_at: computedAt,
      },
      {
        onSuccess: () => {
          setText("");
          setOpen(false);
          toast.success("Feedback sent");
        },
        onError: (e) => toastError(`Could not send it: ${e.message}`),
      },
    );

  const content = (
    <ul className="list-disc space-y-0.5 pl-4 text-muted-foreground">
      <li>your text</li>
      <li>module version: {version}</li>
      <li>filter active: {origin.filter_active ? "yes" : "no"}</li>
      <li>the day: {new Date().toISOString().slice(0, 10)}</li>
    </ul>
  );
  const adminOnly = (
    <ul className="list-disc space-y-0.5 pl-4 text-muted-foreground">
      <li>your account</li>
      <li>data revision: {revision ?? "not recorded"}</li>
      <li>result computed: {computedAt ? formatStamp(computedAt) : "not recorded"}</li>
      <li>the exact time you send it</li>
    </ul>
  );

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="ghost" className="h-7 gap-1.5 px-2 text-xs">
          <MessageSquare className="h-3.5 w-3.5" />
          Send feedback
        </Button>
      </DialogTrigger>
      <DialogContent data-no-track>
        <DialogHeader>
          <DialogTitle>Feedback on {origin.module_name}</DialogTitle>
          <DialogDescription>
            Do not enter names, case numbers or figures from your log.
          </DialogDescription>
        </DialogHeader>
        <textarea
          rows={5}
          autoFocus
          aria-label="Your feedback"
          className="block w-full rounded-md border border-input bg-background px-3 py-2 text-sm shadow-xs outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/20"
          placeholder="What did you expect, and what do you see?"
          value={text}
          maxLength={MAX_TEXT}
          onChange={(e) => setText(e.target.value)}
        />
        <div className="grid gap-3 text-xs sm:grid-cols-2">
          {hasAuthor ? (
            <>
              <div className="space-y-1 rounded-md border border-border p-3">
                <div className="font-medium">The author receives</div>
                {content}
                <p className="pt-1">
                  If few people use this module, the author may guess who wrote this.
                </p>
              </div>
              <div className="space-y-1 rounded-md border border-border p-3">
                <div className="font-medium">Administrators also see</div>
                {adminOnly}
              </div>
            </>
          ) : (
            <div className="space-y-1 rounded-md border border-border p-3 sm:col-span-2">
              <div className="font-medium">
                Administrators receive this. This module has no author account here.
              </div>
              {content}
              {adminOnly}
            </div>
          )}
        </div>
        <p className="text-xs text-muted-foreground">
          Nobody can reply here. Feedback is deleted after 365 days.
        </p>
        <DialogFooter>
          <Button size="sm" disabled={!text.trim() || send.isPending} onClick={submit}>
            {send.isPending ? "Sending…" : "Send"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
