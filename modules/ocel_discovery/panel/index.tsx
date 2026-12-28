"use client";

import { useRef, useState, type ReactNode } from "react";
import { CircleSlash } from "lucide-react";

import { formatNumber } from "@/lib/format";
import { KpiGrid, KpiTile } from "@/components/dashboards/kit";
import { EmptyState } from "@/components/empty-state";
import {
  PanelBody,
  PanelError,
  PanelLoading,
  PanelSection,
  PanelToolbar,
  SelectField,
} from "@/components/module-panel";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  CanvasSettings,
  CanvasSettingsSelect,
} from "@/components/visualizations/canvases/shared/canvas-toolbar";
import { CanvasMessage } from "@/components/visualizations/canvases/shared/canvas-shell";
import { CanvasComputingState } from "@/components/visualizations/canvases/shared/canvas-skeleton";

import { ObjectGraphCanvas } from "./canvases/ObjectGraphCanvas";
import { OcdfgCanvas } from "./canvases/OcdfgCanvas";
import { OcpnCanvas } from "./canvases/OcpnCanvas";
import { CappedList } from "./CappedList";
import { MatrixHeatmap, type MatrixMetric } from "./MatrixHeatmap";
import { ObjectsSummary } from "./ObjectsSummary";
import {
  useActivityObjectTypes,
  useObjectsGraph,
  useObjectsSummary,
  useOcdfg,
  useOcelSummary,
  useOcpn,
  OBJECT_GRAPH_LABELS,
  type ObjectGraphType,
  type OcdfgData,
} from "./queries";

const VIEWS = [
  { value: "overview", label: "Overview", Tab: OverviewTab },
  { value: "ocdfg", label: "OC-DFG", Tab: OcdfgTab },
  { value: "ocpn", label: "OC Petri net", Tab: OcpnTab },
  { value: "object-graph", label: "Object graph", Tab: ObjectGraphTab },
  { value: "matrix", label: "Activity / type", Tab: MatrixTab },
  { value: "objects", label: "Objects", Tab: ObjectsTab },
];

const GRAPH_TYPES = (Object.keys(OBJECT_GRAPH_LABELS) as ObjectGraphType[]).map((g) => ({
  value: g,
  label: OBJECT_GRAPH_LABELS[g],
}));

const METRICS: { value: MatrixMetric; label: string }[] = [
  { value: "events", label: "Events" },
  { value: "objects", label: "Objects" },
];

export function OcelDiscoveryPanel({ logId }: { logId: string; moduleId: string }) {
  return (
    <PanelBody>
      <Tabs defaultValue="overview" className="min-w-0 gap-3">
        {/* Six tabs are wider than a phone: the list scrolls, not the page. */}
        <div className="max-w-full overflow-x-auto">
          <TabsList aria-label="Object-centric discovery views">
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
  );
}

/** Says in the canvas why there is no graph; the settings stay in reach. */
function NoGraph({ title, settings, busy }: { title: string; settings?: ReactNode; busy?: boolean }) {
  return (
    <CanvasMessage settings={settings} busy={busy}>
      <EmptyState icon={CircleSlash} title={title} />
    </CanvasMessage>
  );
}

/** Keeps the last non-undefined result so a canvas – and the settings popover
 *  inside it – stays mounted while the next relation is computed. */
function useSticky<T>(value: T | undefined): T | undefined {
  const ref = useRef<T | undefined>(undefined);
  if (value !== undefined) ref.current = value;
  return ref.current;
}

function OverviewTab({ logId }: { logId: string }) {
  const summary = useOcelSummary(logId);

  if (summary.isError && !summary.data)
    return (
      <PanelError error={summary.error} what="the overview" onRetry={() => void summary.refetch()} />
    );
  if (!summary.data) return <PanelLoading />;

  const s = summary.data;
  return (
    <PanelBody>
      <PanelSection contentClassName="space-y-4">
        <KpiGrid>
          <KpiTile label="Object types" value={formatNumber(s.object_types.length)} />
          <KpiTile label="Objects" value={formatNumber(s.objects_count)} />
          <KpiTile label="Events" value={formatNumber(s.events_count)} />
          <KpiTile label="Activities" value={formatNumber(s.activities_count)} />
        </KpiGrid>
        <div className="flex flex-wrap gap-1.5">
          {s.object_types.map((o) => (
            <Badge key={o.type} variant="secondary" className="max-w-full gap-1.5">
              <span className="truncate" title={o.type}>
                {o.type}
              </span>
              <span className="tabular-nums text-muted-foreground">{formatNumber(o.count)}</span>
            </Badge>
          ))}
        </div>
      </PanelSection>
      <DirectlyFollows logId={logId} />
    </PanelBody>
  );
}

function DirectlyFollows({ logId }: { logId: string }) {
  const q = useOcdfg(logId);
  const [ot, setOt] = useState<string | null>(null);

  if (q.isError && !q.data)
    return (
      <PanelError
        error={q.error}
        what="the directly-follows relation"
        onRetry={() => void q.refetch()}
      />
    );
  if (!q.data) return <PanelLoading />;

  const type = ot ?? q.data.object_types[0];
  if (type === undefined) return null;
  const ofType = <T extends { object_type: string }>(rows: T[]) =>
    rows.filter((r) => r.object_type === type);
  const activities = (rows: OcdfgData["start_activities"]) =>
    ofType(rows).map((a) => ({ key: a.activity, label: a.activity, count: a.count }));

  return (
    <PanelSection
      title="Directly-follows"
      description="How many different objects of the type take each step, start there or end there."
      contentClassName="space-y-4"
    >
      <SelectField
        label="Object type"
        value={type}
        onChange={setOt}
        options={q.data.object_types.map((t) => ({ value: t, label: t }))}
        className="w-56"
      />
      {/* One list per object type: another type starts with a short list again. */}
      <div key={type} className="grid grid-cols-1 items-start gap-4 lg:grid-cols-2">
        <CountList
          title="Steps"
          empty="No directly-follows edges for this object type."
          rows={ofType(q.data.edges).map((e) => ({
            key: `${e.source}→${e.target}`,
            label: `${e.source} → ${e.target}`,
            count: e.count,
          }))}
        />
        <div className="min-w-0 space-y-4">
          <CountList title="Start activities" rows={activities(q.data.start_activities)} />
          <CountList title="End activities" rows={activities(q.data.end_activities)} />
        </div>
      </div>
    </PanelSection>
  );
}

function CountList({
  title,
  rows,
  empty = "None.",
}: {
  title: string;
  rows: { key: string; label: string; count: number }[];
  empty?: string;
}) {
  return (
    <div className="min-w-0">
      <h3 className="mb-1.5 text-xs font-medium text-muted-foreground">{title}</h3>
      {rows.length === 0 ? (
        <p className="text-xs text-muted-foreground">{empty}</p>
      ) : (
        <CappedList rows={rows}>
          {(shown) => (
            <ul className="space-y-1">
              {shown.map((r) => (
                <li
                  key={r.key}
                  className="flex items-center justify-between gap-2 rounded-md border border-border/60 bg-muted/20 px-2.5 py-1.5 text-xs"
                >
                  <span className="truncate" title={r.label}>
                    {r.label}
                  </span>
                  <span className="shrink-0 tabular-nums text-muted-foreground">
                    {formatNumber(r.count)}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </CappedList>
      )}
    </div>
  );
}

// No controls above a canvas: they live in its settings popover (`canvas-toolbar.tsx`).

function OcdfgTab({ logId }: { logId: string }) {
  const q = useOcdfg(logId);

  if (q.isError && !q.data)
    return <PanelError error={q.error} what="the OC-DFG" onRetry={() => void q.refetch()} />;
  if (!q.data) return <CanvasComputingState title="Mining the OC-DFG" />;
  if (q.data.object_types.length === 0) return <NoGraph title="This log has no object types" />;
  return <OcdfgCanvas data={q.data} />;
}

function OcpnTab({ logId }: { logId: string }) {
  const q = useOcpn(logId);

  if (q.isError && !q.data)
    return <PanelError error={q.error} what="the OC Petri net" onRetry={() => void q.refetch()} />;
  if (!q.data) return <CanvasComputingState title="Mining the OC Petri net" />;
  if (q.data.object_types.length === 0) return <NoGraph title="This log has no object types" />;
  return <OcpnCanvas data={q.data} />;
}

function ObjectGraphTab({ logId }: { logId: string }) {
  const [graphType, setGraphType] = useState<ObjectGraphType>("object_interaction");
  const q = useObjectsGraph(logId, graphType);
  // The previous graph stays on screen while the next relation is computed, so the settings
  // popover the user just switched in stays open.
  const shown = useSticky(q.data);
  const settings = (
    <CanvasSettings>
      <CanvasSettingsSelect
        label="Relation"
        value={graphType}
        onChange={setGraphType}
        options={GRAPH_TYPES}
      />
    </CanvasSettings>
  );

  if (q.isError && !q.data)
    return (
      <CanvasMessage settings={settings} busy={q.isFetching}>
        <PanelError error={q.error} what="the object graph" onRetry={() => void q.refetch()} />
      </CanvasMessage>
    );
  if (!shown) return <CanvasComputingState title="Computing the object graph" />;
  if (shown.object_types.length === 0) return <NoGraph title="This log has no object types" />;
  if (shown.edges.length === 0)
    return (
      <NoGraph
        title="No relations of this kind between object types."
        settings={settings}
        busy={q.isFetching}
      />
    );
  return <ObjectGraphCanvas data={shown} settings={settings} busy={q.isFetching} />;
}

function MatrixTab({ logId }: { logId: string }) {
  const q = useActivityObjectTypes(logId);
  const [metric, setMetric] = useState<MatrixMetric>("events");

  if (q.isError && !q.data)
    return (
      <PanelError error={q.error} what="the activity matrix" onRetry={() => void q.refetch()} />
    );
  if (!q.data) return <PanelLoading toolbar />;

  return (
    <PanelBody>
      <PanelToolbar>
        <SelectField label="Count" value={metric} onChange={setMetric} options={METRICS} />
      </PanelToolbar>
      <PanelSection
        title="Activities and object types"
        description="How often each activity touches each object type."
      >
        <MatrixHeatmap data={q.data} metric={metric} />
      </PanelSection>
    </PanelBody>
  );
}

function ObjectsTab({ logId }: { logId: string }) {
  const q = useObjectsSummary(logId);

  if (q.isError && !q.data)
    return (
      <PanelError error={q.error} what="the object summary" onRetry={() => void q.refetch()} />
    );
  if (!q.data) return <PanelLoading />;
  return <ObjectsSummary data={q.data} />;
}
