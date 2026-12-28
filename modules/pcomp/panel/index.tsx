"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FlaskConical, Loader2, Play } from "lucide-react";

import { KpiGrid, KpiTile } from "@/components/dashboards/kit";
import { EmptyState } from "@/components/empty-state";
import {
  NumberField,
  PanelBody,
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelProgress,
  PanelSection,
  PanelToolbar,
  SelectField,
  SwitchField,
  usePanelJob,
} from "@/components/module-panel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { formatNumber } from "@/lib/format";

interface LogSummary {
  id: string;
  name: string;
  log_model: string;
  status: string;
  cases_count?: number | null;
}

interface PermutationResult {
  kind: "pcomp_permutation_test";
  pvalue: number;
  distribution_size: number;
  seed: number;
  weighted_time_cost: boolean;
}

interface BootstrapResult {
  kind: "pcomp_bootstrap_test";
  pvalue: number;
  bootstrapping_dist_size: number;
  resample_size: number;
  seed: number;
}

type TestResult = PermutationResult | BootstrapResult;
type Test = "permutation" | "bootstrap";

/** What a test is started with. */
interface TestRequest {
  other_log_id: string;
  distribution_size?: number;
  bootstrapping_dist_size?: number;
  resample_size?: number;
  seed: number;
  weighted_time_cost?: boolean;
}

interface TestJob {
  id: string;
  status: string;
  created_at: string;
  payload_json: { log_id?: string; _extras?: { body?: TestRequest } };
}

const MOD = "/api/v1/modules/pcomp";

const TESTS = [
  { value: "permutation", label: "Permutation test" },
  { value: "bootstrap", label: "Bootstrap test" },
] as const;

const ABOUT: Record<Test, string> = {
  permutation:
    "Mixes the cases of both logs at random and measures how often two such groups differ more than your logs do.",
  bootstrap:
    "P-P-UP test: draws samples from this log alone and measures how often they differ from it as much as the second log does. Could both come from the same unknown process?",
};

/** No sampled distance reached the observed one: the test can say no more than that p is
 * below one part of its distribution, and "p = 0.0000" would claim more. */
function pvalueText(result: TestResult): string {
  if (result.pvalue > 0) return `p = ${result.pvalue.toFixed(4)}`;
  const size =
    result.kind === "pcomp_permutation_test"
      ? result.distribution_size
      : result.bootstrapping_dist_size;
  return `p < ${Math.ceil(10_000 / size) / 10_000}`; // rounded up: 1/300 is not below 0.003
}

/** The test of this log that still waits or runs, if any: a reload does not lose it. */
async function runningTest(logId: string) {
  const found = await Promise.all(
    TESTS.map(async ({ value }) => {
      const jobs = await api<TestJob[]>(`/api/v1/jobs?type=module.pcomp.${value}-test&limit=50`);
      return jobs
        .filter((j) => ["queued", "running"].includes(j.status) && j.payload_json.log_id === logId)
        .map((j) => ({ id: j.id, test: value, at: j.created_at, body: j.payload_json._extras?.body }));
    }),
  );
  return found.flat().sort((a, b) => b.at.localeCompare(a.at))[0];
}

function verdict(pvalue: number): { label: string; color: string } {
  if (pvalue < 0.01)
    return { label: "Highly significant difference (p < 0.01)", color: "text-red-700 dark:text-red-400" };
  if (pvalue < 0.05)
    return { label: "Significant difference (p < 0.05)", color: "text-amber-700 dark:text-amber-400" };
  return {
    label:
      pvalue < 0.1 ? "Marginal difference (p < 0.10)" : "No significant difference (p ≥ 0.10)",
    color: "text-emerald-700 dark:text-emerald-400",
  };
}

export default function PcompPanel({ logId }: { logId: string; moduleId: string }) {
  const qc = useQueryClient();
  const [picked, setPicked] = useState<string | null>(null);
  const [test, setTest] = useState<Test>("permutation");
  const [size, setSize] = useState(1000);
  const [resample, setResample] = useState(1);
  const [seed, setSeed] = useState(42);
  const [weighted, setWeighted] = useState(true);
  const [problem, setProblem] = useState<string | null>(null);
  // A test has just ended and its result is on the way.
  const [landing, setLanding] = useState(false);

  const logsQ = useQuery({
    queryKey: ["modules", "pcomp", "logs"],
    queryFn: () => api<LogSummary[]>("/api/v1/event-logs?status=ready"),
    staleTime: 30_000,
  });
  const logs = (logsQ.data ?? []).filter(
    (l) => l.log_model === "case_centric" && l.status === "ready" && l.id !== logId,
  );
  const otherId = picked ?? logs[0]?.id ?? "";

  // The latest result of this test against this log. `null`: none, or a log has changed since.
  const resultQ = useQuery({
    queryKey: ["modules", "pcomp", "result", logId, otherId, test],
    queryFn: () =>
      api<TestResult>(`${MOD}/results?log_id=${logId}&other_log_id=${otherId}&test=${test}`).catch(
        (e: Error & { status?: number }) => {
          if (e.status === 404) return null;
          throw e;
        },
      ),
    enabled: Boolean(otherId),
  });

  const job = usePanelJob((ok, error) => {
    if (ok) {
      setLanding(true);
      void qc
        .invalidateQueries({ queryKey: ["modules", "pcomp", "result", logId] })
        .finally(() => setLanding(false));
    } else if (error !== "cancelled") setProblem(`The test failed: ${error ?? "unknown error"}`);
  });
  const { follow } = job;
  // Which log's running test has been looked for: until then a second one could be started.
  const [lookedFor, setLookedFor] = useState<string | null>(null);
  // Not `usePanelJob`'s own `resume`: there are two kinds of test, and the controls have to show
  // the pair of logs and the settings of the one that runs.
  useEffect(() => {
    let gone = false;
    runningTest(logId).then(
      (found) => {
        if (gone) return;
        setLookedFor(logId);
        if (!found?.body) return;
        const { body } = found;
        setTest(found.test);
        setPicked(body.other_log_id);
        setSize(body.distribution_size ?? body.bootstrapping_dist_size ?? 1000);
        setResample(body.resample_size ?? 1);
        setSeed(body.seed);
        setWeighted(body.weighted_time_cost ?? true);
        follow(found.id);
      },
      // Without the list the page works, it only does not show the running test.
      () => {
        if (!gone) setLookedFor(logId);
      },
    );
    return () => {
      gone = true;
    };
  }, [logId, follow]);
  const start = useMutation({
    mutationFn: () =>
      api<{ job_id: string }>(`${MOD}/${test}-test?log_id=${logId}`, {
        method: "POST",
        json:
          test === "permutation"
            ? { other_log_id: otherId, distribution_size: size, seed, weighted_time_cost: weighted }
            : { other_log_id: otherId, bootstrapping_dist_size: size, resample_size: resample, seed },
      }),
    onMutate: () => setProblem(null),
    onSuccess: (r) => job.follow(r.job_id),
    onError: (e) => setProblem(`The test could not start: ${e.message}`),
  });
  const running = Boolean(job.jobId) || start.isPending;

  if (logsQ.isLoading) return <PanelLoading toolbar className="h-64" />;
  if (logsQ.isError && !logsQ.data) {
    return (
      <PanelError
        error={logsQ.error}
        what="your event logs"
        onRetry={() => void logsQ.refetch()}
      />
    );
  }
  if (!otherId) {
    return (
      <EmptyState
        icon={FlaskConical}
        title="A second log is needed"
        description="Pcomp tests whether this log and another one differ by more than chance. To compare two groups of cases of this log, use Process Comparison."
        primaryAction={
          <Button asChild>
            <Link href="/processes/import">Import another log</Link>
          </Button>
        }
        secondaryAction={
          <Button asChild variant="outline">
            <Link href={`/processes/${logId}/modules/process_comparison`}>
              Open Process Comparison
            </Link>
          </Button>
        }
      />
    );
  }

  const runButton = (
    <Button busy={running} disabled={lookedFor !== logId} onClick={() => start.mutate()}>
      {running ? <Loader2 className="animate-spin" aria-hidden /> : <Play aria-hidden />}
      {running ? "Running…" : `Run ${test} test`}
    </Button>
  );

  return (
    <PanelBody>
      <PanelToolbar actions={runButton}>
        <SelectField
          label="Compare this log with"
          className="w-72"
          value={otherId}
          options={logs.map((l) => ({
            value: l.id,
            label:
              typeof l.cases_count === "number"
                ? `${l.name} · ${formatNumber(l.cases_count)} cases`
                : l.name,
          }))}
          onChange={(id) => {
            setPicked(id);
            setProblem(null);
          }}
          disabled={running}
        />
        <SelectField
          label="Test"
          className="w-44"
          value={test}
          options={TESTS}
          onChange={(t) => {
            setTest(t);
            setProblem(null);
          }}
          disabled={running}
        />
        <NumberField
          label="Distribution size"
          value={size}
          min={100}
          max={20000}
          step={100}
          onCommit={setSize}
          disabled={running}
        />
        {test === "bootstrap" && (
          <NumberField
            label="Resample size (0.1–1)"
            value={resample}
            min={0.1}
            max={1}
            step={0.1}
            onCommit={setResample}
            disabled={running}
          />
        )}
        <NumberField
          label="Seed"
          value={seed}
          min={0}
          max={2 ** 32 - 1}
          step={1}
          onCommit={setSeed}
          disabled={running}
        />
        {test === "permutation" && (
          <SwitchField
            label="Weighted time cost"
            checked={weighted}
            onChange={setWeighted}
            disabled={running}
          />
        )}
      </PanelToolbar>

      {problem && <PanelNotice tone="error">{problem}</PanelNotice>}

      {running ? (
        <PanelSection>
          <PanelProgress percent={job.percent} message={job.message ?? "Waiting to start"} />
        </PanelSection>
      ) : resultQ.isLoading || landing ? (
        <PanelLoading className="h-56" />
      ) : resultQ.isError && !resultQ.data ? (
        <PanelError
          error={resultQ.error}
          what="the test result"
          onRetry={() => void resultQ.refetch()}
        />
      ) : resultQ.data ? (
        <Result result={resultQ.data} test={test} />
      ) : (
        <EmptyState
          icon={FlaskConical}
          title="Do these two logs really differ?"
          description={ABOUT[test]}
          primaryAction={runButton}
        />
      )}
    </PanelBody>
  );
}

function Result({ result, test }: { result: TestResult; test: Test }) {
  const { label, color } = verdict(result.pvalue);
  return (
    <PanelSection
      title={`${test === "permutation" ? "Permutation" : "Bootstrap"} test result`}
      description={ABOUT[test]}
      contentClassName="space-y-4"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <span className={cn("text-4xl font-bold tracking-tight", color)}>{pvalueText(result)}</span>
        <Badge variant="outline" className={cn("whitespace-normal", color)}>
          {label}
        </Badge>
      </div>
      <KpiGrid>
        {result.kind === "pcomp_permutation_test" ? (
          <>
            <KpiTile label="Distribution size" value={formatNumber(result.distribution_size)} />
            <KpiTile label="Seed" value={String(result.seed)} />
            <KpiTile label="Weighted time cost" value={result.weighted_time_cost ? "Yes" : "No"} />
          </>
        ) : (
          <>
            <KpiTile label="Distribution size" value={formatNumber(result.bootstrapping_dist_size)} />
            <KpiTile label="Resample size" value={String(result.resample_size)} />
            <KpiTile label="Seed" value={String(result.seed)} />
          </>
        )}
      </KpiGrid>
    </PanelSection>
  );
}
