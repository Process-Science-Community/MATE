"use client";

import { useEffect, useRef, useState } from "react";
import { Bot, Loader2, Play } from "lucide-react";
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
  SwitchField,
  usePanelJob,
} from "@/components/module-panel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { api, ApiError } from "@/lib/api";
import { plainReason } from "@/lib/format";

import { resultsKey, simJobKey, useAgentSimResults, useSimulationGate } from "./queries";
import { Results } from "./results";

interface RunConfig {
  num_simulations: number;
  central_orchestration: boolean;
  extr_delays: boolean;
  determine_automatically: boolean;
}

/** The run options: dataset settings of this log. `locked`: an administrator set them. */
interface DatasetConfig {
  config: Partial<RunConfig>;
  locked: boolean;
}

const DEFAULTS: RunConfig = {
  num_simulations: 5,
  central_orchestration: false,
  extr_delays: false,
  determine_automatically: false,
};

export default function AgentSimulatorPanel({ logId }: { logId: string; moduleId: string }) {
  const qc = useQueryClient();
  const results = useAgentSimResults(logId);
  const data = results.data;
  const ready = data?.status === "ready";

  // ── module config (the only channel for run params into a subprocess job) ──
  // Run params are dataset-scoped: stored on this log, not on the user.
  const configUrl = `/api/v1/modules/agentsimulator/datasets/${logId}/config`;
  const configKey = ["modules", "agentsimulator", "datasets", logId, "config"];
  const cfgQuery = useQuery<DatasetConfig>({
    queryKey: configKey,
    queryFn: () => api(configUrl),
    staleTime: 60_000,
  });
  const [form, setForm] = useState<RunConfig>(DEFAULTS);
  const seeded = useRef(false);
  useEffect(() => {
    // Locked values always win over what was chosen: they are what the run computes with.
    if (cfgQuery.data && (!seeded.current || cfgQuery.data.locked)) {
      seeded.current = !cfgQuery.data.locked; // after a lock, the log's own values come back
      setForm({ ...DEFAULTS, ...cfgQuery.data.config });
    }
  }, [cfgQuery.data]);
  const locked = !!cfgQuery.data?.locked;
  const set = (patch: Partial<RunConfig>) => setForm((f) => ({ ...f, ...patch }));

  // ── run lifecycle ──────────────────────────────────────────────────────
  // The gate finds the log's newest run, wherever it was started; the job stream
  // then reports its progress and its end, so the panel does not poll.
  const gate = useSimulationGate(logId, { poll: false });
  const activeId = gate.activeJob?.id ?? null;
  const job = usePanelJob((ok) => {
    // The platform announces the end of every job itself.
    if (ok) void qc.invalidateQueries({ queryKey: resultsKey(logId) });
    void qc.invalidateQueries({ queryKey: simJobKey(logId) });
  });
  const { follow } = job;
  useEffect(() => follow(activeId), [activeId, follow]);
  // `kicking` covers the config PUT that precedes the enqueue mutation, so a
  // double-click can't start two runs.
  const [kicking, setKicking] = useState(false);
  const running = kicking || gate.starting || activeId != null;

  async function run() {
    if (running || !cfgQuery.data) return;
    setKicking(true);
    try {
      if (!locked) {
        const saved = await api<DatasetConfig>(configUrl, {
          method: "PUT",
          json: { overrides: form },
        });
        qc.setQueryData(configKey, saved);
      }
      await gate.startAsync();
    } catch (e) {
      toast.error(
        e instanceof ApiError ? `Could not start: ${String(e.detail)}` : "Could not start simulation",
      );
    } finally {
      setKicking(false);
    }
  }

  async function cancel() {
    try {
      await api(`/api/v1/jobs/${activeId}/cancel`, { method: "POST" });
    } catch {
      toast.error("Could not cancel the simulation");
    }
  }

  // The options differ from the params of the run whose results are on screen.
  const last = data?.params;
  const configChanged =
    ready &&
    last != null &&
    (Object.keys(DEFAULTS) as (keyof RunConfig)[]).some((k) => form[k] !== last[k]);

  const fieldsOff = running || locked || !cfgQuery.data;
  const failure = !running && gate.job?.status === "failed" ? gate.job.error : null;

  return (
    <PanelBody>
      <PanelToolbar
        actions={
          <>
            {configChanged && !running && (
              <Badge
                variant="outline"
                className="border-amber-500/60 text-amber-700 dark:text-amber-400"
                title="The options differ from the run shown – Re-run to apply them"
              >
                Re-run to apply
              </Badge>
            )}
            <Button onClick={() => void run()} busy={running} disabled={!running && (gate.checking || !cfgQuery.data)}>
              {running ? (
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
              ) : (
                <Play className="h-4 w-4" aria-hidden />
              )}
              {running ? "Running…" : ready ? "Re-run" : "Run simulation"}
            </Button>
          </>
        }
      >
        <NumberField
          label="Simulated logs"
          hint="1 to 10 repetitions of the same model. More give a steadier score."
          min={1}
          max={10}
          step={1}
          value={form.num_simulations}
          onCommit={(v) => set({ num_simulations: Math.round(v) })}
          disabled={fieldsOff}
        />
        <SwitchField
          label="Determine configuration automatically"
          hint="Picks handover type and delays by trial runs. Most accurate, much slower."
          checked={form.determine_automatically}
          onChange={(v) => set({ determine_automatically: v })}
          disabled={fieldsOff}
        />
        <SwitchField
          label="Central orchestration"
          hint="Assigns work centrally instead of autonomous handovers."
          checked={form.central_orchestration}
          onChange={(v) => set({ central_orchestration: v })}
          disabled={fieldsOff || form.determine_automatically}
        />
        <SwitchField
          label="Discover extraneous delays"
          hint="Models waiting time that resource availability does not explain. Slower."
          checked={form.extr_delays}
          onChange={(v) => set({ extr_delays: v })}
          disabled={fieldsOff || form.determine_automatically}
        />
      </PanelToolbar>

      {locked && <PanelNotice>An administrator set these values.</PanelNotice>}
      {cfgQuery.isError && !cfgQuery.data && (
        <PanelError
          error={cfgQuery.error}
          what="the run options"
          onRetry={() => void cfgQuery.refetch()}
        />
      )}
      {running && (
        <PanelSection
          title="Simulation running"
          description="Learning the agents and simulating can take several minutes. You can leave this page."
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
          <p className="font-medium">The last simulation failed.</p>
          {/* The reason can carry the end of the simulator's output. */}
          <p className="max-h-40 overflow-y-auto whitespace-pre-wrap text-xs">{plainReason(failure)}</p>
        </PanelNotice>
      )}

      {results.isLoading ? (
        <PanelLoading />
      ) : results.isError && !results.data ? (
        <PanelError
          error={results.error}
          what="the simulation result"
          onRetry={() => void results.refetch()}
        />
      ) : ready && data ? (
        <Results logId={logId} data={data} />
      ) : running ? null : results.isFetching ? (
        // A run just finished and its result is on the way: no flash of the empty state.
        <PanelLoading />
      ) : (
        <EmptyState
          icon={Bot}
          title="No simulation yet"
          description="AgentSimulator learns agent behaviour, working calendars and handovers from this log, then generates synthetic runs and scores how closely they match the real process. This can take several minutes."
          className="py-10"
        />
      )}
    </PanelBody>
  );
}
