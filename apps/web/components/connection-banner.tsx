"use client";

import { useSyncExternalStore } from "react";
import { WifiOff } from "lucide-react";

function subscribe(onChange: () => void): () => void {
  window.addEventListener("online", onChange);
  window.addEventListener("offline", onChange);
  return () => {
    window.removeEventListener("online", onChange);
    window.removeEventListener("offline", onChange);
  };
}

/** Says so while the browser is offline. Goes away by itself; the live-update stream
 * reconnects on its own and paused queries resume. */
export function ConnectionBanner() {
  const online = useSyncExternalStore(
    subscribe,
    () => navigator.onLine,
    () => true,
  );
  return (
    <div role="status">
      {!online && (
        <p className="flex items-center justify-center gap-2 border-b border-amber-500/30 bg-amber-500/15 px-4 py-1.5 text-sm text-amber-900 dark:text-amber-200">
          <WifiOff className="h-4 w-4 shrink-0" aria-hidden />
          You are offline. Nothing can be loaded or saved until the connection is back.
        </p>
      )}
    </div>
  );
}
