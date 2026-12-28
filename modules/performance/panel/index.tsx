"use client";

import { useSearchParams } from "next/navigation";

import { InfoHint, KpiGrid, KpiTile } from "@/components/dashboards/kit";
import { PanelBody, PanelError, PanelSection } from "@/components/module-panel";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDateRange, formatDuration, formatNumber, parseLogTime } from "@/lib/format";

import { BottleneckTable } from "./bottleneck-table";
import { CycleTimeHistogram } from "./cycle-time-histogram";
import {
  useLogSummary,
  usePerformanceBottlenecks,
  usePerformanceCycleTimeDistribution,
  usePerformanceKpis,
} from "./queries";

// Calendar span between the log's first and last event, in seconds.
function spanSeconds(min: string | null, max: string | null): number | null {
  if (!min || !max) return null;
  const a = parseLogTime(min);
  const b = parseLogTime(max);
  if (Number.isNaN(a) || Number.isNaN(b)) return null;
  return Math.max(0, (b - a) / 1000);
}

export function PerformancePanel({ logId }: { logId: string; moduleId: string }) {
  const histo = usePerformanceCycleTimeDistribution(logId);
  const bottlenecks = usePerformanceBottlenecks(logId);
  // `?activity=`: the discovery map's "view performance metrics" jump names the clicked activity.
  const linkedActivity = useSearchParams().get("activity");

  return (
    <PanelBody>
      <div className="flex flex-col gap-2">
        <LogFigures logId={logId} />
        <SpeedFigures logId={logId} />
      </div>

      {histo.isError && !histo.data ? (
        <PanelError
          error={histo.error}
          what="the cycle time distribution"
          onRetry={() => void histo.refetch()}
        />
      ) : (
        <PanelSection
          title="Cycle time distribution"
          hint={
            <InfoHint label="What does the cycle time distribution show?">
              <p>
                How long cases take from start to finish. Each bar counts the cases that finished
                within that time range.
              </p>
              <p>
                Dashed lines: median = half of cases are faster; p90 / p95 = 90% / 95% of cases are
                faster.
              </p>
            </InfoHint>
          }
          actions={
            histo.data && (
              <span className="text-xs text-muted-foreground">
                min {formatDuration(histo.data.stats.min_cycle_time_s)} · max{" "}
                {formatDuration(histo.data.stats.max_cycle_time_s)}
              </span>
            )
          }
          contentClassName="h-72"
        >
          <CycleTimeHistogram data={histo.data} />
        </PanelSection>
      )}

      {bottlenecks.isError && !bottlenecks.data ? (
        <PanelError
          error={bottlenecks.error}
          what="the slowest steps"
          onRetry={() => void bottlenecks.refetch()}
        />
      ) : (
        <PanelSection
          title="Slowest steps compared with the others"
          description="Only steps that take far longer than a typical step. A shorter step that every case passes can cost more time in total: Performance Metrics (Java) ranks all steps by total time."
          hint={
            <InfoHint label="What counts as a bottleneck?">
              <p>
                A bottleneck is an activity where cases spend unusually long compared to the rest of
                the process. We flag activities whose time spent (waiting + processing, until the
                case moves on) is far above the typical range — a standard outlier rule.
              </p>
              <p className="text-background/70">
                Technically: average time spent at the activity ≥ median + 1.5 × interquartile range
                (IQR) across all activities.
              </p>
            </InfoHint>
          }
        >
          {bottlenecks.data ? (
            <BottleneckTable
              logId={logId}
              items={bottlenecks.data.items}
              linkedActivity={linkedActivity}
            />
          ) : (
            <Skeleton className="h-48 w-full" />
          )}
        </PanelSection>
      )}
    </PanelBody>
  );
}

/** What the log holds. */
function LogFigures({ logId }: { logId: string }) {
  const log = useLogSummary(logId);
  if (log.isError && !log.data) {
    return (
      <PanelError
        error={log.error}
        what="the size of the log"
        onRetry={() => void log.refetch()}
      />
    );
  }
  if (!log.data) return <FiguresLoading />;

  const { cases_count, events_count, variants_count, date_min, date_max } = log.data;
  const span = spanSeconds(date_min, date_max);
  return (
    <KpiGrid>
      <KpiTile label="Cases" value={formatNumber(cases_count)} hint="process instances" />
      <KpiTile label="Events" value={formatNumber(events_count)} hint="recorded activities" />
      <KpiTile label="Variants" value={formatNumber(variants_count)} hint="distinct paths" />
      <KpiTile
        label="Time span"
        value={formatDuration(span)}
        hint={span === null ? "no timestamps" : formatDateRange(date_min, date_max)}
      />
    </KpiGrid>
  );
}

/** How fast the process runs. */
function SpeedFigures({ logId }: { logId: string }) {
  const kpis = usePerformanceKpis(logId);
  if (kpis.isError && !kpis.data) {
    return (
      <PanelError
        error={kpis.error}
        what="the performance figures"
        onRetry={() => void kpis.refetch()}
      />
    );
  }
  if (!kpis.data) return <FiguresLoading />;

  const s = kpis.data.summary;
  return (
    <KpiGrid>
      <KpiTile
        label="Throughput"
        value={`${s.throughput_cases_per_day.toFixed(1)} cases/day`}
        hint={`from ${formatNumber(s.cases)} cases`}
        info="How many cases the process handles per day on average, measured over the full time span of this log. Higher means more volume gets through."
      />
      <KpiTile
        label="Avg cycle time"
        value={formatDuration(s.avg_cycle_time_s)}
        hint="average start → finish"
        info="How long a case takes from its first to its last recorded event, averaged across all cases. Nights, waiting and cancelled cases are included, and a case still running counts up to its latest event. A few very slow cases can pull this number up."
      />
      <KpiTile
        label="Median cycle time"
        value={formatDuration(s.median_cycle_time_s)}
        hint="half of cases are faster"
        info="Half of all cases finish within this time. Unlike the average, it is barely affected by rare, very slow cases — often the more 'typical' duration. Nights, waiting and cancelled cases are included."
      />
      <KpiTile
        label="P90 cycle time"
        value={formatDuration(s.p90_cycle_time_s)}
        hint="90% of cases under"
        info="90% of cases finish within this time; only the slowest 10% take longer. A realistic 'worst case' for most of your cases."
      />
    </KpiGrid>
  );
}

/** One row of tiles. */
function FiguresLoading() {
  return (
    <div role="status" aria-label="Loading">
      <KpiGrid>
        {[0, 1, 2, 3].map((i) => (
          <Skeleton key={i} className="h-20 w-full" />
        ))}
      </KpiGrid>
    </div>
  );
}
