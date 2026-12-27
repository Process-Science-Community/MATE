"use client";

import { useSyncExternalStore } from "react";

import { useTour } from "@/lib/stores/tour";
import { useUi } from "@/lib/stores/ui";

// Below this a pinned sidebar would leave less room for the page than for itself.
const ROOM_FOR_BOTH = "(min-width: 768px)";

function subscribe(onChange: () => void): () => void {
  const query = window.matchMedia(ROOM_FOR_BOTH);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

/**
 * Whether the sidebar takes its full width in the layout: the user pinned it, or the tour is
 * running (its click blocker eats the hover that would expand the rail). The tour only shows
 * it that way - writing the setting would keep it pinned for good if the page is closed
 * half-way through. Never on a phone-size window.
 */
export function useSidebarPinned(): boolean {
  const pinned = useUi((s) => s.sidebarPinned);
  const touring = useTour((s) => s.active);
  const room = useSyncExternalStore(
    subscribe,
    () => window.matchMedia(ROOM_FOR_BOTH).matches,
    () => true,
  );
  return room && (pinned || touring);
}
