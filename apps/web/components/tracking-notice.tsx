"use client";

import { useState } from "react";
import Link from "next/link";
import { Loader2 } from "lucide-react";

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { shouldRespectPrivacySignal } from "@/lib/analytics/dnt";
import { useAnalyticsConfig, useUpdateAnalyticsConfig } from "@/lib/analytics-queries";
import { toastError } from "@/lib/toast";

/**
 * Shown once to every account, new or old, before anything else: MATE records how it is
 * used, and here is the switch. Nothing is recorded until it is answered (the server makes
 * sure of that), so it cannot be closed without an answer.
 */
export function TrackingNotice() {
  const { data: cfg } = useAnalyticsConfig();
  const update = useUpdateAnalyticsConfig();
  const [answer, setAnswer] = useState<boolean | null>(null);

  if (!cfg?.notice_required) return null;

  const browserSaysNo = shouldRespectPrivacySignal();
  // Which answer is offered first. The other one is a full button next to it.
  const preselected = cfg.onboarding_mode === "on" && !browserSaysNo;

  const choose = (enabled: boolean) => {
    setAnswer(enabled);
    update.mutate(
      { enabled, notice_acknowledged: true },
      { onError: (err) => toastError(`Could not save your choice: ${(err as Error).message}`) },
    );
  };

  const button = (enabled: boolean) => (
    <Button
      key={String(enabled)}
      variant={enabled === preselected ? "default" : "outline"}
      className="cursor-pointer gap-2"
      disabled={update.isPending}
      autoFocus={enabled === preselected}
      data-track-name={enabled ? "tracking-notice-on" : "tracking-notice-off"}
      onClick={() => choose(enabled)}
    >
      {update.isPending && answer === enabled && <Loader2 className="h-4 w-4 animate-spin" />}
      {enabled ? "Allow usage tracking" : "No usage tracking"}
    </Button>
  );

  return (
    <Dialog open>
      <DialogContent
        showCloseButton={false}
        onEscapeKeyDown={(e) => e.preventDefault()}
        onInteractOutside={(e) => e.preventDefault()}
        className="z-[60]"
      >
        <DialogHeader>
          <DialogTitle>MATE records how it is used</DialogTitle>
          <DialogDescription>
            This shows the operators which functions people use and where they get stuck.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3 text-sm">
          <p>
            <span className="font-medium">Recorded:</span> pages you open, clicks and changed
            fields (which kind of element, not what it says), shortcuts, mouse movement and
            scrolling, errors, loading times, and the functions you start, each with your account
            and the time.
          </p>
          <p>
            <span className="font-medium">Never recorded:</span> what you type or select, chat
            messages, table contents, and names of activities, cases, logs or files.
          </p>
          <p className="text-muted-foreground">
            The records stay on this server for {cfg.retention_days} days. Administrators can read
            and export them. You can change your choice and delete the records at any time under
            Settings → Privacy. Everything works the same without tracking.
          </p>
          {browserSaysNo && (
            <p className="text-muted-foreground">
              Your browser asks websites not to track you. MATE follows that: whatever you choose, no
              pages, clicks or movements are recorded from this browser.
            </p>
          )}
          <Link
            href="/legal/privacy"
            target="_blank"
            className="inline-block text-sm underline underline-offset-4"
          >
            Privacy policy
          </Link>
        </div>
        <DialogFooter>{preselected ? [button(false), button(true)] : [button(true), button(false)]}</DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
