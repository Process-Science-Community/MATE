"use client";

import { useEffect, useMemo } from "react";

import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

import type { JsonSchema, OcelOption, OcelOptions } from "./api";

/**
 * Renders a plugin's `PluginInput` (a pydantic model's JSON schema) as a form.
 *
 * Covers what Ocelescope plugins use: primitives, `Literal`/enum, lists,
 * optional (`T | None`), nested models, unions of models, and the
 * Ocelescope field helpers `OCEL_FIELD`, `SLIDER_FIELD`, `CODE_FIELD`/`SQL_FIELD`
 * and `COMPUTED_SELECTION`. Anything else falls back to a JSON editor, so no
 * plugin is unusable because of an exotic field type.
 */

type Value = Record<string, unknown>;

export interface FormContext {
  root: JsonSchema;
  options: OcelOptions | undefined;
  computed: Record<string, string[]>;
  computedLoading: boolean;
}

// ---------------------------------------------------------------- schema helpers

export function resolve(schema: JsonSchema, root: JsonSchema): JsonSchema {
  let s = schema;
  for (let i = 0; s.$ref && i < 20; i++) {
    const name = s.$ref.split("/").pop() ?? "";
    const target = root.$defs?.[name];
    if (!target) break;
    const { $ref: _ref, ...rest } = s;
    s = { ...target, ...rest };
  }
  if (s.allOf?.length === 1) {
    const { allOf, ...rest } = s;
    s = { ...resolve(allOf[0], root), ...rest };
  }
  return s;
}

/** `T | None` -> T (plus whether null was allowed). */
function unwrapNullable(s: JsonSchema, root: JsonSchema): { schema: JsonSchema; nullable: boolean } {
  const variants = s.anyOf ?? s.oneOf;
  if (!variants) return { schema: s, nullable: false };
  const nonNull = variants.filter((v) => resolve(v, root).type !== "null");
  if (nonNull.length === variants.length) return { schema: s, nullable: false };
  const { anyOf: _a, oneOf: _o, ...rest } = s;
  if (nonNull.length === 1) return { schema: { ...resolve(nonNull[0], root), ...rest }, nullable: true };
  return { schema: { ...rest, anyOf: nonNull }, nullable: true };
}

function typeOf(s: JsonSchema): string | undefined {
  return Array.isArray(s.type) ? s.type.find((t) => t !== "null") : s.type;
}

/** Initial values from the schema defaults (recursively for nested models). */
export function defaultsFor(schema: JsonSchema | null, root: JsonSchema): Value {
  if (!schema) return {};
  const s = resolve(schema, root);
  const out: Value = {};
  for (const [key, prop] of Object.entries(s.properties ?? {})) {
    const p = resolve(prop, root);
    if (p.default !== undefined) out[key] = p.default;
    else if (typeOf(p) === "object" && p.properties) out[key] = defaultsFor(p, root);
  }
  return out;
}

/** Every field name some COMPUTED_SELECTION depends on. */
export function dependencyFields(schema: JsonSchema | null): string[] {
  const out = new Set<string>();
  const walk = (s: unknown) => {
    if (!s || typeof s !== "object") return;
    const meta = (s as JsonSchema)["x-ui-meta"];
    if (meta?.type === "computed_select") meta.dependsOn.forEach((d) => out.add(d));
    Object.values(s).forEach(walk);
  };
  walk(schema);
  return [...out];
}

/** Required keys still empty - the Run button stays disabled until these are set. */
export function missingRequired(schema: JsonSchema | null, root: JsonSchema, value: Value): string[] {
  if (!schema) return [];
  const s = resolve(schema, root);
  const missing: string[] = [];
  for (const key of s.required ?? []) {
    const v = value[key];
    const prop = resolve(s.properties?.[key] ?? {}, root);
    if (v === undefined || v === null || v === "") missing.push(prop.title ?? key);
    else if (Array.isArray(v) && v.length === 0 && typeOf(prop) === "array" && prop["x-ui-meta"]) {
      missing.push(prop.title ?? key);
    }
  }
  return missing;
}

// ---------------------------------------------------------------- form

export function ConfigForm({
  schema,
  value,
  onChange,
  ctx,
}: {
  schema: JsonSchema;
  value: Value;
  onChange: (next: Value) => void;
  ctx: FormContext;
}) {
  const s = resolve(schema, ctx.root);
  const props = Object.entries(s.properties ?? {});
  if (props.length === 0) {
    return <p className="text-sm text-muted-foreground">This method has no settings.</p>;
  }
  return (
    <div className="space-y-4">
      {props.map(([key, prop]) => (
        <Field
          key={key}
          name={key}
          schema={prop}
          required={(s.required ?? []).includes(key)}
          value={value[key]}
          onChange={(v) => onChange({ ...value, [key]: v })}
          ctx={ctx}
        />
      ))}
    </div>
  );
}

function FieldShell({
  id,
  label,
  description,
  required,
  children,
}: {
  id: string;
  label: string;
  description?: string;
  required?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id} className="text-sm">
        {label}
        {required && <span className="ml-0.5 text-destructive">*</span>}
      </Label>
      {children}
      {description && <p className="text-xs text-muted-foreground">{description}</p>}
    </div>
  );
}

const inputCls =
  "h-9 w-full rounded-md border bg-background px-3 text-sm shadow-xs outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";

function Field({
  name,
  schema,
  required,
  value,
  onChange,
  ctx,
}: {
  name: string;
  schema: JsonSchema;
  required: boolean;
  value: unknown;
  onChange: (v: unknown) => void;
  ctx: FormContext;
}) {
  const base = resolve(schema, ctx.root);
  const { schema: s, nullable } = unwrapNullable(base, ctx.root);
  const id = `ocs-${name}`;
  const label = s.title ?? base.title ?? name;
  const description = s.description ?? base.description;
  const meta = s["x-ui-meta"] ?? base["x-ui-meta"];
  const shell = (child: React.ReactNode) => (
    <FieldShell id={id} label={label} description={description} required={required && !nullable}>
      {child}
    </FieldShell>
  );

  if (meta?.type === "ocel") {
    if (meta.field_type === "time_frame") return shell(<JsonField id={id} value={value} onChange={onChange} />);
    const kind = meta.field_type as keyof OcelOptions;
    const opts = (ctx.options?.[kind] as OcelOption[] | undefined) ?? [];
    return shell(
      <OcelSelect
        id={id}
        options={opts}
        loading={!ctx.options}
        multi={typeOf(s) === "array"}
        value={value}
        defaultFrequency={meta.default_frequency ?? null}
        onChange={onChange}
      />,
    );
  }
  if (meta?.type === "slider") {
    const step = meta.step ?? (typeOf(s) === "integer" ? 1 : (meta.max - meta.min) / 100);
    const v = typeof value === "number" ? value : meta.min;
    return shell(
      <div className="flex items-center gap-3">
        <Slider
          id={id}
          min={meta.min}
          max={meta.max}
          step={step}
          value={[v]}
          onValueChange={([n]) => onChange(n)}
          className="flex-1"
        />
        <span className="w-14 text-right font-mono text-xs tabular-nums">{fmt(v)}</span>
      </div>,
    );
  }
  if (meta?.type === "code") {
    return shell(
      <textarea
        id={id}
        className={`${inputCls} h-32 py-2 font-mono text-xs`}
        spellCheck={false}
        value={typeof value === "string" ? value : ""}
        onChange={(e) => onChange(e.target.value)}
      />,
    );
  }
  if (meta?.type === "computed_select") {
    const opts = ctx.computed[meta.provider] ?? [];
    const multi = typeOf(s) === "array";
    return shell(
      <OcelSelect
        id={id}
        options={opts.map((o) => ({ value: o, share: 1 }))}
        loading={ctx.computedLoading && opts.length === 0}
        multi={multi}
        value={value}
        defaultFrequency={null}
        onChange={onChange}
      />,
    );
  }

  const variants = s.anyOf ?? s.oneOf;
  if (variants && variants.length > 1) {
    return shell(<UnionField id={id} variants={variants} value={value} onChange={onChange} ctx={ctx} />);
  }

  if (s.enum || s.const !== undefined) {
    const values = s.enum ?? [s.const];
    return shell(
      <Select value={value === undefined || value === null ? "" : String(value)} onValueChange={(v) => onChange(values.find((x) => String(x) === v))}>
        <SelectTrigger id={id} className="w-full">
          <SelectValue placeholder="Choose…" />
        </SelectTrigger>
        <SelectContent>
          {values.map((x) => (
            <SelectItem key={String(x)} value={String(x)}>
              {String(x)}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>,
    );
  }

  const t = typeOf(s);
  if (t === "boolean") {
    return shell(<Switch id={id} checked={Boolean(value)} onCheckedChange={(c) => onChange(c)} />);
  }
  if (t === "integer" || t === "number") {
    return shell(
      <input
        id={id}
        type="number"
        className={inputCls}
        min={s.minimum ?? s.exclusiveMinimum}
        max={s.maximum ?? s.exclusiveMaximum}
        step={t === "integer" ? 1 : "any"}
        value={typeof value === "number" ? value : ""}
        onChange={(e) => {
          const raw = e.target.value;
          onChange(raw === "" ? (nullable ? null : undefined) : t === "integer" ? parseInt(raw, 10) : parseFloat(raw));
        }}
      />,
    );
  }
  if (t === "string") {
    return shell(
      <input
        id={id}
        className={inputCls}
        value={typeof value === "string" ? value : ""}
        onChange={(e) => onChange(e.target.value === "" && nullable ? null : e.target.value)}
      />,
    );
  }
  if (t === "array") {
    const items = resolve(s.items ?? {}, ctx.root);
    if (items.enum) {
      return shell(
        <OcelSelect
          id={id}
          options={items.enum.map((x) => ({ value: String(x), share: 1 }))}
          loading={false}
          multi
          value={value}
          defaultFrequency={null}
          onChange={onChange}
        />,
      );
    }
    if (["string", "number", "integer"].includes(typeOf(items) ?? "")) {
      const list = Array.isArray(value) ? value : [];
      return shell(
        <input
          id={id}
          className={inputCls}
          placeholder="Comma-separated values"
          value={list.join(", ")}
          onChange={(e) => {
            const parts = e.target.value.split(",").map((x) => x.trim()).filter(Boolean);
            onChange(typeOf(items) === "string" ? parts : parts.map(Number).filter((n) => !Number.isNaN(n)));
          }}
        />,
      );
    }
  }
  if (t === "object" && s.properties) {
    return (
      <fieldset className="space-y-3 rounded-md border p-3">
        <legend className="px-1 text-sm font-medium">{label}</legend>
        <ConfigForm
          schema={s}
          value={(value as Value) ?? {}}
          onChange={(v) => onChange(v)}
          ctx={ctx}
        />
      </fieldset>
    );
  }
  return shell(<JsonField id={id} value={value} onChange={onChange} />);
}

function fmt(n: number): string {
  return Number.isInteger(n) ? String(n) : n.toFixed(2);
}

/** A union of models: pick the variant by its title, then fill its fields. */
function UnionField({
  id,
  variants,
  value,
  onChange,
  ctx,
}: {
  id: string;
  variants: JsonSchema[];
  value: unknown;
  onChange: (v: unknown) => void;
  ctx: FormContext;
}) {
  const resolved = variants.map((v) => resolve(v, ctx.root));
  const keysOf = (s: JsonSchema) => Object.keys(s.properties ?? {});
  const current = (value ?? {}) as Value;
  // The variant whose fields best match the current value.
  const active = useMemo(() => {
    let best = 0;
    let bestScore = -1;
    resolved.forEach((s, i) => {
      const score = keysOf(s).filter((k) => k in current).length;
      if (score > bestScore) {
        best = i;
        bestScore = score;
      }
    });
    return best;
  }, [resolved, current]);

  useEffect(() => {
    if (value === undefined && resolved[0]) onChange(defaultsFor(resolved[0], ctx.root));
  }, [value, resolved, ctx.root, onChange]);

  const sel = resolved[active];
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap gap-1.5" id={id} role="radiogroup">
        {resolved.map((s, i) => (
          <Button
            key={i}
            type="button"
            size="sm"
            variant={i === active ? "default" : "outline"}
            role="radio"
            aria-checked={i === active}
            onClick={() => onChange(defaultsFor(s, ctx.root))}
          >
            {s.title ?? `Option ${i + 1}`}
          </Button>
        ))}
      </div>
      {sel && typeOf(sel) === "object" ? (
        <div className="rounded-md border p-3">
          <ConfigForm schema={sel} value={current} onChange={onChange} ctx={ctx} />
        </div>
      ) : (
        <JsonField id={`${id}-json`} value={value} onChange={onChange} />
      )}
    </div>
  );
}

/** Pick one or several values from a list (object types, activities, provider options...). */
function OcelSelect({
  id,
  options,
  loading,
  multi,
  value,
  defaultFrequency,
  onChange,
}: {
  id: string;
  options: OcelOption[];
  loading: boolean;
  multi: boolean;
  value: unknown;
  defaultFrequency: number | null;
  onChange: (v: unknown) => void;
}) {
  // Preselect by frequency: the most frequent values that together cover
  // `defaultFrequency` of all occurrences (1 = everything).
  useEffect(() => {
    if (!multi || value !== undefined || options.length === 0 || defaultFrequency === null) return;
    const sorted = [...options].sort((a, b) => b.share - a.share);
    const picked: string[] = [];
    let covered = 0;
    for (const o of sorted) {
      if (covered >= defaultFrequency - 1e-9) break;
      picked.push(o.value);
      covered += o.share;
    }
    onChange(options.map((o) => o.value).filter((v) => picked.includes(v)));
  }, [multi, value, options, defaultFrequency, onChange]);

  if (loading) return <p className="text-xs text-muted-foreground">Loading choices…</p>;
  if (options.length === 0) return <p className="text-xs text-muted-foreground">No choices for this log.</p>;

  if (!multi) {
    return (
      <Select value={typeof value === "string" ? value : ""} onValueChange={(v) => onChange(v)}>
        <SelectTrigger id={id} className="w-full">
          <SelectValue placeholder="Choose…" />
        </SelectTrigger>
        <SelectContent>
          {options.map((o) => (
            <SelectItem key={o.value} value={o.value}>
              {o.value}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    );
  }
  const selected = new Set(Array.isArray(value) ? value.map(String) : []);
  const toggle = (v: string) => {
    const next = new Set(selected);
    if (next.has(v)) next.delete(v);
    else next.add(v);
    onChange(options.map((o) => o.value).filter((x) => next.has(x)));
  };
  return (
    <div className="space-y-1.5" id={id}>
      <div className="flex items-center gap-2 text-xs text-muted-foreground">
        <span>
          {selected.size} of {options.length} selected
        </span>
        <button type="button" className="cursor-pointer underline-offset-2 hover:underline" onClick={() => onChange(options.map((o) => o.value))}>
          All
        </button>
        <button type="button" className="cursor-pointer underline-offset-2 hover:underline" onClick={() => onChange([])}>
          None
        </button>
      </div>
      <div className="max-h-44 space-y-0.5 overflow-y-auto rounded-md border p-1.5">
        {options.map((o) => (
          <label key={o.value} className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1 text-sm hover:bg-muted">
            <input type="checkbox" checked={selected.has(o.value)} onChange={() => toggle(o.value)} />
            <span className="truncate">{o.value}</span>
          </label>
        ))}
      </div>
    </div>
  );
}

/** Raw JSON editor - the fallback for field types the form does not know. */
function JsonField({ id, value, onChange }: { id: string; value: unknown; onChange: (v: unknown) => void }) {
  const text = value === undefined ? "" : JSON.stringify(value, null, 2);
  return (
    <textarea
      id={id}
      key={text}
      className={`${inputCls} h-24 py-2 font-mono text-xs`}
      spellCheck={false}
      defaultValue={text}
      placeholder="JSON value"
      onBlur={(e) => {
        const raw = e.target.value.trim();
        if (raw === "") return onChange(undefined);
        try {
          onChange(JSON.parse(raw));
        } catch {
          e.target.setCustomValidity("Not valid JSON");
          e.target.reportValidity();
        }
      }}
      onInput={(e) => (e.target as HTMLTextAreaElement).setCustomValidity("")}
    />
  );
}
