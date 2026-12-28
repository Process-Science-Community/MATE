"use client";

import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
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
  /** Why a provider has no choices, by its name. */
  computedErrors: Record<string, string>;
  /** Why none has: the request failed. */
  computedError?: string;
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

/**
 * Initial values: the schema's defaults, else what the control shows untouched.
 * Every field gets its key, `undefined` if it is empty: the keys tell which model of a union is chosen.
 */
export function defaultsFor(schema: JsonSchema | null, root: JsonSchema): Value {
  if (!schema) return {};
  const s = resolve(schema, root);
  const required = s.required ?? [];
  const out: Value = {};
  for (const [key, prop] of Object.entries(s.properties ?? {})) {
    const p = resolve(prop, root);
    const meta = p["x-ui-meta"];
    if (p.default !== undefined) out[key] = p.default;
    else if (p.const !== undefined) out[key] = p.const;
    else if (typeOf(p) === "object" && p.properties) out[key] = defaultsFor(p, root);
    else if (required.includes(key) && meta?.type === "slider") out[key] = meta.min;
    else if (required.includes(key) && typeOf(p) === "boolean") out[key] = false;
    else out[key] = undefined;
  }
  return out;
}

/** The index of the union's model that *value* belongs to: the one that shares most fields with it. */
export function activeVariant(variants: JsonSchema[], value: Value, root: JsonSchema): number {
  const scores = variants.map((variant) => {
    const props = resolve(variant, root).properties ?? {};
    const shared = Object.keys(props).filter((k) => k in value);
    const other = shared.some((k) => {
      const fixed = resolve(props[k], root).const;
      return fixed !== undefined && fixed !== value[k];
    });
    return other ? -Infinity : 2 * shared.length - Object.keys(props).length;
  });
  return Math.max(0, scores.indexOf(Math.max(...scores)));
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

/** Required fields still empty, also in nested models - the Run button stays disabled until these are set. */
export function missingRequired(schema: JsonSchema | null, root: JsonSchema, value: Value): string[] {
  if (!schema) return [];
  const s = resolve(schema, root);
  return Object.entries(s.properties ?? {}).flatMap(([key, raw]) => {
    const { schema: prop, nullable } = unwrapNullable(resolve(raw, root), root);
    const v = value[key];
    const empty =
      v === undefined ||
      (v === null && !nullable) ||
      v === "" ||
      (Array.isArray(v) && v.length === 0 && typeOf(prop) === "array" && prop["x-ui-meta"] !== undefined);
    if (empty) return s.required?.includes(key) ? [prop.title ?? key] : [];
    if (v === null || typeof v !== "object" || Array.isArray(v)) return [];
    const variants = prop.anyOf ?? prop.oneOf;
    const model = variants ? variants[activeVariant(variants, v as Value, root)] : prop;
    return missingRequired(model, root, v as Value);
  });
}

// ---------------------------------------------------------------- form

export function ConfigForm({
  schema,
  value,
  onChange,
  ctx,
  path = "ocs",
}: {
  schema: JsonSchema;
  value: Value;
  onChange: (next: Value) => void;
  ctx: FormContext;
  /** Prefix of the field ids: nested models may repeat a field name. */
  path?: string;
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
          id={`${path}-${key}`}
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
      <Label htmlFor={id} className="text-xs text-muted-foreground">
        {label}
        {required && <span className="ml-0.5 text-destructive">*</span>}
      </Label>
      {children}
      {description && <p className="text-xs text-muted-foreground">{description}</p>}
    </div>
  );
}

const areaCls =
  "w-full rounded-md border border-input bg-transparent px-3 py-2 font-mono text-xs shadow-xs outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 dark:bg-input/30";

function Field({
  id,
  name,
  schema,
  required,
  value,
  onChange,
  ctx,
}: {
  id: string;
  name: string;
  schema: JsonSchema;
  required: boolean;
  value: unknown;
  onChange: (v: unknown) => void;
  ctx: FormContext;
}) {
  const base = resolve(schema, ctx.root);
  const { schema: s, nullable } = unwrapNullable(base, ctx.root);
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
        label={label}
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
          aria-label={label}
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
        className={`${areaCls} h-32`}
        spellCheck={false}
        value={typeof value === "string" ? value : ""}
        onChange={(e) => onChange(e.target.value)}
      />,
    );
  }
  if (meta?.type === "computed_select") {
    const opts = ctx.computed[meta.provider] ?? [];
    const multi = typeOf(s) === "array";
    const failed = ctx.computedError ?? ctx.computedErrors[meta.provider];
    if (failed && opts.length === 0 && !ctx.computedLoading) {
      return shell(<p className="text-xs text-destructive">The plugin could not list the choices: {failed}</p>);
    }
    return shell(
      <OcelSelect
        id={id}
        label={label}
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
      <Input
        id={id}
        type="number"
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
      <Input
        id={id}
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
          label={label}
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
      return shell(<ListField id={id} numeric={typeOf(items) !== "string"} value={value} onChange={onChange} />);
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
          path={id}
        />
      </fieldset>
    );
  }
  return shell(<JsonField id={id} value={value} onChange={onChange} />);
}

function fmt(n: number): string {
  return Number.isInteger(n) ? String(n) : n.toFixed(2);
}

/** Comma-separated values. Keeps what is typed, so the comma before the next value stays. */
function ListField({
  id,
  numeric,
  value,
  onChange,
}: {
  id: string;
  numeric: boolean;
  value: unknown;
  onChange: (v: unknown) => void;
}) {
  const [text, setText] = useState(() => (Array.isArray(value) ? value.join(", ") : ""));
  return (
    <Input
      id={id}
      placeholder="Comma-separated values"
      value={text}
      onChange={(e) => {
        setText(e.target.value);
        const parts = e.target.value.split(",").map((x) => x.trim()).filter(Boolean);
        onChange(numeric ? parts.map(Number).filter((n) => !Number.isNaN(n)) : parts);
      }}
    />
  );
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
  const current = (value ?? {}) as Value;
  const active = activeVariant(variants, current, ctx.root);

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
          <ConfigForm key={active} schema={sel} value={current} onChange={onChange} ctx={ctx} path={id} />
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
  label,
  options,
  loading,
  multi,
  value,
  defaultFrequency,
  onChange,
}: {
  id: string;
  label: string;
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

  // A choice the list no longer offers, as when the field it depends on changed, would be sent unseen.
  useEffect(() => {
    if (loading || value === undefined || value === null) return;
    const offered = (v: unknown) => options.some((o) => o.value === String(v));
    if (!Array.isArray(value)) {
      if (!offered(value)) onChange(undefined);
    } else if (!value.every(offered)) onChange(value.filter(offered));
  }, [loading, value, options, onChange]);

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
  const selected = Array.isArray(value) ? value.map(String) : [];
  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-2 text-xs text-muted-foreground">
        <span>
          {options.filter((o) => selected.includes(o.value)).length} of {options.length} selected
        </span>
        <button type="button" className="cursor-pointer underline-offset-2 hover:underline" onClick={() => onChange(options.map((o) => o.value))}>
          All
        </button>
        <button type="button" className="cursor-pointer underline-offset-2 hover:underline" onClick={() => onChange([])}>
          None
        </button>
      </div>
      <CheckList
        id={id}
        label={label}
        options={options.map((o) => ({ value: o.value, label: o.value }))}
        selected={selected}
        onChange={onChange}
      />
    </div>
  );
}

/** Checkboxes in a box that scrolls. Reports the chosen values in the order of `options`. */
export function CheckList({
  id,
  label,
  options,
  selected,
  onChange,
}: {
  id?: string;
  label: string;
  options: { value: string; label: string }[];
  selected: string[];
  onChange: (values: string[]) => void;
}) {
  const on = new Set(selected);
  return (
    <div id={id} role="group" aria-label={label} className="max-h-44 space-y-0.5 overflow-y-auto rounded-md border p-1.5">
      {options.map((o) => (
        <label key={o.value} className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1 text-sm hover:bg-muted">
          <input
            type="checkbox"
            className="accent-primary"
            checked={on.has(o.value)}
            onChange={(e) =>
              onChange(options.map((x) => x.value).filter((v) => (v === o.value ? e.target.checked : on.has(v))))
            }
          />
          <span className="truncate" title={o.label}>
            {o.label}
          </span>
        </label>
      ))}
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
      className={`${areaCls} h-24`}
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
