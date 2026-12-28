"use client";

import { lazy, Suspense, useMemo, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";

import { cn } from "@/lib/cn";
import { formatNumber } from "@/lib/format";
import { PanelBody, PanelError, PanelNotice } from "@/components/module-panel";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { CANVAS_HEIGHT } from "@/components/visualizations/canvases/shared/canvas-controls";
import { CanvasMessage } from "@/components/visualizations/canvases/shared/canvas-shell";
import { CanvasComputingState } from "@/components/visualizations/canvases/shared/canvas-skeleton";

import {
  DEFAULT_BPMN_DECOR,
  HEAT_BUCKETS,
  buildFrequencyMaps,
  heatColor,
  type BpmnDecor,
} from "./bpmn-frequency";
import { BpmnCanvasSettings } from "./bpmn-canvas-controls";
import { DfgCanvas } from "./canvases/DfgCanvas";
import { HeuristicsNetCanvas } from "./canvases/HeuristicsNetCanvas";
import { PetriNetCanvas } from "./canvases/PetriNetCanvas";
import { PetriCanvasSettings, type PetriAlgo } from "./petri-canvas-controls";
import { PrefixTreeCanvas } from "./canvases/PrefixTreeCanvas";
import { ProcessTreeCanvas } from "./canvases/ProcessTreeCanvas";
import { ProcessTreeCanvasSettings, type TreeAlgo } from "./process-tree-canvas-controls";
import { DfgDetailsPanel } from "./dfg-details-panel";
import { HeuristicsCanvasSettings } from "./heuristics-canvas-controls";
import { DiscoverySettingsProvider, useMiningThresholds } from "./discovery-settings-context";

import {
  downloadBpmn,
  useDiscoveryBpmn,
  useDiscoveryDfg,
  useDiscoveryHeuristicsNet,
  useDiscoveryPetriAlpha,
  useDiscoveryPetriAlphaPlus,
  useDiscoveryPetriIlp,
  useDiscoveryPetriImf,
  useDiscoveryPetriInductive,
  useDiscoveryPrefixTree,
  useDiscoveryProcessTree,
  useDiscoveryProcessTreeImf,
  type BpmnAlgo,
  type HeuristicsThresholds,
} from "./queries";

// bpmn-js is most of this panel; it is only downloaded once there is a diagram to draw.
const BpmnCanvas = lazy(() => import("./canvases/BpmnCanvas"));

const VIEWS = [
  { value: "dfg", label: "DFG", Tab: DfgTab },
  { value: "petri", label: "Petri Net", Tab: PetriTab },
  { value: "tree", label: "Process Tree", Tab: ProcessTreeTab },
  { value: "prefix-tree", label: "Prefix Tree", Tab: PrefixTreeTab },
  { value: "heuristics", label: "Heuristics Net", Tab: HeuristicsTab },
  { value: "bpmn", label: "BPMN", Tab: BpmnTab },
];

export function DiscoveryPanel({ logId, moduleId }: { logId: string; moduleId: string }) {
  return (
    <DiscoverySettingsProvider logId={logId} moduleId={moduleId}>
      <PanelBody>
        <Tabs defaultValue="dfg" className="min-w-0 gap-3">
          {/* Six tabs are wider than a phone: the list scrolls, not the page. */}
          <div className="max-w-full overflow-x-auto">
            <TabsList aria-label="Discovery visualisations">
              {VIEWS.map((v) => (
                <TabsTrigger key={v.value} value={v.value}>
                  {v.label}
                </TabsTrigger>
              ))}
            </TabsList>
          </div>
          {VIEWS.map(({ value, Tab }) => (
            <TabsContent key={value} value={value} className="min-w-0">
              <Tab logId={logId} />
            </TabsContent>
          ))}
        </Tabs>
      </PanelBody>
    </DiscoverySettingsProvider>
  );
}

interface MiningError {
  error: unknown;
  isFetching: boolean;
  refetch: () => unknown;
}

/**
 * A view that could not be mined. Its settings stay on the canvas: after a refused miner,
 * choosing another one there is the way back.
 */
function MiningFailed({
  query,
  what,
  settings,
}: {
  query: MiningError;
  what: string;
  settings?: ReactNode;
}) {
  return (
    <CanvasMessage settings={settings} busy={query.isFetching}>
      <PanelError error={query.error} what={what} onRetry={() => void query.refetch()} />
    </CanvasMessage>
  );
}

/**
 * Keeps the last non-undefined query result so a canvas stays mounted – and the
 * settings popover the user is interacting with stays open – while the next
 * model is mined. `busy` on the canvas reports the in-flight fetch.
 */
function useSticky<T>(value: T | undefined): T | undefined {
  const ref = useRef<T | undefined>(undefined);
  if (value !== undefined) ref.current = value;
  return ref.current;
}

// --------------------------------------------------------------------------
// Tabs
//
// A tab is just its canvas: every control lives in the canvas control
// cluster's settings popover (`canvas-toolbar.tsx`), so it is reachable in
// fullscreen and the graph runs full-bleed. Never add a filter bar above a
// canvas.
// --------------------------------------------------------------------------

function DfgTab({ logId }: { logId: string }) {
  const q = useDiscoveryDfg(logId);
  const [selected, setSelected] = useState<{ kind: "node" | "edge"; id: string } | null>(null);

  const { data } = q;
  if (q.isError && !q.data) return <MiningFailed query={q} what="the process map" />;
  if (!data) return <CanvasComputingState title="Mining the directly-follows graph" />;

  return (
    <DfgCanvas
      data={data}
      selectedNodeId={selected?.kind === "node" ? selected.id : null}
      selectedEdgeId={selected?.kind === "edge" ? selected.id : null}
      onSelect={setSelected}
      overlay={
        selected ? (
          <DfgDetailsPanel
            data={data}
            selectedNodeId={selected.kind === "node" ? selected.id : null}
            selectedEdgeId={selected.kind === "edge" ? selected.id : null}
            onClose={() => setSelected(null)}
          />
        ) : null
      }
    />
  );
}

function PetriTab({ logId }: { logId: string }) {
  const [algo, setAlgo] = useState<PetriAlgo>("inductive");
  const { thresholds, set: setThresholds, editable, hint } = useMiningThresholds();
  const noiseThreshold = thresholds?.noiseThreshold ?? null;

  // Asking is what mines a model, so only the selected one is asked for.
  const alpha = useDiscoveryPetriAlpha(logId, algo === "alpha");
  const alphaPlus = useDiscoveryPetriAlphaPlus(logId, algo === "alpha-plus");
  const inductive = useDiscoveryPetriInductive(logId, algo === "inductive");
  const imf = useDiscoveryPetriImf(logId, noiseThreshold, algo === "imf");
  const ilp = useDiscoveryPetriIlp(logId, algo === "ilp");

  const q = algo === "alpha" ? alpha
    : algo === "alpha-plus" ? alphaPlus
    : algo === "imf" ? imf
    : algo === "ilp" ? ilp
    : inductive;
  const shown = useSticky(q.data);

  const settings = (
    <PetriCanvasSettings
      algo={algo}
      onAlgoChange={setAlgo}
      noiseThreshold={noiseThreshold}
      noiseEditable={editable}
      noiseHint={hint}
      onNoiseThresholdChange={(v) => setThresholds({ noiseThreshold: v })}
    />
  );

  if (q.isError && !q.data) return <MiningFailed query={q} what="the Petri net" settings={settings} />;
  if (!shown) return <CanvasComputingState title="Mining the Petri net" />;

  return (
    <PetriNetCanvas data={shown} settings={settings} busy={q.isFetching} />
  );
}

function ProcessTreeTab({ logId }: { logId: string }) {
  const [algo, setAlgo] = useState<TreeAlgo>("inductive");
  const { thresholds, set: setThresholds, editable, hint } = useMiningThresholds();
  const noiseThreshold = thresholds?.noiseThreshold ?? null;

  const inductive = useDiscoveryProcessTree(logId, algo === "inductive");
  const imf = useDiscoveryProcessTreeImf(logId, noiseThreshold, algo === "imf");

  const q = algo === "imf" ? imf : inductive;
  const shown = useSticky(q.data);

  const settings = (
    <ProcessTreeCanvasSettings
      algo={algo}
      onAlgoChange={setAlgo}
      noiseThreshold={noiseThreshold}
      noiseEditable={editable}
      noiseHint={hint}
      onNoiseThresholdChange={(v) => setThresholds({ noiseThreshold: v })}
    />
  );

  if (q.isError && !q.data) return <MiningFailed query={q} what="the process tree" settings={settings} />;
  if (!shown) return <CanvasComputingState title="Mining the process tree" />;

  return (
    <ProcessTreeCanvas data={shown} settings={settings} busy={q.isFetching} />
  );
}

function PrefixTreeTab({ logId }: { logId: string }) {
  const q = useDiscoveryPrefixTree(logId);

  const { data } = q;
  if (q.isError && !q.data) return <MiningFailed query={q} what="the prefix tree" />;
  if (!data) return <CanvasComputingState title="Building the prefix tree" />;

  return (
    <div className="space-y-3">
      <PrefixTreeCanvas data={data} />
      {data.nodes.length < data.total && (
        <PanelNotice>
          The {formatNumber(data.nodes.length)} most frequent of {formatNumber(data.total)} nodes are
          shown. Filter the log to see rarer beginnings.
        </PanelNotice>
      )}
    </div>
  );
}

function HeuristicsTab({ logId }: { logId: string }) {
  // Dataset-scoped module config (see `useMiningThresholds`). Sent as query
  // params so a commit changes the query key and refetches just this net.
  const { thresholds } = useMiningThresholds();
  const queryThresholds: HeuristicsThresholds = thresholds
    ? {
        dependency_threshold: thresholds.dependencyThreshold,
        and_threshold: thresholds.andThreshold,
        loop_two_threshold: thresholds.loopTwoThreshold,
      }
    : {};

  const q = useDiscoveryHeuristicsNet(logId, queryThresholds, thresholds !== null);
  const shown = useSticky(q.data);

  if (q.isError && !q.data) return <MiningFailed query={q} what="the heuristics net" settings={<HeuristicsCanvasSettings />} />;
  if (!shown) return <CanvasComputingState title="Mining the heuristics net" />;

  return (
    <HeuristicsNetCanvas data={shown} busy={q.isFetching} />
  );
}

function BpmnTab({ logId }: { logId: string }) {
  // A single "frequency filter" drives the structural pruning: 0 keeps every
  // activity (plain Inductive Miner); raising it re-mines with the Infrequent
  // variant at that noise threshold, dropping the least-used behaviour.
  const [freqFilter, setFreqFilter] = useState(0);
  const algo: BpmnAlgo = freqFilter > 0 ? "imf" : "inductive";

  const q = useDiscoveryBpmn(logId, algo, freqFilter);
  const shown = useSticky(q.data);

  // Activity / connection frequencies for the visual overlay come from the DFG
  // endpoint and are matched to BPMN tasks by name.
  const dfgQuery = useDiscoveryDfg(logId);
  const freq = useMemo(() => buildFrequencyMaps(dfgQuery.data), [dfgQuery.data]);

  const [decor, setDecor] = useState<BpmnDecor>(DEFAULT_BPMN_DECOR);
  const [search, setSearch] = useState<{ q: string; nonce: number }>({ q: "", nonce: 0 });

  const settings = (
    <BpmnCanvasSettings
      freqFilter={freqFilter}
      onFreqFilterChange={setFreqFilter}
      decor={decor}
      onDecorChange={(patch) => setDecor((d) => ({ ...d, ...patch }))}
      onSearch={(query) => setSearch((s) => ({ q: query, nonce: s.nonce + 1 }))}
      onDownload={() => {
        void downloadBpmn(logId).catch((err) =>
          toast.error(`Download failed: ${(err as Error).message}`),
        );
      }}
      downloadDisabled={!shown}
    />
  );

  if (q.isError && !q.data) return <MiningFailed query={q} what="the BPMN model" settings={settings} />;
  if (!shown)
    return (
      <CanvasComputingState
        title="Mining the BPMN model"
        description="This diagram is derived from your events with the Inductive Miner — there is no model to upload here. The first run on a large log can take a minute; the result is cached afterwards."
      />
    );

  return (
    <div className="space-y-3">
      <div className={cn(CANVAS_HEIGHT, "relative w-full overflow-hidden rounded-xl border bg-card")}>
        {/* No `key` on the canvas: it re-imports new XML in place, so a re-mine
            keeps the viewer – and this settings popover – mounted. */}
        <Suspense fallback={<Skeleton className="h-full w-full" />}>
          <BpmnCanvas
            xml={shown.xml}
            freq={freq}
            decor={decor}
            searchQuery={search.q}
            searchNonce={search.nonce}
            onSearchResult={(found) => {
              if (!found) toast.error(`No activity matching “${search.q}”`);
            }}
            settings={settings}
            // The BPMN model is derived, not dragged – so "reset" here is this
            // view's own state: the structural filter back to the unpruned
            // Inductive Miner and the overlay back to its defaults. The canvas
            // re-frames on top. (The search highlight expires on its own.)
            onReset={() => {
              setFreqFilter(0);
              setDecor(DEFAULT_BPMN_DECOR);
            }}
            busy={q.isFetching}
          />
        </Suspense>
        {decor.heatmap && freq.maxActivity > 0 && <HeatLegend maxActivity={freq.maxActivity} />}
      </div>
      {/* Plain text, not a link: `next/link` isn't a runtime external, and users
          kept reading this read-only mined diagram as a slot for their own
          model. Naming the module that *does* take an upload is enough. */}
      <p className="text-xs text-muted-foreground">
        Have your own reference model? Upload it in the Conformance module to compare it against
        what actually happened.
      </p>
    </div>
  );
}

function HeatLegend({ maxActivity }: { maxActivity: number }) {
  const gradient = Array.from({ length: HEAT_BUCKETS }, (_, i) =>
    heatColor((i + 1) / HEAT_BUCKETS).fill,
  ).join(", ");
  return (
    // On a phone the toolbar takes the whole first row.
    <div className="absolute left-3 top-14 z-10 flex items-center gap-2 rounded-md border bg-card/90 whitespace-nowrap sm:top-3 px-2.5 py-1.5 text-[11px] shadow-sm backdrop-blur">
      <span className="text-muted-foreground">Less</span>
      <div
        className="h-2.5 w-14 rounded-sm border sm:w-24"
        style={{ background: `linear-gradient(to right, ${gradient})` }}
      />
      <span className="text-muted-foreground">More used</span>
      <span className="ml-1 tabular-nums text-muted-foreground">· max {maxActivity.toLocaleString()}</span>
    </div>
  );
}
