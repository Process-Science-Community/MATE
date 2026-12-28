"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { ArrowRight, RotateCw, Server, Trash2 } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import {
  NumberField,
  PanelBody,
  PanelError,
  PanelField,
  PanelLoading,
  PanelNotice,
  PanelSection,
  SelectField,
  SwitchField,
} from "@/components/module-panel";
import {
  ConfirmButton,
  PluginWorkspace,
  RunButton,
  SearchSelect,
  UploadButton,
  scrollTo,
  usePluginRuns,
  type PluginOutput,
  type PluginRuns,
} from "@/components/module-panel/plugin-workspace";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { formatRelative } from "@/lib/format";

import {
  MODULE_ID,
  fits,
  useExtensionAction,
  useExtensions,
  useHealth,
  usePlugins,
  type Health,
  type InputValue,
  type OutputSummary,
  type Param,
  type ProMPlugin,
  type RunDetail,
  type RunSummary,
  type Setting,
} from "./api";

const KIND_LABEL: Record<string, string> = {
  log: "Event log",
  petrinet: "Petri net",
  accepting_petrinet: "Petri net",
};

const DOWNLOAD_LABEL: Record<string, string> = { ".pnml": "PNML", ".xes": "XES" };

export default function ProMBridgePanel({ logId }: { logId: string; moduleId: string }) {
  const health = useHealth(logId);
  const ok = health.data?.status === "ok";
  const plugins = usePlugins(logId, ok, health.data?.catalog_hash);

  if (health.isLoading) return <PanelLoading />;
  if (!health.data) {
    return <PanelError error={health.error} what="the ProM engine's status" onRetry={() => void health.refetch()} />;
  }
  // Once the plugins are loaded, an engine that goes away (restart, crash) only shows a banner, so the form keeps its state.
  if (!ok && !plugins.data) return <SetupCard health={health.data} />;
  if (plugins.isLoading) return <PanelLoading />;
  if (!plugins.data) {
    return <PanelError error={plugins.error} what="the ProM plugins" onRetry={() => void plugins.refetch()} />;
  }
  return (
    <PanelBody>
      {!ok && (
        <PanelNotice tone="warning" busy>
          The ProM engine is restarting or not reachable. This page reconnects by itself; runs started now fail.
        </PanelNotice>
      )}
      <Workspace logId={logId} plugins={plugins.data.plugins} />
      {health.data.is_admin && <ExtensionsCard logId={logId} plugins={plugins.data.plugins} engineUp={ok} />}
    </PanelBody>
  );
}

// ---------------------------------------------------------------- runs

/** What the run form starts with: a variant and, from "Continue with", an earlier result. */
interface FormStart {
  n: number;
  variantId: string;
  ref?: string;
}

const titleOf = (run: RunSummary) => run.plugin_label;
const detailOf = (run: RunSummary) =>
  run.variant_label === run.plugin_label ? "" : variantName(run.plugin_label, run.variant_label);
const bodyOf = (run: RunDetail) => (run.inputs ? { variant: run.variant, inputs: run.inputs } : null);

function Workspace({ logId, plugins }: { logId: string; plugins: ProMPlugin[] }) {
  const runs = usePluginRuns<RunSummary>(MODULE_ID, logId, (body: { variant: string }) => {
    const plugin = plugins.find((p) => p.variants.some((v) => v.id === body.variant));
    const variant = plugin?.variants.find((v) => v.id === body.variant);
    return plugin && variant
      ? { variant: variant.id, plugin_label: plugin.name, variant_label: variant.label, outputs: [] }
      : null;
  });
  // The first plugin that can run right away on the log, not one that waits for another's result.
  const [start, setStart] = useState<FormStart>(() => {
    const variants = plugins.flatMap((p) => p.variants);
    const ready = variants.find((v) => v.params.every((p) => p.role === "setting" || (p.role === "input" && p.kinds?.includes("log"))));
    return { n: 0, variantId: (ready ?? variants[0])?.id ?? "" };
  });
  const onContinue = useCallback(
    (variantId: string, ref: string) => setStart((s) => ({ n: s.n + 1, variantId, ref })),
    [],
  );
  const outputsOf = (run: RunDetail): PluginOutput[] =>
    run.outputs.map((o, i) => ({
      label: o.label,
      badge: KIND_LABEL[o.kind],
      views: o.view ? [o.view] : [],
      note: o.view ? undefined : "No preview.",
      download: o.stored ? (DOWNLOAD_LABEL[o.export_suffix ?? ""] ?? "Download") : undefined,
      footer: <ContinueWith plugins={plugins} output={o} onPick={(variantId) => onContinue(variantId, `${run.id}:${i}`)} />,
    }));
  return (
    <PluginWorkspace<RunSummary, RunDetail & RunSummary>
      runs={runs}
      form={<RunForm key={start.n} start={start} plugins={plugins} runs={runs} />}
      titleOf={titleOf}
      detailOf={detailOf}
      bodyOf={bodyOf}
      outputsOf={outputsOf}
      emptyText="Pick a ProM plugin and run it on this log. Start with the recommended ones: Inductive Miner, then alignments on its net."
    />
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
        return v ? [{ ...optionOf(p), value: v.id }] : [];
      }),
    [plugins, output],
  );
  if (next.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-2 border-t pt-3">
      <ArrowRight className="size-4 text-muted-foreground" aria-hidden />
      <span className="text-sm text-muted-foreground">
        {output.kind === "other" ? "Intermediate ProM result - process it further:" : "Continue with this result:"}
      </span>
      <SearchSelect
        label={`Continue with ${output.label}`}
        noun="fitting plugins"
        placeholder={`${next.length} fitting plugins…`}
        className="w-64 max-w-full"
        value=""
        options={next}
        onChange={onPick}
      />
    </div>
  );
}

/** ProM's help texts are written in HTML. */
const plainText = (html: string) =>
  html
    .replace(/<br\s*\/?>|<\/?p>/gi, "\n")
    .replace(/<\/?[a-z][^>]*>/gi, "")
    .trim();

const optionOf = (p: ProMPlugin) => ({
  value: p.name,
  label: p.name,
  group: p.group,
  hint: p.package,
  keywords: p.keywords?.join(" "),
});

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
      ? r.outputs.flatMap((o, i) =>
          fits(param, o)
            ? [
                {
                  value: `${r.id}:${i}`,
                  label: `${o.label} - ${r.plugin_label}, ${formatRelative(new Date(r.created_at * 1000).toISOString())}`,
                },
              ]
            : [],
        )
      : [],
  );
}

/** Settings at their defaults; inputs from *preferRef* if it fits, else this log, else the newest fitting result. */
function defaultInputs(params: Param[], runs: RunSummary[], preferRef?: string): InputValue[] {
  let preferUsed = false;
  return params.map((p) => {
    if (p.role === "setting" && p.setting) return { source: "value", value: settingDefault(p.setting) };
    // The handed-over result fills the first parameter it fits, and every Marking next to its net.
    if (
      preferRef &&
      (!preferUsed || p.java_type.endsWith(".Marking")) &&
      fittingResults(p, runs).some((x) => x.value === preferRef)
    ) {
      preferUsed = true;
      return { source: "result", ref: preferRef };
    }
    if (p.role === "input" && p.kinds?.includes("log")) return { source: "log" };
    return { source: "result", ref: "" };
  });
}

/** "Alpha Miner · Alpha plus" -> "Alpha plus" under the plugin "Alpha Miner". */
function variantName(plugin: string, label: string): string {
  return label.startsWith(`${plugin} · `) ? label.slice(plugin.length + 3) : label;
}

function RunForm({ start, plugins, runs }: { start: FormStart; plugins: ProMPlugin[]; runs: PluginRuns<RunSummary> }) {
  const [variantId, setVariantId] = useState(start.variantId);
  const found = useMemo(() => {
    for (const plugin of plugins) {
      const variant = plugin.variants.find((v) => v.id === variantId);
      if (variant) return { plugin, variant };
    }
    return null;
  }, [plugins, variantId]);
  const params = found?.variant.params ?? [];
  const [inputs, setInputs] = useState<InputValue[]>(() => defaultInputs(params, runs.runs, start.ref));
  const options = useMemo(() => plugins.map(optionOf), [plugins]);

  const pick = (id: string) => {
    const next = plugins.flatMap((p) => p.variants).find((v) => v.id === id);
    setVariantId(id);
    setInputs(defaultInputs(next?.params ?? [], runs.runs, start.ref));
  };

  const card = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!start.ref) return;
    scrollTo(card.current, "start");
    card.current?.focus({ preventScroll: true });
  }, [start.ref]);

  // No choice yet, or its run was deleted: the newest result that fits, also one that arrives later.
  const chosen = params.map((p, i): InputValue => {
    const v = inputs[i];
    if (v?.source !== "result") return v;
    const results = fittingResults(p, runs.runs);
    return results.some((x) => x.value === v.ref) ? v : { source: "result", ref: results[0]?.value ?? "" };
  });
  const missing = found
    ? params.filter((_, i) => chosen[i].source === "result" && !(chosen[i] as { ref: string }).ref).map((p) => p.name)
    : ["Plugin"];
  const setInput = (i: number, v: InputValue) => setInputs((xs) => xs.map((x, j) => (j === i ? v : x)));

  return (
    <div ref={card} tabIndex={-1} className="scroll-mt-4 rounded-[18px] outline-none">
      <PanelSection
        title="Run a ProM plugin"
        description={`${plugins.length} plugins available in the ProM engine`}
        contentClassName="space-y-4"
      >
        <PanelField label="Plugin" htmlFor="prom-plugin">
          <SearchSelect
            id="prom-plugin"
            label="Plugin"
            noun="plugins"
            placeholder="Choose a plugin…"
            value={found?.plugin.name ?? ""}
            options={options}
            onChange={(name) => pick(plugins.find((p) => p.name === name)?.variants[0]?.id ?? "")}
          />
          {found?.plugin.help && (
            <p className="text-xs whitespace-pre-line text-muted-foreground">{plainText(found.plugin.help)}</p>
          )}
          {found?.plugin.package && <p className="text-xs text-muted-foreground">ProM package: {found.plugin.package}</p>}
        </PanelField>

        {found && found.plugin.variants.length > 1 && (
          <div className="space-y-1.5">
            <SelectField
              label="Variant"
              className="w-full"
              value={variantId}
              options={found.plugin.variants.map((v) => ({
                value: v.id,
                label: variantName(found.plugin.name, v.label) + (v.needs_results ? " · needs earlier results" : ""),
              }))}
              onChange={pick}
            />
            <p className="text-xs text-muted-foreground">
              ProM offers this plugin for different inputs or algorithms. Variants that work on this log or a Petri net
              come first.
            </p>
          </div>
        )}

        {params.map((p, i) =>
          p.role === "setting" && p.setting ? (
            <SettingField
              key={`${variantId}-${i}`}
              label={p.name}
              setting={p.setting}
              value={(chosen[i] as { value?: unknown }).value}
              onChange={(value) => setInput(i, { source: "value", value })}
            />
          ) : (
            <InputPicker key={`${variantId}-${i}`} param={p} runs={runs.runs} value={chosen[i]} onChange={(v) => setInput(i, v)} />
          ),
        )}

        <RunButton
          busy={runs.busy}
          looking={runs.looking}
          missing={missing}
          onRun={() =>
            found &&
            runs.start(
              { variant: found.variant.id, inputs: chosen },
              {
                variant: found.variant.id,
                plugin_label: found.plugin.name,
                variant_label: found.variant.label,
                outputs: [],
              },
            )
          }
        />
      </PanelSection>
    </div>
  );
}

/** A plugin input: this log, or an earlier result that fits the parameter's type. */
function InputPicker({
  param,
  runs,
  value,
  onChange,
}: {
  param: Param;
  runs: RunSummary[];
  value: InputValue;
  onChange: (v: InputValue) => void;
}) {
  const acceptsLog = param.role === "input" && param.kinds?.includes("log");
  const options = [...(acceptsLog ? [{ value: "log", label: "This event log" }] : []), ...fittingResults(param, runs)];
  const label = `${param.name} *`;
  if (options.length === 0) {
    const kinds = [...new Set(param.kinds?.map((k) => KIND_LABEL[k] ?? k))].join(" / ");
    const typeName = param.type_label ?? (kinds || param.java_type);
    return (
      <PanelField label={label}>
        <p className="text-xs text-muted-foreground">
          Needs an earlier result of type “{typeName}”. Run a plugin that produces one first.
        </p>
      </PanelField>
    );
  }
  return (
    <SelectField
      label={label}
      className="w-full"
      placeholder="Choose an earlier result…"
      value={value.source === "log" ? "log" : value.source === "result" ? value.ref : ""}
      options={options}
      onChange={(v) => onChange(v === "log" ? { source: "log" } : { source: "result", ref: v })}
    />
  );
}

function humanize(name: string): string {
  if (/^[A-Z]{2,}[a-z]+$/.test(name)) return name; // an abbreviation: "IMf"
  const s = name.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/_/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1).toLowerCase();
}

function SettingField({
  label,
  setting,
  value,
  onChange,
}: {
  label: string;
  setting: Setting;
  value: unknown;
  onChange: (v: unknown) => void;
}) {
  const id = useId();
  switch (setting.type) {
    case "object": {
      const obj = (value ?? {}) as Record<string, unknown>;
      if (setting.fields.length === 0) return null;
      return (
        <fieldset className="min-w-0 space-y-3 rounded-md border p-3">
          <legend className="px-1 text-sm font-medium">{label}</legend>
          {setting.fields.map((f, i) => (
            <SettingField
              key={f.name ?? i}
              label={humanize(f.name ?? "")}
              setting={f}
              value={obj[f.name ?? ""]}
              onChange={(v) => onChange({ ...obj, [f.name ?? ""]: v })}
            />
          ))}
        </fieldset>
      );
    }
    case "boolean":
      return <SwitchField label={label} checked={Boolean(value)} onChange={onChange} />;
    case "enum":
      return (
        <SelectField
          label={label}
          className="w-full"
          value={String(value ?? "")}
          options={setting.options.map((o) => ({ value: o, label: humanize(o) }))}
          onChange={onChange}
        />
      );
    case "string":
      return (
        <PanelField label={label} htmlFor={id}>
          <Input id={id} value={String(value ?? "")} onChange={(e) => onChange(e.target.value)} />
        </PanelField>
      );
    default:
      return (
        <NumberField
          label={label}
          className="w-full"
          step={setting.type === "integer" ? 1 : undefined}
          value={Number(value ?? 0)}
          onCommit={onChange}
        />
      );
  }
}

// ---------------------------------------------------------------- the engine

function ExtensionsCard({ logId, plugins, engineUp }: { logId: string; plugins: ProMPlugin[]; engineUp: boolean }) {
  const ext = useExtensions(logId, engineUp);
  const { install, remove, restart } = useExtensionAction(logId);
  const data = ext.data;
  const countFor = (jar: string) => {
    const stem = jar.replace(/(-latest)?\.jar$/, "");
    return plugins.filter((p) => p.package === stem).length;
  };
  return (
    <PanelSection
      title="Plugin packages (administrators)"
      description="Add ProM plugins that do not ship with the engine: upload a plugin .jar, or a ProM package .zip (every .jar inside is added). Jars are Java code that runs with every user's data, so upload only what you trust. New jars load when the engine restarts."
      actions={
        <>
          <UploadButton
            accept=".jar,.zip"
            busy={install.isPending}
            disabled={!engineUp}
            onFile={(file) =>
              install.mutate(file, {
                onSuccess: (r) => toast.success(`Added ${r.installed.join(", ")}. Restart the engine to load it.`),
                onError: (e) => toast.error(e.message),
              })
            }
          >
            Upload .jar / .zip
          </UploadButton>
          <ConfirmButton
            size="sm"
            variant={data?.restart_needed ? "default" : "outline"}
            disabled={!engineUp || restart.isPending || data?.supervised === false}
            title="Restart the ProM engine?"
            description="This ends the running ProM jobs of all users and usually takes less than a minute. Results stay; the next run sends its inputs to the engine again."
            confirm="Restart"
            onConfirm={() =>
              restart.mutate(undefined, {
                onSuccess: () => toast.info("The ProM engine is restarting. This usually takes less than a minute."),
                onError: (e) => toast.error(e.message),
              })
            }
          >
            <RotateCw aria-hidden />
            Restart engine{data?.restart_needed ? " to load changes" : ""}
          </ConfirmButton>
        </>
      }
      contentClassName="space-y-3 text-sm"
    >
      {!data && ext.isError && (
        <PanelNotice tone="error">The packages could not be loaded: {ext.error.message}</PanelNotice>
      )}
      {data?.files.length === 0 && <p className="text-muted-foreground">No uploaded packages yet.</p>}
      {data && data.files.length > 0 && (
        <ul className="divide-y rounded-md border">
          {data.files.map((f) => (
            <li key={f.name} className="flex items-center gap-2 px-3 py-1.5">
              <span className="min-w-0 flex-1 truncate font-mono text-xs" title={f.name}>
                {f.name}
              </span>
              <span className="shrink-0 text-xs text-muted-foreground">{(f.size / 1024 / 1024).toFixed(1)} MB</span>
              {f.loaded ? (
                <Badge variant="secondary">{countFor(f.name)} plugins</Badge>
              ) : (
                <Badge variant="outline">loads after restart</Badge>
              )}
              <ConfirmButton
                size="icon-sm"
                variant="ghost"
                aria-label={`Remove ${f.name}`}
                disabled={remove.isPending}
                title={`Remove ${f.name}?`}
                description="Its plugins are gone for everyone after the next restart of the engine."
                confirm="Remove"
                onConfirm={() => remove.mutate(f.name, { onError: (e) => toast.error(e.message) })}
              >
                <Trash2 aria-hidden />
              </ConfirmButton>
            </li>
          ))}
        </ul>
      )}
      {data && data.disabled.length > 0 && (
        <PanelNotice tone="warning">
          The engine failed to start with these jars, so they were set aside: {data.disabled.join(", ")}. Upload a fixed
          version, or remove them from the engine&apos;s extensions/disabled folder.
        </PanelNotice>
      )}
      {data?.supervised === false && (
        <p className="text-xs text-muted-foreground">The engine runs without a supervisor; restart it by hand.</p>
      )}
    </PanelSection>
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
  const command = "overflow-x-auto rounded-md bg-muted/40 p-3 font-mono text-xs";
  return (
    <PanelSection
      title={
        <>
          <Server className="size-4" aria-hidden />
          {health.status === "auth-failed" ? "The ProM engine rejected the token" : "The ProM engine is not reachable"}
        </>
      }
      description="ProM plugins run in a separate Java 8 service. This page checks every few seconds and opens once it answers."
      contentClassName="space-y-3 text-sm"
    >
      {health.url && (
        <p>
          Engine URL: <span className="break-all font-mono text-xs">{health.url}</span>
        </p>
      )}
      {health.detail && <p className="text-xs text-muted-foreground">{health.detail}</p>}
      {health.status === "auth-failed" ? (
        <p>Set the same token in the module settings (or MATE_PROM_TOKEN) and in the engine&apos;s MATE_PROM_TOKEN.</p>
      ) : (
        <>
          <p>With Docker, add the profile to your .env and start the stack again:</p>
          <pre className={command}>COMPOSE_PROFILES=prom{"\n"}docker compose up -d prom</pre>
          <p>Without Docker (Java 8 required):</p>
          <pre className={command}>modules/prom_bridge/server/run-local.sh</pre>
        </>
      )}
    </PanelSection>
  );
}
