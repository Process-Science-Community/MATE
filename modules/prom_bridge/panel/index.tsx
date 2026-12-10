"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ArrowRight, Download, Loader2, Package, Play, RotateCw, Server, Trash2, Upload } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { subscribeJob } from "@/lib/ws";

import {
  downloadOutput,
  errorText,
  fits,
  useDeleteRun,
  useExtensionAction,
  useExtensions,
  useHealth,
  useInvalidate,
  usePlugins,
  useRun,
  useRuns,
  useStartRun,
  type Health,
  type InputValue,
  type OutputSummary,
  type Param,
  type ProMPlugin,
  type RunSummary,
  type Setting,
} from "./api";
import { ViewRenderer } from "./views";

const KIND_LABEL: Record<string, string> = {
  log: "Event log",
  petrinet: "Petri net",
  accepting_petrinet: "Petri net",
};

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

export default function ProMBridgePanel({ logId }: { logId: string; moduleId: string }) {
  const health = useHealth(logId);
  const ok = health.data?.status === "ok";
  const plugins = usePlugins(logId, ok, health.data?.catalog_hash);

  if (health.isLoading) return <Skeleton className="h-48 w-full" />;
  if (health.isError) return <p className="text-sm text-destructive">{errorText(health.error)}</p>;
  // Once the plugins are loaded, an engine that goes away (restart, crash) only shows a banner, so the form keeps its state.
  if (!ok && !plugins.data) return <SetupCard health={health.data!} />;
  if (plugins.isLoading) return <Skeleton className="h-48 w-full" />;
  if (plugins.isError) {
    return (
      <Card>
        <CardContent className="pt-6 text-sm text-destructive">Could not load the ProM plugins: {errorText(plugins.error)}</CardContent>
      </Card>
    );
  }
  return (
    <div className="space-y-6">
      {!ok && (
        <div role="status" className="flex items-center gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
          The ProM engine is restarting or not reachable. This page reconnects by itself; runs started now fail.
        </div>
      )}
      <Workspace logId={logId} plugins={plugins.data?.plugins ?? []} />
      {health.data?.is_admin && <ExtensionsCard logId={logId} plugins={plugins.data?.plugins ?? []} engineUp={ok} />}
    </div>
  );
}

function ExtensionsCard({ logId, plugins, engineUp }: { logId: string; plugins: ProMPlugin[]; engineUp: boolean }) {
  const ext = useExtensions(logId, engineUp);
  const { install, remove, restart } = useExtensionAction(logId);
  const fileInput = useRef<HTMLInputElement>(null);
  const data = ext.data;
  const countFor = (jar: string) => {
    const stem = jar.replace(/(-latest)?\.jar$/, "");
    return plugins.filter((p) => p.package === stem).length;
  };
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Package className="h-4 w-4" aria-hidden />
          Plugin packages (administrators)
        </CardTitle>
        <CardDescription>
          Add ProM plugins that do not ship with the engine: upload a plugin .jar, or a ProM package .zip (every .jar
          inside is added). Jars are Java code that runs with every user&apos;s data, so upload only what you trust. New
          jars load when the engine restarts.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {ext.isError && <p className="text-destructive">{errorText(ext.error)}</p>}
        {data && data.files.length === 0 && <p className="text-muted-foreground">No uploaded packages yet.</p>}
        {data && data.files.length > 0 && (
          <ul className="divide-y rounded-md border">
            {data.files.map((f) => (
              <li key={f.name} className="flex items-center gap-2 px-3 py-2">
                <span className="min-w-0 flex-1 truncate font-mono text-xs">{f.name}</span>
                <span className="text-xs text-muted-foreground">{(f.size / 1024 / 1024).toFixed(1)} MB</span>
                {f.loaded ? (
                  <Badge variant="secondary">{countFor(f.name)} plugins</Badge>
                ) : (
                  <Badge variant="outline">loads after restart</Badge>
                )}
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label={`Remove ${f.name}`}
                  disabled={remove.isPending}
                  onClick={() => remove.mutate(f.name, { onError: (e) => toast.error(errorText(e)) })}
                >
                  <Trash2 className="h-4 w-4" aria-hidden />
                </Button>
              </li>
            ))}
          </ul>
        )}
        {data && data.disabled.length > 0 && (
          <p className="flex items-start gap-2 text-amber-700 dark:text-amber-400">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
            The engine failed to start with these jars, so they were set aside: {data.disabled.join(", ")}. Upload a fixed
            version, or remove them from the engine&apos;s extensions/disabled folder.
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          <input
            ref={fileInput}
            type="file"
            accept=".jar,.zip"
            className="hidden"
            onChange={(e) => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (!file) return;
              install.mutate(file, {
                onSuccess: (r) => toast.success(`Added ${r.installed.join(", ")}. Restart the engine to load it.`),
                onError: (err) => toast.error(errorText(err)),
              });
            }}
          />
          <Button variant="outline" disabled={!engineUp || install.isPending} onClick={() => fileInput.current?.click()}>
            {install.isPending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : <Upload className="h-4 w-4" aria-hidden />}
            Upload .jar / .zip
          </Button>
          <Button
            variant={data?.restart_needed ? "default" : "outline"}
            disabled={!engineUp || restart.isPending || data?.supervised === false}
            title={data?.supervised === false ? "The engine runs without a supervisor; restart it by hand." : undefined}
            onClick={() =>
              restart.mutate(undefined, {
                onSuccess: () => toast.info("The ProM engine is restarting. This takes about a minute."),
                onError: (e) => toast.error(errorText(e)),
              })
            }
          >
            <RotateCw className="h-4 w-4" aria-hidden />
            Restart engine{data?.restart_needed ? " to load changes" : ""}
          </Button>
        </div>
        <p className="text-xs text-muted-foreground">
          A restart ends running ProM jobs. Results stay; the next run sends its inputs to the engine again.
        </p>
      </CardContent>
    </Card>
  );
}

function SetupCard({ health }: { health: Health }) {
  if (!health.is_admin) {
    return (
      <EmptyState
        icon={Server}
        title="The ProM engine is not running"
        description="ProM plugins run in a separate ProM engine service. Ask an administrator to start it."
      />
    );
  }
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Server className="h-4 w-4" aria-hidden />
          {health.status === "auth-failed" ? "The ProM engine rejected the token" : "The ProM engine is not reachable"}
        </CardTitle>
        <CardDescription>
          ProM plugins run in a separate Java 8 service. This page checks every few seconds and opens once it answers.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {health.url && (
          <p>
            Engine URL: <span className="font-mono text-xs">{health.url}</span>
          </p>
        )}
        {health.detail && <p className="text-xs text-muted-foreground">{health.detail}</p>}
        {health.status === "auth-failed" ? (
          <p>Set the same token in the module settings (or MATE_PROM_TOKEN) and in the engine&apos;s MATE_PROM_TOKEN.</p>
        ) : (
          <>
            <p>With Docker, add the profile to your .env and start the stack again:</p>
            <pre className="rounded-md bg-muted/40 p-3 font-mono text-xs">COMPOSE_PROFILES=prom{"\n"}docker compose up -d prom</pre>
            <p>Without Docker (Java 8 required):</p>
            <pre className="rounded-md bg-muted/40 p-3 font-mono text-xs">modules/prom_bridge/server/run-local.sh</pre>
          </>
        )}
      </CardContent>
    </Card>
  );
}

/** What the run form starts with: a variant and, from "Continue with", an earlier result. */
interface FormStart {
  n: number;
  variantId: string;
  ref?: string;
}

function Workspace({ logId, plugins }: { logId: string; plugins: ProMPlugin[] }) {
  const runs = useRuns(logId);
  const [selected, setSelected] = useState<string | null>(null);
  const [start, setStart] = useState<FormStart>({ n: 0, variantId: plugins[0]?.variants[0]?.id ?? "" });
  const runList = runs.data?.runs ?? [];
  const current = selected ?? runList[0]?.id ?? null;
  const onContinue = useCallback(
    (variantId: string, ref: string) => setStart((s) => ({ n: s.n + 1, variantId, ref })),
    [],
  );
  return (
    <div className="grid gap-6 xl:grid-cols-[minmax(320px,420px)_1fr]">
      <RunForm key={start.n} start={start} logId={logId} plugins={plugins} runs={runList} onStarted={setSelected} />
      <div className="min-w-0 space-y-4">
        <RunHistory logId={logId} runs={runList} selected={current} onSelect={setSelected} />
        {current ? (
          <RunResult logId={logId} runId={current} plugins={plugins} onContinue={onContinue} />
        ) : (
          <EmptyState
            icon={Play}
            title="No results yet"
            description="Pick a ProM plugin and run it on this log. Start with the recommended ones: Inductive Miner, then alignments on its net."
          />
        )}
      </div>
    </div>
  );
}

function settingDefault(s: Setting): unknown {
  if (s.type === "object") return Object.fromEntries(s.fields.map((f) => [f.name, settingDefault(f)]));
  if (s.type === "enum") return s.default ?? s.options[0];
  if (s.type === "boolean") return s.default ?? false;
  if (s.type === "string") return s.default ?? "";
  return s.default ?? 0;
}

/** Finished outputs that fit *param*, newest first, as "<run id>:<output index>" refs. */
function fittingResults(param: Param, runs: RunSummary[]) {
  return runs.flatMap((r) =>
    r.status === "done"
      ? r.outputs.map((o, i) => ({ ref: `${r.id}:${i}`, run: r, o })).filter((x) => fits(param, x.o))
      : [],
  );
}

/** Settings at their defaults; inputs from *preferRef* if it fits, else this log, else the newest fitting result. */
function defaultInputs(params: Param[], runs: RunSummary[], preferRef?: string): InputValue[] {
  let preferUsed = false;
  return params.map((p) => {
    if (p.role === "setting" && p.setting) return { source: "value", value: settingDefault(p.setting) };
    const options = fittingResults(p, runs);
    // The handed-over result fills the first parameter it fits, and every Marking next to its net.
    if (preferRef && options.some((x) => x.ref === preferRef) && (!preferUsed || p.java_type.endsWith(".Marking"))) {
      preferUsed = true;
      return { source: "result", ref: preferRef };
    }
    if (p.role === "input" && p.kinds?.includes("log")) return { source: "log" };
    return { source: "result", ref: options[0]?.ref ?? "" };
  });
}

/** "Alpha Miner · Alpha plus" -> "Alpha plus" under the plugin "Alpha Miner". */
function variantName(plugin: ProMPlugin, label: string): string {
  return label.startsWith(`${plugin.name} · `) ? label.slice(plugin.name.length + 3) : label;
}

function RunForm({
  start,
  logId,
  plugins,
  runs,
  onStarted,
}: {
  start: FormStart;
  logId: string;
  plugins: ProMPlugin[];
  runs: RunSummary[];
  onStarted: (runId: string) => void;
}) {
  const [query, setQuery] = useState("");
  const [variantId, setVariantId] = useState(start.variantId);
  const found = useMemo(() => {
    for (const p of plugins) for (const v of p.variants) if (v.id === variantId) return { plugin: p, variant: v };
    return null;
  }, [plugins, variantId]);
  const variant = found?.variant;
  const [inputs, setInputs] = useState<InputValue[]>(() => defaultInputs(variant?.params ?? [], runs, start.ref));
  // Inputs reset when the variant changes, not when the run list refreshes.
  const runsRef = useRef(runs);
  runsRef.current = runs;
  const mounted = useRef(false);
  useEffect(() => {
    if (!mounted.current) {
      mounted.current = true;
      return;
    }
    setInputs(defaultInputs(variant?.params ?? [], runsRef.current, start.ref));
  }, [variant, start.ref]);
  const card = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (start.ref) card.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [start.ref]);

  const groups = useMemo(() => {
    const q = query.trim().toLowerCase();
    const out = new Map<string, ProMPlugin[]>();
    for (const p of plugins) {
      const hay = `${p.name} ${p.keywords?.join(" ") ?? ""} ${p.package ?? ""}`.toLowerCase();
      if (q && !hay.includes(q)) continue;
      out.set(p.group, [...(out.get(p.group) ?? []), p]);
    }
    return [...out.entries()];
  }, [plugins, query]);

  const startRun = useStartRun(logId);
  const inv = useInvalidate(logId);
  const onDone = useCallback(
    (ok: boolean, error?: string) => {
      void inv.runs();
      if (ok) toast.success("ProM plugin run finished");
      else toast.error(`ProM plugin run failed: ${error ?? "unknown error"}`);
    },
    [inv],
  );
  const { jobId, setJobId } = useJob(onDone);
  const busy = Boolean(jobId) || startRun.isPending;

  const missing = (variant?.params ?? [])
    .filter((p, i) => inputs[i]?.source === "result" && !(inputs[i] as { ref: string }).ref)
    .map((p) => p.name);

  const run = () =>
    variant &&
    startRun.mutate(
      { variant: variant.id, inputs },
      {
        onSuccess: (r) => {
          setJobId(r.job_id);
          onStarted(r.job_id);
          void inv.runs();
        },
        onError: (e) => toast.error(errorText(e)),
      },
    );

  const setInput = (i: number, v: InputValue) => setInputs((xs) => xs.map((x, j) => (j === i ? v : x)));

  return (
    <Card ref={card} className="h-fit scroll-mt-4">
      <CardHeader>
        <CardTitle className="text-base">Run a ProM plugin</CardTitle>
        <CardDescription>{plugins.length} plugins available in the ProM engine</CardDescription>
      </CardHeader>
      <CardContent className="space-y-5">
        <div className="space-y-1.5">
          <Label htmlFor="prom-plugin">Plugin</Label>
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search plugins…"
            aria-label="Search plugins"
            className="h-9 w-full rounded-md border bg-background px-3 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          <Select
            value={found?.plugin.name ?? ""}
            onValueChange={(name) => setVariantId(plugins.find((p) => p.name === name)?.variants[0]?.id ?? "")}
          >
            <SelectTrigger id="prom-plugin" className="w-full">
              <SelectValue placeholder="Choose a plugin…" />
            </SelectTrigger>
            <SelectContent>
              {groups.map(([group, ps]) => (
                <SelectGroup key={group}>
                  <SelectLabel>{group}</SelectLabel>
                  {ps.map((p) => (
                    <SelectItem key={p.name} value={p.name}>
                      {p.name}
                    </SelectItem>
                  ))}
                </SelectGroup>
              ))}
              {groups.length === 0 && <p className="px-2 py-1.5 text-sm text-muted-foreground">No plugin matches.</p>}
            </SelectContent>
          </Select>
          {found?.plugin.help && <p className="text-xs text-muted-foreground">{found.plugin.help}</p>}
          {found?.plugin.package && <p className="text-xs text-muted-foreground">ProM package: {found.plugin.package}</p>}
        </div>

        {found && found.plugin.variants.length > 1 && (
          <div className="space-y-1.5">
            <Label htmlFor="prom-variant">Variant</Label>
            <Select value={variantId} onValueChange={setVariantId}>
              <SelectTrigger id="prom-variant" className="w-full">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {found.plugin.variants.map((v) => (
                  <SelectItem key={v.id} value={v.id}>
                    {variantName(found.plugin, v.label)}
                    {v.needs_results && <span className="text-muted-foreground"> · needs earlier results</span>}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <p className="text-xs text-muted-foreground">
              ProM offers this plugin for different inputs or algorithms. Variants that work on this log or a Petri net come first.
            </p>
          </div>
        )}

        {variant?.params.map((p, i) =>
          p.role === "setting" && p.setting ? (
            <SettingField
              key={i}
              id={`prom-p${i}`}
              label={p.name}
              setting={p.setting}
              value={(inputs[i] as { value?: unknown })?.value}
              onChange={(value) => setInput(i, { source: "value", value })}
            />
          ) : (
            <InputPicker key={i} id={`prom-p${i}`} param={p} runs={runs} value={inputs[i]} onChange={(v) => setInput(i, v)} />
          ),
        )}

        <div className="space-y-2">
          <Button className="w-full" disabled={!variant || busy || missing.length > 0} onClick={run}>
            {busy ? <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden /> : <Play className="mr-2 h-4 w-4" aria-hidden />}
            {busy ? "Running…" : "Run"}
          </Button>
          {missing.length > 0 && <p className="text-xs text-muted-foreground">Still needed: {missing.join(", ")}</p>}
        </div>
      </CardContent>
    </Card>
  );
}

/** A plugin input: this log, or an earlier result that fits the parameter's type. */
function InputPicker({
  id,
  param,
  runs,
  value,
  onChange,
}: {
  id: string;
  param: Param;
  runs: RunSummary[];
  value: InputValue | undefined;
  onChange: (v: InputValue) => void;
}) {
  const acceptsLog = param.role === "input" && param.kinds?.includes("log");
  const options = fittingResults(param, runs).map((x) => ({
    ref: x.ref,
    label: `${x.o.label} - ${x.run.plugin_label}, ${timeAgo(x.run.created_at)}`,
  }));
  const current = value?.source === "log" ? "log" : value?.source === "result" ? value.ref : "";
  const typeName = param.type_label ?? param.kinds?.map((k) => KIND_LABEL[k] ?? k).join(" / ") ?? param.java_type;
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>
        {param.name}
        <span className="ml-0.5 text-destructive">*</span>
      </Label>
      {!acceptsLog && options.length === 0 ? (
        <p className="text-xs text-muted-foreground">Needs an earlier result of type “{typeName}”. Run a plugin that produces one first.</p>
      ) : (
        <Select value={current} onValueChange={(v) => onChange(v === "log" ? { source: "log" } : { source: "result", ref: v })}>
          <SelectTrigger id={id} className="w-full">
            <SelectValue placeholder="Choose an earlier result…" />
          </SelectTrigger>
          <SelectContent>
            {acceptsLog && <SelectItem value="log">This event log</SelectItem>}
            {options.map((x) => (
              <SelectItem key={x.ref} value={x.ref}>
                {x.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      )}
    </div>
  );
}

function humanize(name: string): string {
  const s = name.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/_/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1).toLowerCase();
}

function SettingField({
  id,
  label,
  setting,
  value,
  onChange,
}: {
  id: string;
  label: string;
  setting: Setting;
  value: unknown;
  onChange: (v: unknown) => void;
}) {
  if (setting.type === "object") {
    const obj = (value ?? {}) as Record<string, unknown>;
    if (setting.fields.length === 0) return null;
    return (
      <fieldset className="space-y-3 rounded-md border p-3">
        <legend className="px-1 text-sm font-medium">{label}</legend>
        {setting.fields.map((f, i) => (
          <SettingField
            key={f.name ?? i}
            id={`${id}-${i}`}
            label={humanize(f.name ?? "")}
            setting={f}
            value={obj[f.name ?? ""]}
            onChange={(v) => onChange({ ...obj, [f.name ?? ""]: v })}
          />
        ))}
      </fieldset>
    );
  }
  if (setting.type === "boolean") {
    return (
      <div className="flex items-center justify-between gap-3">
        <Label htmlFor={id}>{label}</Label>
        <Switch id={id} checked={Boolean(value)} onCheckedChange={onChange} />
      </div>
    );
  }
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      {setting.type === "enum" ? (
        <Select value={String(value ?? "")} onValueChange={onChange}>
          <SelectTrigger id={id} className="w-full">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {setting.options.map((o) => (
              <SelectItem key={o} value={o}>
                {humanize(o)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ) : (
        <input
          id={id}
          type={setting.type === "string" ? "text" : "number"}
          step={setting.type === "integer" ? 1 : "any"}
          value={String(value ?? "")}
          onChange={(e) =>
            onChange(setting.type === "string" ? e.target.value : e.target.value === "" ? null : Number(e.target.value))
          }
          className="h-9 w-full rounded-md border bg-background px-3 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
        />
      )}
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
            <span className="max-w-56 truncate">{r.plugin_label}</span>
            <span className="text-xs text-muted-foreground">{timeAgo(r.created_at)}</span>
          </button>
          {r.status !== "running" && (
            <button
              type="button"
              className="cursor-pointer px-2 py-1.5 text-muted-foreground opacity-60 hover:text-destructive hover:opacity-100"
              aria-label={`Delete run ${r.plugin_label}`}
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

function RunResult({
  logId,
  runId,
  plugins,
  onContinue,
}: {
  logId: string;
  runId: string;
  plugins: ProMPlugin[];
  onContinue: (variantId: string, ref: string) => void;
}) {
  const runs = useRuns(logId);
  const summary = runs.data?.runs.find((r) => r.id === runId);
  // Only ask for the details once the run is listed as finished.
  const run = useRun(logId, summary && summary.status !== "running" ? runId : null);
  if (runs.data && !summary) return <p className="text-sm text-muted-foreground">This run no longer exists.</p>;
  if (!summary || summary.status === "running" || (!run.data && run.isLoading)) {
    return (
      <Card>
        <CardContent className="flex items-center gap-2 pt-6 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> Running {summary?.plugin_label ?? "plugin"} in ProM…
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
          <CardTitle className="text-base">{r.plugin_label} failed</CardTitle>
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
  if (r.outputs.length === 0) return <p className="text-sm text-muted-foreground">The plugin returned no result.</p>;
  return (
    <div className="space-y-4">
      {r.outputs.map((o, i) => (
        <Card key={i}>
          <CardHeader className="flex flex-row items-start justify-between gap-3 space-y-0">
            <div className="min-w-0 space-y-1">
              <CardTitle className="text-base">{o.label}</CardTitle>
              <CardDescription>
                {r.plugin_label} · {r.variant_label}
                {r.seconds != null && ` · ${r.seconds < 1 ? "<1" : Math.round(r.seconds)} s`}
              </CardDescription>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              {KIND_LABEL[o.kind] && <Badge variant="secondary">{KIND_LABEL[o.kind]}</Badge>}
              {o.stored && (
                <Button size="sm" variant="outline" onClick={() => downloadOutput(logId, r.id, i).catch((e) => toast.error(errorText(e)))}>
                  <Download className="mr-1.5 h-3.5 w-3.5" aria-hidden />
                  {o.export_suffix === ".pnml" ? "PNML" : o.export_suffix === ".xes" ? "XES" : "Download"}
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            {o.view ? <ViewRenderer view={o.view} /> : <p className="text-sm text-muted-foreground">No preview.</p>}
            <ContinueWith plugins={plugins} output={o} onPick={(variantId) => onContinue(variantId, `${r.id}:${i}`)} />
          </CardContent>
        </Card>
      ))}
    </div>
  );
}

/** Plugins that take *output* as an input: one entry per plugin, its first fitting variant. */
function ContinueWith({
  plugins,
  output,
  onPick,
}: {
  plugins: ProMPlugin[];
  output: OutputSummary;
  onPick: (variantId: string) => void;
}) {
  const next = useMemo(
    () =>
      plugins.flatMap((p) => {
        const v = p.variants.find((v) => v.params.some((param) => param.role !== "setting" && fits(param, output)));
        return v ? [{ plugin: p, variant: v }] : [];
      }),
    [plugins, output],
  );
  if (next.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-2 border-t pt-3">
      <ArrowRight className="h-4 w-4 text-muted-foreground" aria-hidden />
      <span className="text-sm text-muted-foreground">
        {output.kind === "other" ? "Intermediate ProM result - process it further:" : "Continue with this result:"}
      </span>
      <Select value="" onValueChange={onPick}>
        <SelectTrigger className="h-8 w-64" aria-label={`Continue with ${output.label}`}>
          <SelectValue placeholder={`${next.length} fitting plugins…`} />
        </SelectTrigger>
        <SelectContent>
          {next.map(({ plugin, variant }) => (
            <SelectItem key={variant.id} value={variant.id}>
              {plugin.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}
