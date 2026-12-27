"use client";

import dynamic from "next/dynamic";
import { useEffect, useState } from "react";

import { useOnboardingState } from "@/lib/onboarding-queries";
import { useJobsStore } from "@/lib/stores/jobs";
import { useTour } from "@/lib/stores/tour";
import { useUi } from "@/lib/stores/ui";

// Panels most page views never open. Each one's code is fetched when it is first needed,
// so it costs nothing on the pages that do without it.
const MateAiSidebar = dynamic(
  () => import("@/components/mate-ai/mate-ai-sidebar").then((m) => m.MateAiSidebar),
  { ssr: false },
);
const JobsDrawer = dynamic(
  () => import("@/components/jobs/jobs-drawer").then((m) => m.JobsDrawer),
  { ssr: false },
);
const OnboardingOverlay = dynamic(
  () => import("@/components/onboarding").then((m) => m.OnboardingOverlay),
  { ssr: false },
);
const TourOverlay = dynamic(
  () => import("@/components/tour/tour-overlay").then((m) => m.TourOverlay),
  { ssr: false },
);

/** True from the first time `open` is: a panel stays mounted afterwards, so it can animate
 *  out and keeps what the user typed. */
function useOnceOpened(open: boolean): boolean {
  const [opened, setOpened] = useState(open);
  useEffect(() => {
    if (open) setOpened(true);
  }, [open]);
  return opened || open;
}

export function PlatformOverlays() {
  const mateAi = useOnceOpened(useUi((s) => s.mateOpen));
  const jobs = useOnceOpened(useJobsStore((s) => s.drawerOpen));
  const tour = useTour((s) => s.active);
  const onboarding = useOnboardingState().data?.completed === false;

  return (
    <>
      {mateAi && <MateAiSidebar />}
      {jobs && <JobsDrawer />}
      {onboarding && <OnboardingOverlay />}
      {tour && <TourOverlay />}
    </>
  );
}
