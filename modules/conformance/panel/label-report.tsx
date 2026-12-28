"use client";

import { PanelNotice } from "@/components/module-panel";

import type { LabelReport } from "./types";

/**
 * Surfaces activity-label mismatches between the reference model and the log -
 * the #1 reason a conformance run looks alarmingly red. Model tasks with no
 * matching log activity will deviate on every trace; log activities absent from
 * the model can never be replayed: alignments lower the fitness for them, token
 * replay passes over them. Renders nothing when both sides line up.
 */
export function LabelReportBanner({ report }: { report: LabelReport | undefined }) {
  if (!report) return null;
  const missingInLog = report.in_model_not_log ?? [];
  const missingInModel = report.in_log_not_model ?? [];
  if (missingInLog.length === 0 && missingInModel.length === 0) return null;

  return (
    <PanelNotice tone="warning">
      <div className="space-y-1.5 text-xs">
        <p className="text-sm font-medium">Activity names don&apos;t fully line up</p>
        {missingInLog.length > 0 && (
          <p>
            {missingInLog.length} reference{" "}
            {missingInLog.length === 1 ? "activity has" : "activities have"} no match in the log, so
            no case can follow the model through {missingInLog.length === 1 ? "it" : "them"}:{" "}
            <ChipList items={missingInLog} />
          </p>
        )}
        {missingInModel.length > 0 && (
          <p>
            {missingInModel.length} log{" "}
            {missingInModel.length === 1 ? "activity is" : "activities are"} not in the reference
            model. Every event of {missingInModel.length === 1 ? "it" : "them"} counts as a deviation,
            but token replay leaves the fitness unchanged: <ChipList items={missingInModel} />
          </p>
        )}
        <p>
          Names are compared exactly (ignoring case and extra spaces) — even a one-letter
          difference counts as a different activity. Rename the tasks in the model or the log
          activities to make them line up.
        </p>
      </div>
    </PanelNotice>
  );
}

function ChipList({ items, max = 12 }: { items: string[]; max?: number }) {
  const rest = items.length - max;
  return (
    <span className="inline-flex flex-wrap gap-1 align-middle">
      {items.slice(0, max).map((s) => (
        <code key={s} className="rounded bg-background/70 px-1 py-0.5 font-mono text-[11px]">
          {s}
        </code>
      ))}
      {rest > 0 && <span>+{rest} more</span>}
    </span>
  );
}
