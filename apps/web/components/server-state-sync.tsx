"use client";

import { useState } from "react";
import { useSession } from "next-auth/react";

import { useUi } from "@/lib/stores/ui";
import { useVizSettings, withoutCardScopes } from "@/lib/stores/visualization-settings";
import {
  NO_SYNC_IDENTITY,
  type SyncIdentity,
  nextSyncIdentity,
  pickData,
  useServerPersistedStore,
} from "@/lib/server-persist";

/**
 * Bridges the device-local zustand stores (`useUi`, `useVizSettings`) to
 * per-user server state. Renders nothing; mounted once under SessionProvider.
 *
 * Hydrates each store from the server on sign-in and debounce-saves changes
 * back, so these prefs are per-account (and follow the user across browsers)
 * instead of bleeding between accounts via shared localStorage.
 */
export function ServerStateSync() {
  const { data: session, status } = useSession();
  // Re-hydrate when the signed-in account changes – but not when the same account
  // comes back after a transient "unauthenticated" (a 503 from the session read
  // during a database failover): that would overwrite local edits made meanwhile.
  const [identity, setIdentity] = useState<SyncIdentity>(NO_SYNC_IDENTITY);
  const next = nextSyncIdentity(identity, status, session?.user?.email ?? null);
  if (next !== identity) setIdentity(next); // derived state, updated during render
  const { enabled, userKey } = next;

  useServerPersistedStore({
    store: useUi,
    key: "ui",
    enabled,
    userKey,
    debounceMs: 500,
    read: () => pickData(useUi.getState()),
    apply: (data) => useUi.getState().hydrate(data),
    legacyKey: "ff.ui",
  });

  useServerPersistedStore({
    store: useVizSettings,
    key: "viz",
    enabled,
    userKey,
    // Viz settings churn fast (slider/node drags) – a longer debounce keeps
    // the save rate sane; the tab-hide flush catches the final edit.
    debounceMs: 1000,
    // Strip per-card scopes on the way out. A dashboard card's render settings
    // belong to the BOARD, not the user: they have to travel with a shared or
    // exported board, and keying this user-wide blob by card id would grow it
    // without bound as cards come and go. They persist in the card's own
    // config instead (see `lib/dashboards/card-scope`).
    read: () => withoutCardScopes(pickData(useVizSettings.getState())),
    apply: (data) => useVizSettings.getState().hydrate(data),
    legacyKey: "ff.viz-settings.v1",
  });

  return null;
}
