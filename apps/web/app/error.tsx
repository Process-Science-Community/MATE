"use client";

import { useEffect } from "react";

import { ErrorState } from "@/components/error-state";

/**
 * Root error boundary: everything the app shell's own boundary
 * (`(platform)/error.tsx`) cannot catch, such as the shell itself failing.
 */
export default function RouteError({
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
    <main className="flex min-h-screen flex-col items-center justify-center bg-background px-6">
      <ErrorState
        error={error}
        what="this page"
        onRetry={reset}
        back={{ href: "/processes", label: "Back to the app" }}
      />
    </main>
  );
}
