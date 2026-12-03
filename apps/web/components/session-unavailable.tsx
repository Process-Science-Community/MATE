"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { Loader2 } from "lucide-react";

import { MateLogo } from "@/components/mate-logo";

/** Re-render delays after a "session store unavailable" answer: 2, 4, 8, then every 15 s. */
export function sessionRetryDelayMs(attempt: number): number {
  return Math.min(2000 * 2 ** attempt, 15_000);
}

/**
 * Shown instead of a redirect to /login when the session store cannot answer
 * (a database failover, docs/k8s/ha/05-web.md §3.5): the session is not known to
 * be gone, so the user is never sent through a sign-in. It re-renders the
 * server components with backoff until the store answers again.
 *
 * Deliberately has no sign-in button: the sign-in CTA (/login/start) wipes the
 * session cookies, which would turn a blip into a real logout.
 */
export function SessionUnavailable({ fullScreen = true }: { fullScreen?: boolean }) {
  const router = useRouter();
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const timer = setTimeout(() => {
      router.refresh();
      setAttempt((n) => n + 1);
    }, sessionRetryDelayMs(attempt));
    return () => clearTimeout(timer);
  }, [attempt, router]);

  return (
    <div
      role="status"
      aria-live="polite"
      className={
        fullScreen
          ? "flex min-h-screen w-full flex-col items-center justify-center gap-4 bg-background px-6 text-center"
          : "relative z-10 flex w-full max-w-sm flex-col items-center gap-4 rounded-2xl border border-white/15 bg-card/70 p-8 text-center shadow-xl backdrop-blur-2xl"
      }
    >
      <MateLogo className="h-11 w-11 text-foreground" />
      <div className="space-y-1">
        <h1 className="text-lg font-semibold">MATE is briefly unavailable</h1>
        <p className="max-w-sm text-sm text-muted-foreground">
          Nothing to do on your side: this page retries automatically.
        </p>
      </div>
      <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-hidden />
    </div>
  );
}
