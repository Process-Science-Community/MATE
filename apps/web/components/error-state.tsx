"use client";

import Link from "next/link";
import { AlertTriangle, Lock, LogIn, SearchX, ServerCrash, WifiOff } from "lucide-react";
import type { LucideIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/empty-state";
import { ApiError } from "@/lib/api";

/** "this process" → "Process not found". */
function notFound(what: string): string {
  const noun = what.replace(/^(this|your) /, "");
  return `${noun[0].toUpperCase()}${noun.slice(1)} not found`;
}

function describe(error: unknown, what: string): { icon: LucideIcon; title: string } {
  const failed = `Couldn't load ${what}`;
  if (!(error instanceof ApiError)) return { icon: AlertTriangle, title: failed };
  switch (error.status) {
    case 0:
      return { icon: WifiOff, title: "No connection to the server" };
    case 401:
      return { icon: LogIn, title: "Your session has expired" };
    case 403:
      return { icon: Lock, title: `You don't have access to ${what}` };
    case 404:
      return { icon: SearchX, title: notFound(what) };
    case 429:
      return { icon: AlertTriangle, title: "Too many requests" };
    case 502:
    case 503:
    case 504:
      return { icon: ServerCrash, title: "The server is busy" };
    default:
      return { icon: AlertTriangle, title: failed };
  }
}

/**
 * The one way a page says "this did not load": what happened in plain words (the
 * server's own message when it sent one, see `ApiError`), a retry where retrying can
 * help, and always a way back.
 */
export function ErrorState({
  error,
  what,
  onRetry,
  back = { href: "/processes", label: "Back to processes" },
}: {
  error: unknown;
  /** What was being loaded, as it reads in a sentence: "this process", "your dashboards". */
  what: string;
  onRetry?: () => void;
  /** `null` on a top-level page, where the navigation is the way back. */
  back?: { href: string; label: string } | null;
}) {
  const status = error instanceof ApiError ? error.status : null;
  const { icon, title } = describe(error, what);
  // "Dataset not found" twice tells nobody more than once.
  const message =
    error instanceof ApiError
      ? error.message
      : "Something went wrong here. Try again, or reload the page.";
  const repeats = message.replace(/\.$/, "").toLowerCase() === title.toLowerCase();
  const description = repeats ? undefined : message;
  const canRetry = onRetry && status !== 401 && status !== 403 && status !== 404;

  return (
    <div role="alert">
      <EmptyState
        icon={icon}
        title={title}
        description={status === 401 ? "Please sign in again to continue." : description}
        primaryAction={
          status === 401 ? (
            <Button asChild className="cursor-pointer">
              <a href="/login">Sign in</a>
            </Button>
          ) : canRetry ? (
            <Button onClick={onRetry} className="cursor-pointer">
              Try again
            </Button>
          ) : undefined
        }
        secondaryAction={
          back && status !== 401 ? (
            <Button asChild variant="outline" className="cursor-pointer">
              <Link href={back.href}>{back.label}</Link>
            </Button>
          ) : undefined
        }
      />
    </div>
  );
}
