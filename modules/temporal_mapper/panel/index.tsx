"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Network } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import {
  NumberField,
  PanelBody,
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelSection,
  PanelToolbar,
  SelectField,
  SwitchField,
} from "@/components/module-panel";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import { formatNumber } from "@/lib/format";

import DistanceHeatmap from "./DistanceHeatmap";
import { type Palette, timeColor } from "./palette";
import { StateDetails } from "./StateDetails";
import { StateMap } from "./StateMap";

export interface StateNode {
  id: string;
  size: number;
  time: number;
  members: string[];
  patterns: { name: string; count: number }[];
}

export interface Result {
  nodes: StateNode[];
  edges: { source: string; target: string }[];
  periods: string[];
  n_features: number;
  n_gaps: number;
  dropped_events: number;
  pca: { components: number; retained_variance_percent: number; note: string | null } | null;
}

/** The parameters that decide what is computed: dataset settings of this log. */
interface Settings {
  time_unit: string;
  similarity_threshold: number;
  method: string;
  temporal_edges: string;
  loop_size: number;
  pca_enabled: boolean;
  pca_variance: number;
}

interface DatasetConfig {
  config: Partial<Settings>;
  editable: boolean;
  locked: boolean;
}

const DEFAULTS: Settings = {
  time_unit: "day",
  similarity_threshold: 0.85,
  method: "hclust",
  temporal_edges: "consecutive",
  loop_size: 2,
  pca_enabled: false,
  pca_variance: 95,
};

const TIME_UNITS = [
  { value: "day", label: "Day" },
  { value: "week", label: "Week" },
  { value: "month", label: "Month" },
  { value: "year", label: "Year" },
];
const METHODS = [
  { value: "hclust", label: "Average linkage" },
  { value: "heuristic", label: "Pairwise threshold" },
];
const TEMPORAL_EDGES = [
  { value: "consecutive", label: "Bridge gaps" },
  { value: "adjacent", label: "Adjacent only" },
];

export default function TemporalMapperPanel({ logId }: { logId: string; moduleId: string }) {
  const qc = useQueryClient();
  const configUrl = `/api/v1/modules/temporal_mapper/datasets/${logId}/config`;
  const configKey = ["modules", "temporal_mapper", "datasets", logId, "config"];
  const saved = useQuery({ queryKey: configKey, queryFn: () => api<DatasetConfig>(configUrl) });
  const locked = !!saved.data?.locked;
  const canSave = !!saved.data?.editable && !locked;

  const [settings, setSettings] = useState(DEFAULTS);
  const seeded = useRef(false);
  useEffect(() => {
    // Locked values always win over what was typed: they are what the map is computed with.
    if (!saved.data || (seeded.current && !saved.data.locked)) return;
    seeded.current = !saved.data.locked; // after a lock, the log's own values come back
    setSettings({ ...DEFAULTS, ...saved.data.config });
  }, [saved.data]);

  const [result, setResult] = useState<Result | null>(null);
  const [selected, setSelected] = useState<StateNode | null>(null);
  const [showDistances, setShowDistances] = useState(false);
  const [palette, setPalette] = useState<Palette>("original");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const color = useCallback((fraction: number) => timeColor(palette, fraction), [palette]);

  const change = (patch: Partial<Settings>) => {
    setSettings((s) => ({ ...s, ...patch }));
    setShowDistances(false);
    setSelected(null);
  };

  async function run() {
    setShowDistances(false);
    setSelected(null);
    setError(null);
    setBusy(true);
    try {
      const { pca_variance, ...rest } = settings;
      const values = settings.pca_enabled ? settings : rest;
      const params = new URLSearchParams({ log_id: logId });
      // Locked: send no values, so the route computes with the administrator's.
      if (!locked) {
        for (const [key, value] of Object.entries(values)) params.set(key, String(value));
      }
      const data = await api<Result>(`/api/v1/modules/temporal_mapper/graph?${params}`);
      setResult(data);
      setSelected(data.nodes[0] ?? null);
      if (canSave) {
        api<DatasetConfig>(configUrl, { method: "PUT", json: { overrides: values } })
          .then((next) => qc.setQueryData(configKey, next))
          .catch((e: unknown) =>
            toast.error(
              `Could not save the settings for this log: ${e instanceof Error ? e.message : String(e)}`,
            ),
          );
      }
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  if (saved.isLoading) return <PanelLoading toolbar />;
  const disabled = busy || locked;

  return (
    <PanelBody>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (!busy) void run();
        }}
      >
        <PanelToolbar
          actions={
            <Button type="submit" disabled={busy}>
              {busy ? "Building…" : "Build map"}
            </Button>
          }
        >
          <SelectField
            label="Time unit"
            value={settings.time_unit}
            options={TIME_UNITS}
            onChange={(time_unit) => change({ time_unit })}
            disabled={disabled}
            className="w-28"
          />
          <NumberField
            label="Similarity"
            value={settings.similarity_threshold}
            min={0}
            max={1}
            step={0.01}
            onCommit={(similarity_threshold) => change({ similarity_threshold })}
            disabled={disabled}
          />
          <SelectField
            label="Clustering"
            value={settings.method}
            options={METHODS}
            onChange={(method) => change({ method })}
            disabled={disabled}
          />
          <SelectField
            label="Temporal links across gaps"
            hint={`A gap is a ${settings.time_unit} with no recorded patterns.`}
            value={settings.temporal_edges}
            options={TEMPORAL_EDGES}
            onChange={(temporal_edges) => change({ temporal_edges })}
            disabled={disabled}
          />
          <NumberField
            label="Loop size"
            value={settings.loop_size}
            min={1}
            max={20}
            step={1}
            onCommit={(value) => change({ loop_size: Math.round(value) })}
            disabled={disabled}
            className="w-24"
          />
          <SwitchField
            label="Enable PCA"
            checked={settings.pca_enabled}
            onChange={(pca_enabled) => change({ pca_enabled })}
            disabled={disabled}
          />
          {settings.pca_enabled && (
            <NumberField
              label="Retained variance (%)"
              value={settings.pca_variance}
              min={0}
              max={100}
              step={0.1}
              onCommit={(pca_variance) => change({ pca_variance })}
              disabled={disabled}
            />
          )}
        </PanelToolbar>
      </form>

      {locked && <PanelNotice>An administrator set these values.</PanelNotice>}
      {saved.isError && !saved.data && (
        <PanelNotice tone="warning">
          The saved settings of this log could not be loaded. The defaults are shown.
        </PanelNotice>
      )}
      {error !== null && (
        <PanelError error={error} what="the map" onRetry={() => void run()} />
      )}

      {!result ? (
        busy ? (
          <PanelLoading className="h-[34rem]" />
        ) : (
          error === null && (
            <EmptyState
              icon={Network}
              title="No map yet"
              description={`Choose the parameters and press Build map.${canSave ? " They are saved for this event log." : ""}`}
            />
          )
        )
      ) : (
        <>
          {result.dropped_events > 0 && (
            <PanelNotice tone="warning">
              Excluded {formatNumber(result.dropped_events)} invalid events.
            </PanelNotice>
          )}
          <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <PanelSection
              title="State map"
              description={
                <>
                  {formatNumber(result.nodes.length)} states · {formatNumber(result.edges.length)} arrows ·{" "}
                  {formatNumber(result.periods.length)} occupied periods · {formatNumber(result.n_features)}{" "}
                  features · {formatNumber(result.n_gaps)} calendar gaps
                  {result.pca && (
                    <>
                      <br />
                      PCA: {result.pca.components} components ·{" "}
                      {result.pca.retained_variance_percent.toFixed(2)}% variance retained
                      {result.pca.note && ` · ${result.pca.note}`}
                    </>
                  )}
                </>
              }
            >
              <StateMap
                result={result}
                busy={busy}
                selectedId={selected?.id ?? null}
                onSelect={setSelected}
                palette={palette}
                onPalette={setPalette}
              />
            </PanelSection>
            <StateDetails logId={logId} state={selected} />
          </div>
          <PanelSection
            title="Time-to-time distances"
            description="How many arrows lie between the states of any two periods."
            actions={
              <Button
                variant="outline"
                size="sm"
                aria-expanded={showDistances}
                onClick={() => setShowDistances(!showDistances)}
              >
                {showDistances ? "Hide distance heatmap" : "Generate distance heatmap"}
              </Button>
            }
          >
            {showDistances && (
              <DistanceHeatmap
                ids={result.periods}
                nodes={result.nodes}
                edges={result.edges}
                timeColor={color}
              />
            )}
          </PanelSection>
        </>
      )}
    </PanelBody>
  );
}
