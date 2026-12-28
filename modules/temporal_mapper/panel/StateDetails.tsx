"use client";

import Link from "next/link";

import { PanelSection } from "@/components/module-panel";
import { activityHref } from "@/lib/dashboards/drill";
import { formatNumber } from "@/lib/format";

import type { StateNode } from "./index";

/** `activity:<name>` or `transition:<JSON pair>`, as the API names a pattern. */
function Pattern({ logId, name }: { logId: string; name: string }) {
  if (name.startsWith("transition:")) {
    const [from, to] = JSON.parse(name.slice("transition:".length)) as [string, string];
    return (
      <>
        {from} → {to}
      </>
    );
  }
  const activity = name.slice("activity:".length);
  return (
    <Link href={activityHref(logId, activity)} className="text-foreground hover:underline">
      {activity}
    </Link>
  );
}

export function StateDetails({ logId, state }: { logId: string; state: StateNode | null }) {
  if (!state) {
    return (
      <PanelSection title="State details">
        <p className="text-sm text-muted-foreground">
          Select a state to inspect its periods and patterns.
        </p>
      </PanelSection>
    );
  }
  return (
    <PanelSection
      title={`State ${state.id}`}
      description={`${formatNumber(state.size)} member ${state.size === 1 ? "period" : "periods"}`}
      contentClassName="space-y-4"
    >
      <div
        tabIndex={0}
        role="region"
        aria-label="Member periods"
        className="max-h-36 overflow-auto rounded-md bg-muted/40 p-3 text-sm leading-relaxed tabular-nums"
      >
        {state.members.join(", ")}
      </div>
      <div className="space-y-2">
        <h3 className="text-sm font-semibold">Most frequent patterns</h3>
        <ul className="space-y-2 text-xs">
          {state.patterns.map((p) => (
            <li key={p.name} className="flex justify-between gap-3 border-b pb-2 last:border-0">
              <span className="min-w-0 break-words text-muted-foreground">
                <Pattern logId={logId} name={p.name} />
              </span>
              <strong className="tabular-nums">{formatNumber(p.count)}</strong>
            </li>
          ))}
        </ul>
      </div>
    </PanelSection>
  );
}
