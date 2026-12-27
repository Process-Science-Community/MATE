import type { AddRequest, AddStarter } from "@/components/dashboards/dashboard-canvas";

/** Where the canvas hangs its `AddStarter` for the palette, a sibling, to call. */
export interface AddStarterRef {
  current: AddStarter | null;
  /** A card chosen while the canvas was still loading. The canvas places it once it is there. */
  waiting?: AddRequest | null;
}

export function beginAdd(ref: AddStarterRef, req: AddRequest, e: React.PointerEvent | null): void {
  if (ref.current) ref.current(req, e);
  else ref.waiting = req;
}
