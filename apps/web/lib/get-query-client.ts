import { QueryClient } from "@tanstack/react-query";

const MAX_RETRY_WAIT_MS = 10_000;

/** The wait a 503 asked for in `Retry-After` (see `ApiError`), in ms. */
function retryAfterMs(err: unknown): number | null {
  const seconds = (err as { retryAfter?: number | null } | null)?.retryAfter;
  return typeof seconds === "number" ? seconds * 1000 : null;
}

/**
 * The app's QueryClient defaults. `staleTime` is > 0 on purpose: a hover or
 * route prefetch (`lib/client-prefetch.ts`) must still be fresh when the page
 * mounts, or the page would fetch the same data twice.
 */
export function makeQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 60_000,
        refetchOnWindowFocus: false,
        retry: (count, err: unknown) => {
          // Don't retry on 4xx – they're our fault, not the network's.
          const status = (err as { status?: number } | null)?.status;
          if (status && status >= 400 && status < 500) return false;
          // A server that asks for a long pause gets it: show its message instead of
          // keeping the page on a skeleton.
          if ((retryAfterMs(err) ?? 0) > MAX_RETRY_WAIT_MS) return false;
          return count < 2;
        },
        retryDelay: (count, err) =>
          retryAfterMs(err) ?? Math.min(1000 * 2 ** count, MAX_RETRY_WAIT_MS),
      },
    },
  });
}

let browserClient: QueryClient | undefined;

/**
 * The app-wide QueryClient. Browser: one client for the tab's lifetime, so
 * the cache persists across client-side navigations. Server: a throwaway.
 *
 * Exported - rather than read through `useQueryClient()` - because module pages
 * and dashboards wrap their content in their own isolated clients (a filter
 * commit must be able to reset a panel without touching the rest of the app). A
 * hook that has to share state with the app shell, like a module's compute
 * state, passes this client explicitly so the SSE handlers that keep it fresh and
 * the components that read it are looking at the same cache.
 */
export function getAppQueryClient(): QueryClient {
  if (typeof window === "undefined") return makeQueryClient();
  if (!browserClient) browserClient = makeQueryClient();
  return browserClient;
}
