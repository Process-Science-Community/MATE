"use client";

import { useEffect, useRef, useState } from "react";
import { useProgressRouter } from "@/lib/use-progress-router";
import { ArrowLeft, ArrowRight, Check } from "lucide-react";
import { Dialog as DialogPrimitive } from "radix-ui";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/cn";
import { useOnboarding } from "@/lib/stores/onboarding";
import { useOnboardingState, useUpdateOnboarding } from "@/lib/onboarding-queries";
import { useTour } from "@/lib/stores/tour";
import { useAnalyticsConfig } from "@/lib/analytics-queries";

import { WelcomeStep } from "./steps/welcome-step";
import { UploadStep } from "./steps/upload-step";
import { AnalysisStep } from "./steps/analysis-step";

const STEPS = ["welcome", "upload", "analysis"] as const;
const STEP_TITLES = {
  welcome: "Welcome to MATE",
  upload: "Upload your first event log",
  analysis: "Your analysis is already set up",
} as const;

export function OnboardingOverlay() {
  const router = useProgressRouter();
  const onboardingQuery = useOnboardingState();
  const updateOnboarding = useUpdateOnboarding();
  const experienceLevel = useOnboarding((s) => s.experienceLevel);
  const cfgQuery = useAnalyticsConfig();
  const startTour = useTour((s) => s.start);

  const [step, setStep] = useState(0);
  const [uploadedLogId, setUploadedLogId] = useState<string | null>(null);

  // A new step replaces the whole screen: start reading, and tabbing, at its top.
  const contentRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    contentRef.current?.focus();
    contentRef.current?.scrollTo?.({ top: 0 });
  }, [step]);

  // Wait for the server's per-user answer before deciding – never flash the
  // overlay for a user who already finished it.
  if (onboardingQuery.isLoading || !onboardingQuery.data) return null;
  if (onboardingQuery.data.completed) return null;
  // The tracking notice comes first (components/tracking-notice.tsx). If its state cannot
  // be read, go on: nothing is recorded without an answer.
  if (cfgQuery.isLoading || cfgQuery.data?.notice_required) return null;

  const current = STEPS[Math.min(step, STEPS.length - 1)];
  const isLast = step === STEPS.length - 1;
  const canGoBack = step > 0;

  const finish = () => {
    // Persist completion per-user so it never re-shows for this account.
    updateOnboarding.mutate({ completed: true, experience_level: experienceLevel });
    // Chain straight into the interactive product tour the first time the wizard
    // is finished (skippable, and replayable later from Settings → About). Gated
    // on the per-user flag so it can never re-trigger on a later session.
    //
    // The tour owns the navigation from here: its first step routes to
    // /processes, and `logId` lets it spotlight the log this wizard just queued
    // even though it is still importing (a brand-new user has no `ready` log to
    // fall back on). Only when the tour won't run do we route by hand.
    if (!onboardingQuery.data?.tour_completed) {
      startTour({ auto: true, logId: uploadedLogId });
    } else if (uploadedLogId) {
      router.push(`/processes/${uploadedLogId}`);
    }
  };

  const onNext = () => {
    if (isLast) {
      finish();
    } else {
      setStep((s) => s + 1);
    }
  };

  const onBack = () => {
    if (canGoBack) setStep((s) => s - 1);
  };

  return (
    <DialogPrimitive.Root open>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Content
          aria-describedby={undefined}
          className="fixed inset-0 z-50 flex flex-col bg-background outline-none"
          // The wizard ends with Finish; a stray Escape must not throw away the upload.
          onEscapeKeyDown={(e) => e.preventDefault()}
          onInteractOutside={(e) => e.preventDefault()}
          onOpenAutoFocus={(e) => {
            e.preventDefault();
            contentRef.current?.focus();
          }}
        >
          <DialogPrimitive.Title className="sr-only">
            {STEP_TITLES[current]} (step {step + 1} of {STEPS.length})
          </DialogPrimitive.Title>
          <div className="flex justify-center pt-10">
            <StepIndicator current={step} total={STEPS.length} />
          </div>

          <div
            ref={contentRef}
            tabIndex={-1}
            className="flex min-h-0 flex-1 overflow-y-auto px-6 py-8 outline-none"
          >
            {/* Centred by margins: a step taller than the screen stays reachable from its top. */}
            <div className="m-auto w-full">
              {current === "welcome" && <WelcomeStep />}
              {current === "upload" && (
                <UploadStep uploadedLogId={uploadedLogId} onUploaded={setUploadedLogId} />
              )}
              {current === "analysis" && <AnalysisStep />}
            </div>
          </div>

          <div className="border-t border-border bg-background">
            <div className="mx-auto flex w-full max-w-2xl items-center justify-between gap-3 px-6 py-4">
              <div>
                {canGoBack && (
                  <Button variant="ghost" onClick={onBack} className="cursor-pointer gap-1.5">
                    <ArrowLeft className="h-4 w-4" />
                    Back
                  </Button>
                )}
              </div>
              <Button onClick={onNext} className="cursor-pointer gap-1.5">
                {isLast ? (
                  <>
                    Finish
                    <Check className="h-4 w-4" />
                  </>
                ) : (
                  <>
                    {current === "upload" && !uploadedLogId ? "Skip for now" : "Next"}
                    <ArrowRight className="h-4 w-4" />
                  </>
                )}
              </Button>
            </div>
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

function StepIndicator({ current, total }: { current: number; total: number }) {
  return (
    // The dialog's name says which step this is.
    <div className="flex items-center gap-2" aria-hidden>
      {Array.from({ length: total }).map((_, i) => (
        <span
          key={i}
          className={cn(
            "h-2 rounded-full transition-all",
            i === current ? "w-8 bg-primary" : "w-2 bg-muted",
            i < current && "bg-primary/50",
          )}
        />
      ))}
    </div>
  );
}
