"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { SearchX, Sparkles } from "lucide-react";

import { InfoHint, LegendDot } from "@/components/dashboards/kit";
import { EmptyState } from "@/components/empty-state";
import { PanelBody, PanelError, PanelLoading, PanelNotice, PanelSection } from "@/components/module-panel";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatLogTime } from "@/lib/format";

import { type Cv4cddResults, useCv4cddImage, useCv4cddResults } from "./queries";

// Same colours as the boxes on the drift map (cv4cdd_core.py) and the platform's over-time charts.
const DRIFT_COLORS: Record<string, string> = {
  sudden: "rgb(220 38 38)",
  gradual: "rgb(30 144 255)",
  incremental: "rgb(217 70 239)",
  recurring: "rgb(6 182 212)",
};

/** The lowest “Number of windows” the settings accept (manifest.yaml). */
const MIN_WINDOWS = 50;

const DRIFT_TYPES = [
  ["Sudden", "A single point where the process abruptly changes."],
  ["Gradual", "Old and new variants co-exist for a while before the switch completes."],
  ["Incremental", "The process drifts in a series of small adjustments over time."],
  ["Recurring", "An earlier process version returns and replaces the current one."],
];

function DriftType({ type, count }: { type: string; count?: number }) {
  const label = type.charAt(0).toUpperCase() + type.slice(1);
  return (
    <LegendDot
      color={DRIFT_COLORS[type] ?? "rgb(202 138 4)"}
      label={count === undefined ? label : `${label} ×${count}`}
    />
  );
}

export function Cv4cddPanel({ logId }: { logId: string; moduleId: string }) {
  const results = useCv4cddResults(logId);

  if (results.isLoading) return <PanelLoading />;
  if (!results.data) {
    return (
      <PanelError
        error={results.error}
        what="the detected drifts"
        onRetry={() => void results.refetch()}
      />
    );
  }
  if (!results.data.ran) {
    return (
      <EmptyState
        icon={Sparkles}
        title="Detection has not run on this data"
        description="The log has changed since the last detection, or none has run yet. Reload the page to start it."
      />
    );
  }
  return (
    <PanelBody>
      <SmallLogNotice logId={logId} results={results.data} />
      <div className="grid items-start gap-4 lg:grid-cols-2">
        <Drifts results={results.data} />
        <DriftMap logId={logId} />
      </div>
    </PanelBody>
  );
}

function SmallLogNotice({
  logId,
  results: { n_windows, empty_windows },
}: {
  logId: string;
  results: Cv4cddResults;
}) {
  if (!empty_windows) return null;
  const cases = n_windows - empty_windows;
  return (
    <PanelNotice tone="warning">
      This log has only {cases} cases for {n_windows} windows, so the last {empty_windows} windows are
      empty and dark on the map. A drift marked where the dark area begins is not a change of the
      process.{" "}
      {n_windows > MIN_WINDOWS ? (
        <>
          To avoid it, set “Number of windows” on the{" "}
          <Link href={`/processes/${logId}?tab=settings`} className="underline underline-offset-2">
            log&apos;s Settings tab
          </Link>{" "}
          to {Math.max(MIN_WINDOWS, cases)}.
        </>
      ) : (
        `The detection needs at least ${MIN_WINDOWS} cases to fill every window.`
      )}
    </PanelNotice>
  );
}

function Drifts({ results }: { results: Cv4cddResults }) {
  const { drifts, n_windows, confidence_threshold } = results;
  const threshold =
    confidence_threshold === undefined ? null : `${(confidence_threshold * 100).toFixed(0)}%`;
  const types = [...new Set(drifts.map((d) => d.type))];

  return (
    <PanelSection
      title="Detected drifts"
      hint={
        <InfoHint label="What do the drift types mean?">
          {DRIFT_TYPES.map(([name, text]) => (
            <p key={name}>
              <strong>{name}:</strong> {text}
            </p>
          ))}
        </InfoHint>
      }
      description={`${threshold ? `confidence ≥ ${threshold} · ` : ""}${n_windows} windows`}
      actions={
        types.length > 0 && (
          <span className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
            {types.map((type) => (
              <DriftType key={type} type={type} count={drifts.filter((d) => d.type === type).length} />
            ))}
          </span>
        )
      }
    >
      {drifts.length === 0 ? (
        <EmptyState
          icon={SearchX}
          title="No drifts found"
          description={`The detection ran and found no change with a confidence above ${threshold ?? "the threshold"}. To see weaker signals, lower the threshold on the log's Settings tab.`}
          className="py-8"
        />
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Type</TableHead>
              <TableHead>Start</TableHead>
              <TableHead>End</TableHead>
              <TableHead className="text-right">Confidence</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {drifts.map((d, i) => (
              <TableRow key={i}>
                <TableCell>
                  <DriftType type={d.type} />
                </TableCell>
                <TableCell className="tabular-nums text-muted-foreground">
                  {formatTime(d.start_timestamp)}
                </TableCell>
                <TableCell className="tabular-nums text-muted-foreground">
                  {formatTime(d.end_timestamp)}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {(d.confidence * 100).toFixed(1)}%
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </PanelSection>
  );
}

function DriftMap({ logId }: { logId: string }) {
  const image = useCv4cddImage(logId);
  const [src, setSrc] = useState<string>();
  useEffect(() => {
    if (!image.data) return;
    const objectUrl = URL.createObjectURL(image.data);
    setSrc(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [image.data]);

  return (
    <PanelSection
      title="Drift map"
      description="How alike the process was in every pair of windows: bright = alike, dark = different. Both axes are time, oldest at the top left. Each box is a detected drift."
    >
      {image.isError && !image.data ? (
        <PanelNotice tone="error">
          The drift map could not be loaded.{" "}
          <Button variant="link" size="sm" className="h-auto p-0" onClick={() => void image.refetch()}>
            Try again
          </Button>
        </PanelNotice>
      ) : src ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          src={src}
          alt="Similarity matrix of the windows, with a labelled box around each detected drift"
          className="aspect-square w-full max-w-xl rounded-md border"
        />
      ) : (
        <Skeleton className="aspect-square w-full max-w-xl" />
      )}
    </PanelSection>
  );
}

const formatTime = (iso: string) =>
  formatLogTime(iso, { dateStyle: "medium", timeStyle: "short" });
