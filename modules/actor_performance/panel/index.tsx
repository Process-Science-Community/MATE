"use client";

/**
 * Actor Performance panel - three states:
 *
 * 1. Graph engine unreachable -> how to start it (administrators) or whom to ask;
 *    previous results, if cached, stay visible below.
 * 2. Reachable, no result     -> behavior-class explainer + Run.
 * 3. Result                   -> `results.tsx`.
 *
 * Run params travel through module config because subprocess jobs read
 * ctx.config. They are dataset-scoped (stored on the log via
 * PUT /datasets/{log_id}/config); the Neo4j connection fields stay per user on
 * the settings page and are never touched here.
 */

import { useEffect, useRef, useState } from "react";
import { Database, Loader2, Play, RefreshCw } from "lucide-react";
import { toast } from "sonner";
import { useQuery, useQueryClient } from "@tanstack/react-query";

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
  usePanelJob,
} from "@/components/module-panel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { api, ApiError } from "@/lib/api";
import { formatDuration, formatRelative, plainReason } from "@/lib/format";

import { ClassExplainer, Results, type ApResult } from "./results";

const MODULE = "/api/v1/modules/actor_performance";
const ACTIVE = ["queued", "running", "paused"];

interface Health {
  status: string;
  uri: string;
}

interface Role {
  is_admin: boolean;
}

/** The run options: dataset settings of this log. `locked`: an administrator set them. */
type DatasetConfig = { config: Record<string, unknown>; locked: boolean };

interface RunJob {
  id: string;
  status: string;
  error: string | null;
  payload_json?: { log_id?: string };
}

export default function ActorPerformancePanel({ logId }: { logId: string; moduleId: string }) {
  const qc = useQueryClient();

  const roleKey = ["actor_performance", "role"];
  const health = useQuery<Health>({
    queryKey: ["actor_performance", "health"],
    queryFn: () => api(`${MODULE}/health`),
    refetchOnWindowFocus: "always",
    // An administrator is starting the engine right now; everyone else has a button.
    refetchInterval: (q) =>
      q.state.data?.status !== "ok" && qc.getQueryData<Role>(roleKey)?.is_admin ? 8000 : false,
    retry: false,
  });
  const healthy = health.data?.status === "ok";
  // The worker's ctx carries no role, so the platform is asked, and only when it matters.
  const role = useQuery<Role>({
    queryKey: roleKey,
    queryFn: () => api("/api/v1/admin/export-info"),
    enabled: !health.isLoading && !healthy,
    staleTime: Infinity,
  });
  const isAdmin = role.data?.is_admin === true;

  const resultsKey = ["actor_performance", "results", logId];
  const results = useQuery<ApResult>({
    queryKey: resultsKey,
    queryFn: () => api(`${MODULE}/results?log_id=${encodeURIComponent(logId)}`),
  });
  const data = results.data;
  const ready = data?.status === "ready";

  const configUrl = `${MODULE}/datasets/${logId}/config`;
  const configKey = ["modules", "actor_performance", "datasets", logId, "config"];
  const cfg = useQuery<DatasetConfig>({
    queryKey: configKey,
    queryFn: () => api(configUrl),
    staleTime: 60_000,
  });
  const [minFreq, setMinFreq] = useState(0);
  const [maxEdges, setMaxEdges] = useState(150);
  const seeded = useRef(false);
  useEffect(() => {
    // Locked values always win over what was typed: they are what the run computes with.
    if (cfg.data && (!seeded.current || cfg.data.locked)) {
      seeded.current = !cfg.data.locked; // after a lock, the log's own values come back
      const c = cfg.data.config;
      setMinFreq(Number(c.edge_min_freq ?? 0) || 0);
      setMaxEdges(Number(c.max_edges ?? 150) || 150);
    }
  }, [cfg.data]);
  const locked = !!cfg.data?.locked;

  // ── run lifecycle ──────────────────────────────────────────────────────────
  // The log's newest run, so a reload or a second tab shows the run that is going on.
  const jobKey = ["actor_performance", "job", logId];
  const lastJob = useQuery<RunJob | null>({
    queryKey: jobKey,
    queryFn: async () => {
      const jobs = await api<RunJob[]>("/api/v1/jobs?type=module.actor_performance.run&limit=100");
      return jobs.find((j) => j.payload_json?.log_id === logId) ?? null;
    },
    refetchOnWindowFocus: "always",
  });
  const activeId =
    lastJob.data && ACTIVE.includes(lastJob.data.status) ? lastJob.data.id : null;
  const job = usePanelJob((ok) => {
    // The platform announces the end of every job itself.
    if (ok) void qc.invalidateQueries({ queryKey: resultsKey });
    else void health.refetch();
    void qc.invalidateQueries({ queryKey: jobKey });
  });
  const { follow } = job;
  useEffect(() => follow(activeId), [activeId, follow]);
  const [kicking, setKicking] = useState(false);
  const running = kicking || activeId != null;

  async function run() {
    if (running) return;
    setKicking(true);
    try {
      if (!locked) {
        const saved = await api<DatasetConfig>(configUrl, {
          method: "PUT",
          json: { overrides: { edge_min_freq: minFreq, max_edges: maxEdges } },
        });
        qc.setQueryData(configKey, saved);
      }
      const { job_id } = await api<{ job_id: string }>(
        `${MODULE}/run?log_id=${encodeURIComponent(logId)}`,
        { method: "POST" },
      );
      qc.setQueryData<RunJob>(jobKey, { id: job_id, status: "queued", error: null });
    } catch (e) {
      toast.error(
        e instanceof ApiError ? `Could not start: ${String(e.detail)}` : "Could not start analysis",
      );
    } finally {
      setKicking(false);
    }
  }

  async function cancel() {
    try {
      await api(`/api/v1/jobs/${activeId}/cancel`, { method: "POST" });
    } catch {
      toast.error("Could not cancel the analysis");
    }
  }

  const configChanged =
    ready &&
    data?.params != null &&
    (minFreq !== data.params.edge_min_freq || maxEdges !== data.params.max_edges);
  const failure = !running && lastJob.data?.status === "failed" ? lastJob.data.error : null;
  const fieldsOff = running || locked || !cfg.data;

  return (
    <PanelBody>
      <PanelToolbar
        actions={
          <>
            {ready && data?.generated_at && (
              <span className="text-xs text-muted-foreground">
                Last run {formatRelative(data.generated_at)}
                {data.runtime_seconds != null && <> · {formatDuration(data.runtime_seconds)}</>}
              </span>
            )}
            {configChanged && !running && (
              <Badge
                variant="outline"
                className="border-amber-500/60 text-amber-700 dark:text-amber-400"
                title="The options differ from the run shown - Re-run to apply them"
              >
                Re-run to apply
              </Badge>
            )}
            <Button onClick={() => void run()} busy={running} disabled={!running && (lastJob.isLoading || !cfg.data || !healthy)}>
              {running ? (
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
              ) : ready ? (
                <RefreshCw className="h-4 w-4" aria-hidden />
              ) : (
                <Play className="h-4 w-4" aria-hidden />
              )}
              {running ? "Running…" : ready ? "Re-run" : "Run analysis"}
            </Button>
          </>
        }
      >
        <NumberField
          label="Min. transition frequency"
          hint="0 keeps every transition."
          className="w-36"
          min={0}
          max={100000}
          step={1}
          value={minFreq}
          onCommit={(v) => setMinFreq(Math.round(v))}
          disabled={fieldsOff}
        />
        <NumberField
          label="Max. transitions"
          hint="10 to 1000, the most frequent first."
          className="w-36"
          min={10}
          max={1000}
          step={1}
          value={maxEdges}
          onCommit={(v) => setMaxEdges(Math.round(v))}
          disabled={fieldsOff}
        />
      </PanelToolbar>

      {locked && <PanelNotice>An administrator set these values.</PanelNotice>}
      {cfg.isError && !cfg.data && (
        <PanelError error={cfg.error} what="the run options" onRetry={() => void cfg.refetch()} />
      )}
      {running && (
        <PanelSection
          title="Analysis running"
          description="You can leave this page; the result is kept."
          actions={
            activeId && (
              <Button size="sm" variant="outline" onClick={() => void cancel()}>
                Cancel
              </Button>
            )
          }
        >
          <PanelProgress percent={job.percent} message={job.message ?? "Queued…"} />
        </PanelSection>
      )}
      {failure && (
        <PanelNotice tone="error">
          <p className="font-medium">The last analysis failed.</p>
          <p className="max-h-40 overflow-y-auto whitespace-pre-wrap text-xs">{plainReason(failure)}</p>
        </PanelNotice>
      )}

      {!health.isLoading && !healthy && !role.isLoading && (
        <Setup
          health={health.data}
          isAdmin={isAdmin}
          checking={health.isFetching}
          onCheck={() => void health.refetch()}
        />
      )}

      {results.isLoading ? (
        <PanelLoading className="h-64" />
      ) : results.isError && !results.data ? (
        <PanelError
          error={results.error}
          what="the decomposition"
          onRetry={() => void results.refetch()}
        />
      ) : ready && data ? (
        <Results data={data} />
      ) : healthy && !running ? (
        <ClassExplainer />
      ) : null}
    </PanelBody>
  );
}

function Setup({
  health,
  isAdmin,
  checking,
  onCheck,
}: {
  health: Health | undefined;
  isAdmin: boolean;
  checking: boolean;
  onCheck: () => void;
}) {
  const authFailed = health?.status === "auth-failed";
  const title = authFailed ? "Neo4j rejected the credentials" : "The graph engine is not running";
  const check = (
    <Button size="sm" variant="outline" onClick={onCheck} disabled={checking}>
      Check again
    </Button>
  );
  if (!isAdmin) {
    return (
      <EmptyState
        icon={Database}
        title={title}
        description="This analysis runs in a separate graph engine. Ask an administrator to start it or to check its connection."
        primaryAction={check}
        className="py-10"
      />
    );
  }
  return (
    <PanelSection
      title={title}
      description="This analysis runs in a separate Neo4j server, used as scratch space for each run."
      actions={check}
      contentClassName="space-y-2 text-xs"
    >
      {authFailed ? (
        <p>
          Set the same password in the module settings (or MATE_NEO4J_PASSWORD / NEO4J_PASSWORD in{" "}
          <Code>.env</Code>) and in the Neo4j server.
        </p>
      ) : (
        <>
          <p className="text-muted-foreground">
            Docker stack: set <Code>COMPOSE_PROFILES=graph</Code> in <Code>.env</Code> and re-run
            compose (see DEPLOY.md §4b). Host-mode dev: start it once by hand -
          </p>
          <pre
            tabIndex={0}
            className="overflow-x-auto rounded-md bg-muted p-3 text-[11px] leading-relaxed outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
          >
            {`docker run -d --name mate-neo4j \\
  -p 127.0.0.1:7687:7687 \\
  -e NEO4J_AUTH=neo4j/mate-graph-dev \\
  -e NEO4J_PLUGINS='["apoc"]' \\
  -e APOC_IMPORT_FILE_ENABLED=true \\
  -e NEO4J_apoc_import_file_enabled=true \\
  -e NEO4J_server_memory_heap_max__size=2G \\
  -v "$(pwd)/data/neo4j-import":/var/lib/neo4j/import \\
  neo4j:5.26-community`}
          </pre>
          <p className="text-muted-foreground">
            Checked {health?.uri ?? "bolt://localhost:7687"} - this card refreshes automatically.
          </p>
        </>
      )}
    </PanelSection>
  );
}

function Code({ children }: { children: string }) {
  return <code className="rounded bg-muted px-1 py-0.5">{children}</code>;
}
