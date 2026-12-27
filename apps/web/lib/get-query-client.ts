import { QueryClient } from "@tanstack/react-query";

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
          return count < 2;
        },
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
