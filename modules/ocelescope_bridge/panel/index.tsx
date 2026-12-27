"use client";

import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { AlertTriangle, ArrowRight, Download, Loader2, Play, Puzzle, Trash2, Upload, Wrench } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { subscribeJob } from "@/lib/ws";

import {
  BRIDGE_ID,
  ModuleIdContext,
  downloadOutput,
  errorText,
  useComputed,
  useDeleteRun,
  useInstallPlugin,
  useInvalidate,
  useOcelOptions,
  useRemovePlugin,
  usePlugin,
  usePlugins,
  useRun,
  useRuns,
  useSetup,
  useStartRun,
  useStatus,
  type PluginIO,
  type PluginInfo,
  type PluginMethod,
  type RunSummary,
} from "./api";
import { ConfigForm, defaultsFor, dependencyFields, missingRequired } from "./config-form";
import { ViewRenderer } from "./views";

/** Follow a platform job; `onDone` gets whether it succeeded and its error. */
function useJob(onDone: (ok: boolean, error?: string) => void) {
  const [jobId, setJobId] = useState<string | null>(null);
  useEffect(() => {
    if (!jobId) return;
    const sub = subscribeJob(jobId, (env) => {
      if (env.topic === "job.completed") {
        setJobId(null);
        onDone(true);
      } else if (env.topic === "job.failed" || env.topic === "job.cancelled") {
        setJobId(null);
        onDone(false, (env.payload as { error?: string })?.error ?? (env.topic === "job.cancelled" ? "cancelled" : undefined));
      }
    });
    return () => sub.close();
  }, [jobId, onDone]);
  return { jobId, setJobId };
}

/** The bridge's page manages the runtime and the plugins; a plugin's page runs it. */
export default function OcelescopeBridgePanel({ logId, moduleId }: { logId: string; moduleId: string }) {
  return (
    <ModuleIdContext.Provider value={moduleId}>
      {moduleId === BRIDGE_ID ? <BridgePage logId={logId} /> : <PluginPage logId={logId} moduleId={moduleId} />}
    </ModuleIdContext.Provider>
  );
}

function PluginPage({ logId, moduleId }: { logId: string; moduleId: string }) {
  const plugin = usePlugin(moduleId, logId);
  if (plugin.isLoading) return <Skeleton className="h-48 w-full" />;
  if (plugin.isError || !plugin.data) {
    return <p className="text-sm text-destructive">{errorText(plugin.error)}</p>;
  }
  return <Workspace logId={logId} plugin={plugin.data} />;
}

function BridgePage({ logId }: { logId: string }) {
  const status = useStatus(logId);
  const ready = Boolean(status.data?.runtime_ready);
  const plugins = usePlugins(logId, ready);

  if (status.isLoading) return <Skeleton className="h-48 w-full" />;
  if (status.isError) return <p className="text-sm text-destructive">{errorText(status.error)}</p>;
  if (!ready) {
    return status.data?.is_admin ? (
      <SetupCard logId={logId} />
    ) : (
      <EmptyState
        icon={Wrench}
        title="Ocelescope is not set up yet"
        description="An administrator sets up the Ocelescope runtime once, on this page. Until then no plugin can run."
      />
    );
  }
  if (plugins.isLoading) return <Skeleton className="h-48 w-full" />;
  if (plugins.isError) {
    return (
      <Card>
        <CardContent className="pt-6 text-sm text-destructive">Could not load the plugins: {errorText(plugins.error)}</CardContent>
      </Card>
    );
  }
  const list = plugins.data?.plugins ?? [];
  const errors = plugins.data?.errors ?? [];
  const isAdmin = Boolean(status.data?.is_admin);
  return (
    <div className="space-y-6">
      {isAdmin && <PluginManager logId={logId} installed={status.data?.installed ?? []} />}
      {errors.length > 0 && (
        <Card className="border-amber-500/40">
          <CardContent className="space-y-1 pt-6 text-sm">
            <p className="flex items-center gap-2 font-medium">
              <AlertTriangle className="h-4 w-4 text-amber-600" aria-hidden /> Some plugins could not be loaded
            </p>
            {errors.map((e) => (
              <p key={e.id} className="text-xs text-muted-foreground">
                <span className="font-mono">{e.id}</span>: {e.error}
              </p>
            ))}
          </CardContent>
        </Card>
      )}
      {list.length === 0 ? (
        <EmptyState
          icon={Puzzle}
          title="No Ocelescope plugins installed"
          description={
            isAdmin
              ? "Install a plugin .zip above: from a plugin's releases, or built with `ocelescope build`."
              : "An administrator installs Ocelescope plugins on this page. Ask one to add the plugin you need."
          }
        />
      ) : (
        <PluginList logId={logId} plugins={list} />
      )}
    </div>
  );
}

/** Every installed plugin is a module of its own; this links to them. */
function PluginList({ logId, plugins }: { logId: string; plugins: PluginInfo[] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Plugin modules</CardTitle>
        <CardDescription>Each plugin has its own tile, page and settings, like every other module.</CardDescription>
      </CardHeader>
      <CardContent>
        <ul className="divide-y rounded-md border">
          {plugins.map((p) => (
            <li key={p.id}>
              <Link
                href={`/processes/${logId}/modules/${p.module_id}`}
                className="flex items-center justify-between gap-3 px-3 py-2.5 hover:bg-muted/50"
              >
                <span className="min-w-0">
                  <span className="block text-sm font-medium">
                    {p.label} <span className="font-normal text-muted-foreground">v{p.version}</span>
                  </span>
                  <span className="block truncate text-xs text-muted-foreground">
                    {p.methods.map((m) => m.label).join(", ") || "No methods"}
                  </span>
                </span>
                <ArrowRight className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
              </Link>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}

/** Administrators install and remove plugins here. */
function PluginManager({ logId, installed }: { logId: string; installed: string[] }) {
  const install = useInstallPlugin(logId);
  const remove = useRemovePlugin(logId);
  const input = useRef<HTMLInputElement>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const onFile = (file: File | undefined) => {
    if (!file) return;
    install.mutate(file, {
      onSuccess: (r) => toast.success(`Installed ${r.plugins.map((p) => `${p.label} v${p.version}`).join(", ")}`),
      onError: (e) => toast.error(errorText(e)),
      onSettled: () => {
        if (input.current) input.current.value = "";
      },
    });
  };
  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-3 space-y-0">
        <div className="space-y-1">
          <CardTitle className="text-base">Installed plugins</CardTitle>
          <CardDescription>
            Visible to administrators only. Plugins run on the server; install only plugins you trust.
          </CardDescription>
        </div>
        <input
          ref={input}
          type="file"
          accept=".zip,application/zip"
          className="sr-only"
          aria-label="Plugin .zip file"
          onChange={(e) => onFile(e.target.files?.[0])}
        />
        <Button size="sm" variant="outline" disabled={install.isPending} onClick={() => input.current?.click()}>
          {install.isPending ? (
            <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" aria-hidden />
          ) : (
            <Upload className="mr-1.5 h-3.5 w-3.5" aria-hidden />
          )}
          {install.isPending ? "Installing…" : "Install plugin (.zip)"}
        </Button>
      </CardHeader>
      {installed.length > 0 && (
        <CardContent>
          <ul className="divide-y rounded-md border text-sm">
            {installed.map((name) => (
              <li key={name} className="flex items-center justify-between gap-2 px-3 py-1.5">
                <span className="truncate font-mono text-xs">{name}</span>
                {confirm === name ? (
                  <span className="flex items-center gap-1">
                    <Button size="sm" variant="ghost" onClick={() => setConfirm(null)}>
                      Keep
                    </Button>
                    <Button
                      size="sm"
                      variant="destructive"
                      disabled={remove.isPending}
                      onClick={() =>
                        remove.mutate(name, {
                          onSuccess: () => toast.success(`Removed ${name}`),
                          onError: (e) => toast.error(errorText(e)),
                          onSettled: () => setConfirm(null),
                        })
                      }
                    >
                      Remove
                    </Button>
                  </span>
                ) : (
                  <Button size="sm" variant="ghost" aria-label={`Remove ${name}`} onClick={() => setConfirm(name)}>
                    <Trash2 className="h-3.5 w-3.5" aria-hidden />
                  </Button>
                )}
              </li>
            ))}
          </ul>
        </CardContent>
      )}
    </Card>
  );
}

function SetupCard({ logId }: { logId: string }) {
  const setup = useSetup(logId);
  const inv = useInvalidate(logId);
  const onDone = useCallback(
    (ok: boolean, error?: string) => {
      if (ok) toast.success("Ocelescope runtime is ready");
      else toast.error(`Setup failed: ${error ?? "unknown error"}`);
      void inv.status();
    },
    [inv],
  );
  const { jobId, setJobId } = useJob(onDone);
  const busy = Boolean(jobId) || setup.isPending;
  return (
    <EmptyState
      icon={Wrench}
      title="Set up the Ocelescope runtime"
      description="Ocelescope plugins run in their own Python environment, separate from MATE. Setting it up downloads Python 3.13 and the Ocelescope library once (about 800 MB, a few minutes)."
      primaryAction={
        <Button
          disabled={busy}
          onClick={() =>
            setup.mutate(undefined, {
              onSuccess: (r) => setJobId(r.job_id),
              onError: (e) => toast.error(errorText(e)),
            })
          }
        >
          {busy ? <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden /> : <Wrench className="mr-2 h-4 w-4" aria-hidden />}
          {busy ? "Setting up…" : "Set up runtime"}
        </Button>
      }
    />
  );
}

function Workspace({ logId, plugin }: { logId: string; plugin: PluginInfo }) {
  const runs = useRuns(logId);
  const [selected, setSelected] = useState<string | null>(null);
  const runList = runs.data?.runs ?? [];
  const current = selected ?? runList[0]?.id ?? null;
  return (
    <div className="grid gap-6 xl:grid-cols-[minmax(320px,420px)_1fr]">
      <RunForm logId={logId} plugin={plugin} runs={[...runList, ...(runs.data?.others ?? [])]} onStarted={setSelected} />
      <div className="min-w-0 space-y-4">
        <RunHistory logId={logId} runs={runList} selected={current} onSelect={setSelected} />
        {current ? (
          <RunResult logId={logId} runId={current} />
        ) : (
          <EmptyState icon={Play} title="No results yet" description="Choose a method, fill in its settings and run it. Results appear here." />
        )}
      </div>
    </div>
  );
}

function RunForm({
  logId,
  plugin,
  runs,
  onStarted,
}: {
  logId: string;
  plugin: PluginInfo;
  runs: RunSummary[];
  onStarted: (runId: string) => void;
}) {
  const [key, setKey] = useState(plugin.methods[0]?.name ?? "");
  const method: PluginMethod | undefined = plugin.methods.find((m) => m.name === key) ?? plugin.methods[0];
  const schema = method?.configuration_schema ?? null;
  const [config, setConfig] = useState<Record<string, unknown>>(() => defaultsFor(schema, schema ?? {}));
  const [resources, setResources] = useState<Record<string, string[]>>({});
  useEffect(() => {
    setConfig(defaultsFor(schema, schema ?? {}));
    setResources({});
  }, [key, schema]);

  const needsOcel = method?.inputs.some((i) => i.type === "ocel") ?? false;
  const options = useOcelOptions(logId, needsOcel);
  const deps = useMemo(() => dependencyFields(schema), [schema]);
  const computed = useComputed(logId, method?.name ?? "", method?.providers ?? [], config, deps);

  const start = useStartRun(logId);
  const inv = useInvalidate(logId);
  const onDone = useCallback(
    (ok: boolean, error?: string) => {
      void inv.runs();
      if (ok) toast.success("Plugin run finished");
      else toast.error(`Plugin run failed: ${error ?? "unknown error"}`);
    },
    [inv],
  );
  const { jobId, setJobId } = useJob(onDone);
  const busy = Boolean(jobId) || start.isPending;

  if (!method) return <p className="text-sm text-muted-foreground">This plugin has no methods.</p>;
  const resourceInputs = method.inputs.filter((i) => i.type === "resource");
  const missing = [
    ...missingRequired(schema, schema ?? {}, config),
    ...resourceInputs.filter((i) => !i.is_optional && !i.is_list && !(resources[i.name]?.length)).map((i) => i.label),
  ];

  const run = () =>
    start.mutate(
      { method: method.name, config, resources },
      {
        onSuccess: (r) => {
          setJobId(r.job_id);
          onStarted(r.job_id);
          void inv.runs();
        },
        onError: (e) => toast.error(errorText(e)),
      },
    );

  return (
    <Card className="h-fit">
      <CardHeader>
        <CardTitle className="text-base">Run a method</CardTitle>
        {plugin.description && <CardDescription>{plugin.description}</CardDescription>}
      </CardHeader>
      <CardContent className="space-y-5">
        <div className="space-y-1.5">
          <Label htmlFor="ocs-method">Method</Label>
          <Select value={key} onValueChange={setKey}>
            <SelectTrigger id="ocs-method" className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {plugin.methods.map((m) => (
                <SelectItem key={m.name} value={m.name}>
                  {m.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {method.description && <p className="text-xs text-muted-foreground">{method.description}</p>}
        </div>

        {resourceInputs.map((io) => (
          <ResourcePicker
            key={io.name}
            io={io}
            runs={runs}
            value={resources[io.name] ?? []}
            onChange={(v) => setResources((r) => ({ ...r, [io.name]: v }))}
          />
        ))}

        {schema && (
          <ConfigForm
            schema={schema}
            value={config}
            onChange={setConfig}
            ctx={{
              root: schema,
              options: options.data,
              computed: computed.data?.values ?? {},
              computedLoading: computed.isFetching,
            }}
          />
        )}

        <div className="space-y-2">
          <Button className="w-full" disabled={busy || missing.length > 0} onClick={run}>
            {busy ? <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden /> : <Play className="mr-2 h-4 w-4" aria-hidden />}
            {busy ? "Running…" : "Run"}
          </Button>
          {missing.length > 0 && <p className="text-xs text-muted-foreground">Still needed: {missing.join(", ")}</p>}
        </div>
      </CardContent>
    </Card>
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
      ? r.outputs
          .map((o, i) => ({ ref: `${r.id}:${i}`, label: `${o.label} - ${r.plugin_label}: ${r.method_label}, ${timeAgo(r.created_at)}`, hash: o.schema_hash }))
          .filter((o) => o.hash && io.schema_hashes?.includes(o.hash))
      : [],
  );
  const id = `ocs-res-${io.name}`;
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>
        {io.label}
        {!io.is_optional && !io.is_list && <span className="ml-0.5 text-destructive">*</span>}
      </Label>
      {fits.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          Needs an earlier result of type “{io.resource_label}”. Run a method that produces one first.
        </p>
      ) : io.is_list ? (
        <div className="max-h-40 space-y-0.5 overflow-y-auto rounded-md border p-1.5" id={id}>
          {fits.map((f) => (
            <label key={f.ref} className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1 text-sm hover:bg-muted">
              <input
                type="checkbox"
                checked={value.includes(f.ref)}
                onChange={(e) => onChange(e.target.checked ? [...value, f.ref] : value.filter((x) => x !== f.ref))}
              />
              <span className="truncate">{f.label}</span>
            </label>
          ))}
        </div>
      ) : (
        <Select value={value[0] ?? ""} onValueChange={(v) => onChange(v ? [v] : [])}>
          <SelectTrigger id={id} className="w-full">
            <SelectValue placeholder="Choose an earlier result…" />
          </SelectTrigger>
          <SelectContent>
            {fits.map((f) => (
              <SelectItem key={f.ref} value={f.ref}>
                {f.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      )}
      {io.description && <p className="text-xs text-muted-foreground">{io.description}</p>}
    </div>
  );
}

function timeAgo(ts: number): string {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

function RunHistory({
  logId,
  runs,
  selected,
  onSelect,
}: {
  logId: string;
  runs: RunSummary[];
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  const del = useDeleteRun(logId);
  if (runs.length === 0) return null;
  return (
    <div className="flex gap-2 overflow-x-auto pb-1" role="tablist" aria-label="Runs">
      {runs.map((r) => (
        <div
          key={r.id}
          className={`group flex shrink-0 items-center rounded-md border text-sm ${r.id === selected ? "border-primary bg-primary/5" : ""}`}
        >
          <button
            type="button"
            role="tab"
            aria-selected={r.id === selected}
            className="flex cursor-pointer items-center gap-2 px-3 py-1.5"
            onClick={() => onSelect(r.id)}
          >
            {r.status === "running" && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-label="running" />}
            {r.status === "failed" && <AlertTriangle className="h-3.5 w-3.5 text-destructive" aria-label="failed" />}
            <span className="max-w-56 truncate">{r.method_label}</span>
            <span className="text-xs text-muted-foreground">{timeAgo(r.created_at)}</span>
          </button>
          {r.status !== "running" && (
            <button
              type="button"
              className="cursor-pointer px-2 py-1.5 text-muted-foreground opacity-60 hover:text-destructive hover:opacity-100"
              aria-label={`Delete run ${r.method_label}`}
              onClick={() => del.mutate(r.id)}
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden />
            </button>
          )}
        </div>
      ))}
    </div>
  );
}

function RunResult({ logId, runId }: { logId: string; runId: string }) {
  const moduleId = useContext(ModuleIdContext);
  const runs = useRuns(logId);
  const summary = runs.data?.runs.find((r) => r.id === runId);
  // Only ask for the details once the run is listed as finished.
  const run = useRun(logId, summary && summary.status !== "running" ? runId : null);
  const outputs = useMemo(() => run.data?.outputs ?? [], [run.data]);
  if (runs.data && !summary) {
    return <p className="text-sm text-muted-foreground">This run no longer exists.</p>;
  }
  if (!summary || summary.status === "running" || (!run.data && run.isLoading)) {
    return (
      <Card>
        <CardContent className="flex items-center gap-2 pt-6 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> Running {summary?.method_label ?? "plugin"}…
        </CardContent>
      </Card>
    );
  }
  if (run.isError || !run.data) {
    return <p className="text-sm text-muted-foreground">{run.isError ? errorText(run.error) : "Run not found."}</p>;
  }
  const r = run.data;
  if (r.status === "failed") {
    return (
      <Card className="border-destructive/40">
        <CardHeader>
          <CardTitle className="text-base">
            {r.plugin_label} · {r.method_label} failed
          </CardTitle>
          <CardDescription className="text-destructive">{r.error}</CardDescription>
        </CardHeader>
        {r.trace && (
          <CardContent>
            <details>
              <summary className="cursor-pointer text-xs text-muted-foreground">Technical details</summary>
              <pre className="mt-2 max-h-80 overflow-auto rounded-md bg-muted/40 p-3 font-mono text-xs">{r.trace}</pre>
            </details>
          </CardContent>
        )}
      </Card>
    );
  }
  return (
    <div className="space-y-4">
      {outputs.map((o, i) => (
        <Card key={i}>
          <CardHeader className="flex flex-row items-start justify-between gap-3 space-y-0">
            <div className="min-w-0 space-y-1">
              <CardTitle className="text-base">{o.label}</CardTitle>
              <CardDescription>
                {r.plugin_label} v{r.plugin_version} · {r.method_label}
              </CardDescription>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              {o.kind === "ocel" && <Badge variant="secondary">Event log</Badge>}
              {o.stored && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => downloadOutput(moduleId, logId, r.id, i).catch((e) => toast.error(errorText(e)))}
                >
                  <Download className="mr-1.5 h-3.5 w-3.5" aria-hidden />
                  {o.kind === "ocel" ? "OCEL 2.0" : "Download"}
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-3">
            {o.kind === "ocel" && o.summary && (
              <p className="text-sm text-muted-foreground">
                The plugin returned an event log with {o.summary.events.toLocaleString()} events and{" "}
                {o.summary.objects.toLocaleString()} objects. Download it and import it as a new log to analyse it further.
              </p>
            )}
            {o.views.map((v, j) => (
              <ViewRenderer key={j} view={v} />
            ))}
          </CardContent>
        </Card>
      ))}
    </div>
  );
}
