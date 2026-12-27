"use client";

import { createContext, useContext, useMemo, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api } from "@/lib/api";
import { useCardScope } from "@/lib/dashboards/card-scope";
import {
  panelScope,
  selectDfg,
  selectHeuristics,
  selectNodePositions,
  selectPetri,
  selectProcessTree,
  useVizSettings,
  type DfgRenderSettings,
  type GeneralSettings,
  type HeuristicsRenderSettings,
  type NodePositions,
  type PetriRenderSettings,
  type ProcessTreeRenderSettings,
  type VizKey,
} from "@/lib/stores/visualization-settings";

interface DiscoverySettingsContextValue {
  logId: string;
  moduleId: string;
  /** Which settings bucket these views read and write — see `useCardScope`. */
  scope: string;
}

const DiscoverySettingsContext = createContext<DiscoverySettingsContextValue | null>(null);

export function DiscoverySettingsProvider({
  logId,
  moduleId,
  scope,
  children,
}: {
  logId: string;
  moduleId: string;
  /** Override the settings bucket. Rarely needed: on a dashboard the card
   * supplies it through context automatically. */
  scope?: string;
  children: ReactNode;
}) {
  // Resolution order: an explicit prop, then the dashboard card this is
  // rendered inside (if any), then the module's panel scope.
  //
  // This is what lets a card differ from the panel. `ProcessMap` mounts this
  // provider exactly as the panel does, and used to therefore share the
  // panel's settings with no way to change them from the card; now the card
  // context silently redirects it to its own bucket. The panel passes no
  // `scope` and there is no card context there, so it behaves exactly as
  // before.
  const cardScope = useCardScope();
  const value = useMemo(
    () => ({ logId, moduleId, scope: scope ?? cardScope ?? panelScope(moduleId) }),
    [logId, moduleId, scope, cardScope],
  );
  return <DiscoverySettingsContext.Provider value={value}>{children}</DiscoverySettingsContext.Provider>;
}

function useScope(): DiscoverySettingsContextValue {
  const v = useContext(DiscoverySettingsContext);
  if (!v) throw new Error("Missing <DiscoverySettingsProvider>.");
  return v;
}

// -- General settings --------------------------------------------------------

export function useGeneralSettings(): GeneralSettings {
  return useVizSettings((s) => s.general);
}

export function useGeneralSettingsSetter() {
  return useVizSettings((s) => s.setGeneral);
}

export function useResetGeneralSettings() {
  return useVizSettings((s) => s.resetGeneral);
}

// -- Per-viz settings --------------------------------------------------------

export function useDfgSettings(): [DfgRenderSettings, (patch: Partial<DfgRenderSettings>) => void] {
  const { logId, scope } = useScope();
  const settings = useVizSettings((s) => selectDfg(s, logId, scope));
  const set = useVizSettings((s) => s.setDfg);
  return [settings, (patch) => set(logId, scope, patch)];
}

export function usePetriSettings(): [PetriRenderSettings, (patch: Partial<PetriRenderSettings>) => void] {
  const { logId, scope } = useScope();
  const settings = useVizSettings((s) => selectPetri(s, logId, scope));
  const set = useVizSettings((s) => s.setPetri);
  return [settings, (patch) => set(logId, scope, patch)];
}

export function useProcessTreeSettings(): [
  ProcessTreeRenderSettings,
  (patch: Partial<ProcessTreeRenderSettings>) => void,
] {
  const { logId, scope } = useScope();
  const settings = useVizSettings((s) => selectProcessTree(s, logId, scope));
  const set = useVizSettings((s) => s.setProcessTree);
  return [settings, (patch) => set(logId, scope, patch)];
}

export function useHeuristicsRenderSettings(): [
  HeuristicsRenderSettings,
  (patch: Partial<HeuristicsRenderSettings>) => void,
] {
  const { logId, scope } = useScope();
  const settings = useVizSettings((s) => selectHeuristics(s, logId, scope));
  const set = useVizSettings((s) => s.setHeuristics);
  return [settings, (patch) => set(logId, scope, patch)];
}

// -- Node positions (for draggable canvas state) ----------------------------

export function useNodePositions(viz: VizKey): NodePositions {
  const { logId, scope } = useScope();
  return useVizSettings((s) => selectNodePositions(s, logId, scope, viz));
}

export function usePersistNodePositions(viz: VizKey) {
  const { logId, scope } = useScope();
  const setNodePositions = useVizSettings((s) => s.setNodePositions);
  return (patch: NodePositions) => setNodePositions(logId, scope, viz, patch);
}

export function useResetPositions() {
  const { logId, scope } = useScope();
  const reset = useVizSettings((s) => s.resetPositions);
  return (viz?: VizKey) => reset(logId, scope, viz);
}

// -- Mining thresholds (dataset-scoped module config) --------------------
//
// Mining parameters, not render settings: they live on the event log
// (`ui.scope: dataset` in the manifest), so every view of the log - panel,
// dashboard cards, shared boards - mines with the same values. Written only on
// slider commit; the server keeps the discovery cache (the thresholds are part
// of the result cache keys, `ui.invalidates: false`).

interface DatasetConfig {
  config: Record<string, unknown>;
  editable: boolean;
  locked: boolean;
}

export interface MiningThresholds {
  dependencyThreshold: number;
  andThreshold: number;
  loopTwoThreshold: number;
  /** Infrequent Inductive Miner, shared by the Petri net and the process tree. */
  noiseThreshold: number;
}

const THRESHOLD_KEYS: Record<keyof MiningThresholds, string> = {
  dependencyThreshold: "heuristics_dependency_threshold",
  andThreshold: "heuristics_and_threshold",
  loopTwoThreshold: "heuristics_loop_two_threshold",
  noiseThreshold: "imf_noise_threshold",
};

// Mirrors the manifest defaults / `_HEURISTICS_DEFAULTS` in module.py.
const DEFAULT_THRESHOLDS: MiningThresholds = {
  dependencyThreshold: 0.5,
  andThreshold: 0.65,
  loopTwoThreshold: 0.5,
  noiseThreshold: 0.2,
};

export function useMiningThresholds(): {
  /** `null` until the log's settings have loaded - don't mine with guesses. */
  thresholds: MiningThresholds | null;
  set: (patch: Partial<MiningThresholds>) => void;
  /** Only the log owner may change them, and not under an admin lock. */
  editable: boolean;
  /** Says where a change goes, or why there can't be one. */
  hint: string;
} {
  const { logId, moduleId } = useScope();
  // Same endpoint and query key as the host's `useDatasetModuleConfig`
  // (`@/lib/queries` is not a module runtime external, so it can't be imported).
  const url = `/api/v1/modules/${moduleId}/datasets/${logId}/config`;
  const queryKey = ["modules", moduleId, "datasets", logId, "config"];
  const qc = useQueryClient();
  const { data, isError } = useQuery<DatasetConfig>({
    queryKey,
    queryFn: () => api<DatasetConfig>(url),
    enabled: !!logId,
  });
  const update = useMutation({
    // One at a time, so an earlier answer never overwrites a later one.
    scope: { id: url },
    // Only the changed keys: the server keeps the log's other settings.
    mutationFn: (overrides: Record<string, number>) =>
      api<DatasetConfig>(url, { method: "PUT", json: { overrides } }),
    // Only the cache entry: the query keys carry the thresholds, so
    // the model refetches by itself and nothing else needs to.
    onSuccess: (saved) => qc.setQueryData(queryKey, saved),
  });

  const thresholds = useMemo(() => {
    if (!data) return isError ? DEFAULT_THRESHOLDS : null;
    const out = { ...DEFAULT_THRESHOLDS };
    for (const [k, key] of Object.entries(THRESHOLD_KEYS) as [keyof MiningThresholds, string][]) {
      const v = data.config[key];
      if (typeof v === "number") out[k] = v;
    }
    return out;
  }, [data, isError]);

  const editable = !!data?.editable && !data.locked;
  const hint = data?.locked
    ? "Set by an administrator."
    : editable
      ? "Saved for this event log."
      : "Only the log owner can change this.";

  const set = (patch: Partial<MiningThresholds>) => {
    if (!editable) return;
    const overrides: Record<string, number> = {};
    for (const [k, v] of Object.entries(patch) as [keyof MiningThresholds, number][]) {
      overrides[THRESHOLD_KEYS[k]] = v;
    }
    update.mutate(overrides, {
      onError: (e) => toast.error(`Could not save thresholds: ${(e as Error).message}`),
    });
  };

  return { thresholds, set, editable, hint };
}

export function useDiscoveryScope(): DiscoverySettingsContextValue {
  return useScope();
}
