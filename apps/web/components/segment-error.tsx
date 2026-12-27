"use client";

import { useEffect } from "react";

import { ErrorState } from "@/components/error-state";
import { PageContainer } from "@/components/page";

/**
 * Scoped error boundary body for `(platform)` route segments. Renders INSIDE
 * the app shell (sidebar/topbar stay alive) so a single failed query degrades
 * to a contained, retryable message instead of bubbling to the root
 * `app/error.tsx` and blanking the whole app.
 *
 * Use from a segment `error.tsx`: `export default function Error(p) { return
 * <SegmentError {...p} /> }`.
 */
export function SegmentError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error(error);
  }, [error]);

  return (
    <PageContainer>
      <ErrorState error={error} what="this page" onRetry={reset} />
    </PageContainer>
  );
}
