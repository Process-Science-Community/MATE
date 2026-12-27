"use client";

import dynamic from "next/dynamic";

import { Skeleton } from "@/components/ui/skeleton";
import type { VizComponent } from "@/lib/visualizations/types";

/**
 * A registry component whose code loads with the first card that draws it.
 *
 * Every page that can show a card imports the whole registry (picker, settings,
 * defaults), so a static import there puts recharts, React Flow and elkjs in the
 * first load of the module page, the board and the Studio. Use this for any viz
 * that pulls in a chart or graph library.
 */
export function lazyViz(load: () => Promise<VizComponent>): VizComponent {
  return dynamic(() => load().then((C) => ({ default: C })), {
    ssr: false,
    loading: () => <Skeleton className="h-full w-full" />,
  });
}
