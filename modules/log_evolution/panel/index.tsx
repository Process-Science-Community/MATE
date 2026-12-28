"use client";

import { useState } from "react";

import { PanelBody, PanelError, PanelSection, PanelToolbar, SelectField } from "@/components/module-panel";
import { formatNumber } from "@/lib/format";

import ActiveCases from "../widgets/ActiveCases";
import ActivityMix from "../widgets/ActivityMix";
import ArrivalsCompletions from "../widgets/ArrivalsCompletions";
import DottedChart from "../widgets/DottedChart";
import { useDotted, useEvolution, type Granularity } from "./queries";

const GRANULARITIES: { value: Granularity; label: string }[] = [
  { value: "auto", label: "Auto" },
  { value: "daily", label: "Daily" },
  { value: "weekly", label: "Weekly" },
  { value: "monthly", label: "Monthly" },
  { value: "quarterly", label: "Quarterly" },
  { value: "yearly", label: "Yearly" },
];

const numbers = (values: number[]) =>
  values.map((n) => ({ value: String(n), label: formatNumber(n) }));
const TOP_N = numbers([4, 6, 8, 10, 12]);
const MAX_POINTS = numbers([2000, 4000, 8000, 12000, 20000]);

export default function LogEvolutionPanel({ logId }: { logId: string; moduleId: string }) {
  const [granularity, setGranularity] = useState<Granularity>("auto");
  const [topN, setTopN] = useState("8");
  const [maxPoints, setMaxPoints] = useState("8000");
  // The same queries the charts below read, here for the reason and the retry.
  const evolution = useEvolution(logId, granularity);
  const dotted = useDotted(logId, Number(maxPoints));

  return (
    <PanelBody>
      <PanelToolbar>
        <SelectField
          label="Granularity"
          value={granularity}
          options={GRANULARITIES}
          onChange={setGranularity}
          className="w-36"
        />
        <SelectField
          label="Activities shown"
          value={topN}
          options={TOP_N}
          onChange={setTopN}
          className="w-28"
        />
        <SelectField
          label="Dotted-chart points"
          value={maxPoints}
          options={MAX_POINTS}
          onChange={setMaxPoints}
          className="w-32"
        />
      </PanelToolbar>

      {evolution.isError && !evolution.data ? (
        <PanelError
          error={evolution.error}
          what="the volumes over time"
          onRetry={() => void evolution.refetch()}
        />
      ) : (
        <>
          <div className="grid gap-4 lg:grid-cols-2">
            <PanelSection title="Arrivals & completions" contentClassName="h-72">
              <ArrivalsCompletions logId={logId} config={{ granularity }} />
            </PanelSection>
            <PanelSection title="Active cases (work in progress)" contentClassName="h-72">
              <ActiveCases logId={logId} config={{ granularity }} />
            </PanelSection>
          </div>
          <PanelSection title="Activity mix over time" contentClassName="h-80">
            <ActivityMix logId={logId} config={{ granularity, top_n: Number(topN) }} />
          </PanelSection>
        </>
      )}

      {dotted.isError && !dotted.data ? (
        <PanelError
          error={dotted.error}
          what="the dotted chart"
          onRetry={() => void dotted.refetch()}
        />
      ) : (
        <PanelSection title="Dotted chart" contentClassName="h-[32rem]">
          <DottedChart logId={logId} config={{ max_points: Number(maxPoints) }} />
        </PanelSection>
      )}
    </PanelBody>
  );
}
