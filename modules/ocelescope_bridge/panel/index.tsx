"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { ArrowRight, Loader2, Puzzle, Trash2, Wrench } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import {
  PanelBody,
  PanelError,
  PanelField,
  PanelLoading,
  PanelNotice,
  PanelProgress,
  PanelSection,
  SelectField,
  usePanelJob,
} from "@/components/module-panel";
import {
  ConfirmButton,
  PluginWorkspace,
  RunButton,
  UploadButton,
  usePluginRuns,
  type PluginOutput,
  type PluginRuns,
} from "@/components/module-panel/plugin-workspace";
import { Button } from "@/components/ui/button";
import { formatNumber, formatRelative } from "@/lib/format";

import {
  BRIDGE_ID,
  useComputed,
  useInstallPlugin,
  useOcelOptions,
  usePlugin,
  usePlugins,
  useRemovePlugin,
  useSetup,
  useStatus,
  type PluginInfo,
  type PluginIO,
  type PluginMethod,
  type RunDetail,
  type RunSummary,
} from "./api";
import { CheckList, ConfigForm, defaultsFor, dependencyFields, missingRequired } from "./config-form";

/** The bridge's page manages the runtime and the plugins; a plugin's page runs it. */
export default function OcelescopeBridgePanel({ logId, moduleId }: { logId: string; moduleId: string }) {
  return moduleId === BRIDGE_ID ? <BridgePage logId={logId} /> : <PluginPage logId={logId} moduleId={moduleId} />;
}

// ---------------------------------------------------------------- a plugin's page

const titleOf = (run: RunSummary) => run.method_label;
const detailOf = (run: RunSummary) => `${run.plugin_label} v${run.plugin_version}`;

/** What the list shows of a run the server does not list yet. */
const entryOf = (plugin: PluginInfo, method: PluginMethod) => ({
  plugin_label: plugin.label,
  plugin_version: plugin.version,
  method: method.name,
  method_label: method.label,
  outputs: [],
});

function outputsOf(run: RunDetail): PluginOutput[] {
  return run.outputs.map((o) => ({
    label: o.label,
    badge: o.kind === "ocel" ? "Event log" : undefined,
    views: o.views,
    download: o.stored ? (o.kind === "ocel" ? "OCEL 2.0" : "Download") : undefined,
    note:
      o.kind === "ocel" && o.summary
        ? `The plugin returned an event log with ${formatNumber(o.summary.events)} events and ` +
          `${formatNumber(o.summary.objects)} objects. Download it and import it as a new log to analyse it further.`
        : undefined,
  }));
}

function PluginPage({ logId, moduleId }: { logId: string; moduleId: string }) {
  const plugin = usePlugin(moduleId, logId);
  const info = plugin.data;
  const runs = usePluginRuns<RunSummary>(
    moduleId,
    logId,
    info &&
      ((body: { method: string }) => {
        const method = info.methods.find((m) => m.name === body.method);
        return method ? entryOf(info, method) : null;
      }),
  );
  if (plugin.isLoading) return <PanelLoading />;
  if (!plugin.data) return <PanelError error={plugin.error} what="this plugin" onRetry={() => void plugin.refetch()} />;
  const { methods } = plugin.data;

  /** `null` if the server did not keep all a run was given, as for one that failed early. */
  const bodyOf = (run: RunDetail) => {
    const takesResults = methods.find((m) => m.name === run.method)?.inputs.some((i) => i.type === "resource");
    if (!run.config || (takesResults && !run.inputs)) return null;
    return { method: run.method, config: run.config, resources: run.inputs ?? {} };
  };
  return (
    <PluginWorkspace<RunSummary, RunDetail & RunSummary>
      runs={runs}
      form={<RunForm plugin={plugin.data} runs={runs} />}
      titleOf={titleOf}
      detailOf={detailOf}
      bodyOf={bodyOf}
      outputsOf={outputsOf}
      emptyText="Choose a method, fill in its settings and run it. Results appear here."
    />
  );
}

function RunForm({ plugin, runs }: { plugin: PluginInfo; runs: PluginRuns<RunSummary> }) {
  const [name, setName] = useState(plugin.methods[0]?.name ?? "");
  const method = plugin.methods.find((m) => m.name === name) ?? plugin.methods[0];
  if (!method) return <PanelNotice>This plugin has no methods.</PanelNotice>;
  return (
    <PanelSection title="Run a method" description={plugin.description} contentClassName="space-y-4">
      <SelectField
        label="Method"
        className="w-full"
        value={method.name}
        options={plugin.methods.map((m) => ({ value: m.name, label: m.label }))}
        onChange={setName}
      />
      {method.description && <p className="text-xs text-muted-foreground">{method.description}</p>}
      <MethodForm key={method.name} plugin={plugin} method={method} runs={runs} />
    </PanelSection>
  );
}

function MethodForm({
  plugin,
  method,
  runs,
}: {
  plugin: PluginInfo;
  method: PluginMethod;
  runs: PluginRuns<RunSummary>;
}) {
  const { moduleId, logId } = runs;
  const schema = method.configuration_schema;
  const [config, setConfig] = useState<Record<string, unknown>>(() => defaultsFor(schema, schema ?? {}));
  const [resources, setResources] = useState<Record<string, string[]>>({});

  const options = useOcelOptions(moduleId, logId, method.inputs.some((i) => i.type === "ocel"));
  const deps = useMemo(() => dependencyFields(schema), [schema]);
  const computed = useComputed(moduleId, logId, method.name, method.providers, config, deps);

  const resourceInputs = method.inputs.filter((i) => i.type === "resource");
  const missing = [
    ...missingRequired(schema, schema ?? {}, config),
    ...resourceInputs.filter((i) => !i.is_optional && !i.is_list && !resources[i.name]?.length).map((i) => i.label),
  ];

  return (
    <>
      {resourceInputs.map((io) => (
        <ResourcePicker
          key={io.name}
          io={io}
          runs={[...runs.runs, ...runs.others]}
          value={resources[io.name] ?? []}
          onChange={(v) => setResources((r) => ({ ...r, [io.name]: v }))}
        />
      ))}
      {options.isError && !options.data && (
        <PanelNotice tone="error">
          The choices of this log could not be loaded: {options.error.message}{" "}
          <button type="button" className="cursor-pointer underline" onClick={() => void options.refetch()}>
            Try again
          </button>
        </PanelNotice>
      )}
      {schema && (
        <ConfigForm
          schema={schema}
          value={config}
          onChange={setConfig}
          ctx={{
            root: schema,
            options: options.data,
            computed: computed.data?.values ?? {},
            computedErrors: computed.data?.errors ?? {},
            computedError: computed.error?.message,
            computedLoading: computed.isFetching,
          }}
        />
      )}
      <RunButton
        busy={runs.busy}
        looking={runs.looking}
        missing={missing}
        onRun={() =>
          runs.start(
            { method: method.name, config, resources },
            entryOf(plugin, method),
          )
        }
      />
    </>
  );
}

/** Earlier results that fit a resource input (same Ocelescope schema). */
function ResourcePicker({
  io,
  runs,
  value,
  onChange,
}: {
  io: PluginIO;
  runs: RunSummary[];
  value: string[];
  onChange: (v: string[]) => void;
}) {
  const fits = runs.flatMap((r) =>
    r.status === "done"
      ? r.outputs.flatMap((o, i) =>
          o.schema_hash && io.schema_hashes?.includes(o.schema_hash)
            ? [
                {
                  value: `${r.id}:${i}`,
                  label: `${o.label} - ${r.plugin_label}: ${r.method_label}, ${formatRelative(new Date(r.created_at * 1000).toISOString())}`,
                },
              ]
            : [],
        )
      : [],
  );
  const label = io.is_optional || io.is_list ? io.label : `${io.label} *`;
  if (fits.length === 0) {
    return (
      <PanelField label={label} hint={io.description}>
        <p className="text-xs text-muted-foreground">
          Needs an earlier result of type “{io.resource_label}”. Run a method that produces one first.
        </p>
      </PanelField>
    );
  }
  if (io.is_list) {
    return (
      <PanelField label={label} hint={io.description}>
        <CheckList label={io.label} options={fits} selected={value} onChange={onChange} />
      </PanelField>
    );
  }
  return (
    <SelectField
      label={label}
      hint={io.description}
      className="w-full"
      placeholder="Choose an earlier result…"
      value={value[0] ?? ""}
      options={fits}
      onChange={(v) => onChange(v ? [v] : [])}
    />
  );
}

// ---------------------------------------------------------------- the bridge's page

function BridgePage({ logId }: { logId: string }) {
  const status = useStatus(logId);
  const ready = Boolean(status.data?.runtime_ready);
  const plugins = usePlugins(logId, ready);

  if (status.isLoading) return <PanelLoading />;
  if (!status.data) {
    return <PanelError error={status.error} what="the Ocelescope status" onRetry={() => void status.refetch()} />;
  }
  const isAdmin = status.data.is_admin;
  if (!ready) {
    return isAdmin ? (
      <SetupCard logId={logId} onDone={() => void status.refetch()} />
    ) : (
      <EmptyState
        icon={Wrench}
        title="Ocelescope is not set up yet"
        description="An administrator sets up the Ocelescope runtime once, on this page. Until then no plugin can run."
      />
    );
  }
  const errors = plugins.data?.errors ?? [];
  return (
    <PanelBody>
      {plugins.isLoading ? (
        <PanelLoading className="h-48" />
      ) : !plugins.data ? (
        <PanelError error={plugins.error} what="the plugins" onRetry={() => void plugins.refetch()} />
      ) : plugins.data.plugins.length === 0 ? (
        <EmptyState
          icon={Puzzle}
          title="No Ocelescope plugins installed"
          description={
            isAdmin
              ? "Install a plugin .zip below: from a plugin's releases, or built with `ocelescope build`."
              : "An administrator installs Ocelescope plugins on this page. Ask one to add the plugin you need."
          }
        />
      ) : (
        <PluginList logId={logId} plugins={plugins.data.plugins} />
      )}
      {errors.length > 0 && (
        <PanelNotice tone="warning">
          <p className="font-medium">Some plugins could not be loaded</p>
          <ul className="mt-1 space-y-1 text-xs">
            {errors.map((e) => (
              <li key={e.id}>
                <span className="font-mono">{e.id}</span>: {e.error}
              </li>
            ))}
          </ul>
        </PanelNotice>
      )}
      {isAdmin && <PluginManager logId={logId} installed={status.data.installed} />}
    </PanelBody>
  );
}

/** Every installed plugin is a module of its own; this links to them. */
function PluginList({ logId, plugins }: { logId: string; plugins: PluginInfo[] }) {
  return (
    <PanelSection
      title="Plugin modules"
      description="Each plugin has its own tile, page and settings, like every other module."
    >
      <ul className="divide-y rounded-md border">
        {plugins.map((p) => (
          <li key={p.id}>
            <Link
              href={`/processes/${logId}/modules/${p.module_id}`}
              className="flex items-center justify-between gap-3 rounded-md px-3 py-2.5 outline-none hover:bg-muted/50 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <span className="min-w-0">
                <span className="block text-sm font-medium">
                  {p.label} <span className="font-normal text-muted-foreground">v{p.version}</span>
                </span>
                <span className="block truncate text-xs text-muted-foreground">
                  {p.methods.map((m) => m.label).join(", ") || "No methods"}
                </span>
              </span>
              <ArrowRight className="size-4 shrink-0 text-muted-foreground" aria-hidden />
            </Link>
          </li>
        ))}
      </ul>
    </PanelSection>
  );
}

/** Administrators install and remove plugins here. */
function PluginManager({ logId, installed }: { logId: string; installed: string[] }) {
  const install = useInstallPlugin(logId);
  const remove = useRemovePlugin(logId);
  return (
    <PanelSection
      title="Installed plugins"
      description="Visible to administrators only. Plugins run on the server; install only plugins you trust."
      actions={
        <UploadButton
          accept=".zip,application/zip"
          busy={install.isPending}
          onFile={(file) =>
            install.mutate(file, {
              onSuccess: (r) => toast.success(`Installed ${r.plugins.map((p) => `${p.label} v${p.version}`).join(", ")}`),
              onError: (e) => toast.error(e.message),
            })
          }
        >
          {install.isPending ? "Installing…" : "Install plugin (.zip)"}
        </UploadButton>
      }
    >
      {installed.length === 0 ? (
        <p className="text-sm text-muted-foreground">None yet.</p>
      ) : (
        <ul className="divide-y rounded-md border text-sm">
          {installed.map((name) => (
            <li key={name} className="flex items-center justify-between gap-2 px-3 py-1.5">
              <span className="min-w-0 truncate font-mono text-xs">{name}</span>
              <ConfirmButton
                size="icon-sm"
                variant="ghost"
                aria-label={`Remove ${name}`}
                disabled={remove.isPending}
                title={`Remove ${name}?`}
                description="Its module disappears for everyone. Results of earlier runs can no longer be opened."
                confirm="Remove"
                onConfirm={() =>
                  remove.mutate(name, {
                    onSuccess: () => toast.success(`Removed ${name}`),
                    onError: (e) => toast.error(e.message),
                  })
                }
              >
                <Trash2 aria-hidden />
              </ConfirmButton>
            </li>
          ))}
        </ul>
      )}
    </PanelSection>
  );
}

function SetupCard({ logId, onDone }: { logId: string; onDone: () => void }) {
  const setup = useSetup(logId);
  const job = usePanelJob((ok, error) => {
    if (ok) toast.success("Ocelescope runtime is ready");
    else toast.error(`Setup failed: ${error ?? "unknown error"}`);
    onDone();
  }, { type: `module.${BRIDGE_ID}.setup` }); // For every log: the runtime is shared.
  const busy = job.jobId !== null || setup.isPending;
  return (
    <PanelSection>
      <EmptyState
        icon={Wrench}
        title="Set up the Ocelescope runtime"
        description="Ocelescope plugins run in their own Python environment, separate from MATE. Setting it up downloads Python 3.13 and the Ocelescope library once (about 800 MB, a few minutes)."
        primaryAction={
          <Button
            busy={busy}
            disabled={job.looking}
            onClick={() =>
              setup.mutate(undefined, {
                onSuccess: (r) => job.follow(r.job_id),
                onError: (e) => toast.error(e.message),
              })
            }
          >
            {busy ? <Loader2 className="animate-spin" aria-hidden /> : <Wrench aria-hidden />}
            {busy ? "Setting up…" : "Set up runtime"}
          </Button>
        }
      />
      {job.jobId && <PanelProgress percent={job.percent} message={job.message} />}
    </PanelSection>
  );
}
