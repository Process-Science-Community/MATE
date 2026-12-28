"use client";

import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { AlertTriangle, Check, ChevronsUpDown, Info, Loader2 } from "lucide-react";

import { ErrorState } from "@/components/error-state";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Progress } from "@/components/ui/progress";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainReason } from "@/lib/format";
import { subscribeJob } from "@/lib/ws";

/**
 * The frame of a module's TSX panel. Every panel is
 *
 *   <PanelBody>
 *     <PanelToolbar> …fields… </PanelToolbar>
 *     <PanelSection title="…"> …result… </PanelSection>
 *   </PanelBody>
 *
 * so spacing, controls, headings and the loading / error states are the platform's
 * decision and look the same in every module. The top bar already shows the module's
 * name, description and guide: a panel does not repeat them.
 *
 * Dashboard cards have their own frame, `@/components/dashboards/kit`.
 */

/** Stacks the toolbar and the sections of a panel. */
export function PanelBody({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("flex min-w-0 flex-col gap-4", className)}>{children}</div>;
}

/** The row of controls above a result. `actions` (run, export) stay on the right. */
export function PanelToolbar({
  actions,
  className,
  children,
}: {
  actions?: ReactNode;
  className?: string;
  children?: ReactNode;
}) {
  return (
    <Card className="gap-0 py-4">
      <CardContent className={cn("flex flex-wrap items-start gap-x-4 gap-y-3 px-4 sm:px-6", className)}>
        {children}
        {/* pt-5.5 = a field's label row, so buttons line up with the inputs. */}
        {actions && <div className="flex flex-wrap items-center gap-2 sm:ml-auto sm:pt-5.5">{actions}</div>}
      </CardContent>
    </Card>
  );
}

/** Label, control and an optional hint. Pass `htmlFor` when the control has an id. */
export function PanelField({
  label,
  hint,
  htmlFor,
  className,
  children,
}: {
  label: ReactNode;
  hint?: ReactNode;
  htmlFor?: string;
  className?: string;
  children: ReactNode;
}) {
  return (
    <div className={cn("min-w-0 space-y-1.5", className)}>
      <Label htmlFor={htmlFor} className="text-xs text-muted-foreground">
        {label}
      </Label>
      {children}
      {hint && <p className="max-w-56 text-[11px] leading-snug text-muted-foreground">{hint}</p>}
    </div>
  );
}

export interface PanelOption<T extends string = string> {
  value: T;
  label: string;
}

export function SelectField<T extends string>({
  label,
  hint,
  value,
  options,
  onChange,
  placeholder,
  disabled,
  className = "w-44",
}: {
  label: string;
  hint?: ReactNode;
  value: T;
  options: readonly PanelOption<T>[];
  onChange: (value: T) => void;
  placeholder?: string;
  disabled?: boolean;
  /** Width of the control. */
  className?: string;
}) {
  const id = useId();
  return (
    <PanelField label={label} hint={hint} htmlFor={id}>
      {/* Inside a form Radix answers a value set from outside, as by saved settings, with "". */}
      <Select value={value} onValueChange={(v) => v && onChange(v as T)} disabled={disabled}>
        <SelectTrigger id={id} className={cn("max-w-full", className)}>
          <SelectValue placeholder={placeholder} />
        </SelectTrigger>
        <SelectContent>
          {options.map((o) => (
            <SelectItem key={o.value} value={o.value}>
              {o.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </PanelField>
  );
}

/**
 * Commits on blur or Enter, clamped to `min`/`max`, so a query does not refetch per keystroke.
 * What is shown is what was committed.
 */
export function NumberField({
  label,
  hint,
  value,
  min,
  max,
  step,
  onCommit,
  disabled,
  className = "w-28",
}: {
  label: string;
  hint?: ReactNode;
  value: number;
  min?: number;
  max?: number;
  /** Of the arrows. A whole one (1, 100) also rounds what is typed to whole numbers. */
  step?: number;
  onCommit: (value: number) => void;
  disabled?: boolean;
  /** Width of the control. */
  className?: string;
}) {
  const id = useId();
  const [draft, setDraft] = useState(String(value));
  useEffect(() => setDraft(String(value)), [value]);

  const commit = () => {
    const typed = Number(draft);
    if (draft.trim() === "" || !Number.isFinite(typed)) {
      setDraft(String(value));
      return;
    }
    const exact = Number.isInteger(step) ? Math.round(typed) : typed;
    const next = Math.min(max ?? Infinity, Math.max(min ?? -Infinity, exact));
    setDraft(String(next));
    if (next !== value) onCommit(next);
  };

  return (
    <PanelField label={label} hint={hint} htmlFor={id}>
      <Input
        id={id}
        type="number"
        className={cn("max-w-full", className)}
        value={draft}
        min={min}
        max={max}
        step={step}
        disabled={disabled}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === "Enter") commit();
        }}
      />
    </PanelField>
  );
}

export function SwitchField({
  label,
  hint,
  checked,
  onChange,
  disabled,
}: {
  label: string;
  hint?: ReactNode;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}) {
  const id = useId();
  return (
    <PanelField label={label} hint={hint} htmlFor={id}>
      <div className="flex h-9 items-center">
        <Switch id={id} checked={checked} onCheckedChange={onChange} disabled={disabled} />
      </div>
    </PanelField>
  );
}

/** A dropdown of checkboxes. `min` options always stay selected. */
export function MultiSelectField<T extends string>({
  label,
  hint,
  noun,
  values,
  options,
  onChange,
  min = 1,
  className = "w-64",
}: {
  label: string;
  hint?: ReactNode;
  /** Plural, for the closed state: "3 metrics". */
  noun: string;
  values: readonly T[];
  options: readonly PanelOption<T>[];
  onChange: (values: T[]) => void;
  min?: number;
  className?: string;
}) {
  const id = useId();
  const summary =
    values.length === 1
      ? (options.find((o) => o.value === values[0])?.label ?? values[0])
      : `${values.length} ${noun}`;
  const toggle = (value: T) => {
    if (!values.includes(value)) onChange([...values, value]);
    else if (values.length > min) onChange(values.filter((v) => v !== value));
  };
  return (
    <PanelField label={label} hint={hint} htmlFor={id}>
      <Popover>
        <PopoverTrigger asChild>
          <Button
            id={id}
            variant="outline"
            aria-label={`${label}: ${summary}`}
            className={cn("max-w-full justify-between font-normal", className)}
          >
            <span className="truncate">{summary}</span>
            <ChevronsUpDown className="size-4 shrink-0 opacity-50" aria-hidden />
          </Button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-64 p-1">
          <div role="group" aria-label={label} className="max-h-72 overflow-y-auto">
            {options.map((o) => {
              const on = values.includes(o.value);
              return (
                <button
                  key={o.value}
                  type="button"
                  role="checkbox"
                  aria-checked={on}
                  onClick={() => toggle(o.value)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-left text-sm outline-none hover:bg-accent focus-visible:bg-accent",
                    on && "font-medium",
                  )}
                >
                  <Check className={cn("size-4 shrink-0", !on && "opacity-0")} aria-hidden />
                  <span className="truncate">{o.label}</span>
                </button>
              );
            })}
          </div>
        </PopoverContent>
      </Popover>
    </PanelField>
  );
}

/** A titled card holding one result: a chart, a table, a form. */
export function PanelSection({
  title,
  hint,
  description,
  actions,
  className,
  contentClassName,
  children,
}: {
  title?: ReactNode;
  /** An `InfoHint` next to the title. */
  hint?: ReactNode;
  description?: ReactNode;
  /** Right of the title: a legend, a switch, an export button. */
  actions?: ReactNode;
  className?: string;
  /** Give a chart its height here, e.g. `h-80`. */
  contentClassName?: string;
  children: ReactNode;
}) {
  return (
    <Card className={cn("min-w-0 gap-3 py-5", className)}>
      {(title || actions) && (
        <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2 px-4 sm:px-6">
          <div className="min-w-0 space-y-1">
            {title && (
              <h2 className="flex items-center gap-1.5 text-sm font-semibold">
                {title}
                {hint}
              </h2>
            )}
            {description && (
              <p className="max-w-prose text-xs text-muted-foreground">{description}</p>
            )}
          </div>
          {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
        </div>
      )}
      <CardContent className={cn("min-w-0 px-4 sm:px-6", contentClassName)}>{children}</CardContent>
    </Card>
  );
}

/** A form on the left, its results on the right; stacked below `xl`. */
export function PanelSplit({ aside, children }: { aside: ReactNode; children: ReactNode }) {
  return (
    <div className="grid items-start gap-4 xl:grid-cols-[minmax(320px,400px)_minmax(0,1fr)]">
      <div className="min-w-0">{aside}</div>
      <div className="flex min-w-0 flex-col gap-4">{children}</div>
    </div>
  );
}

export { PanelLoading } from "@/components/skeletons";

/** A failed request: the server's reason in plain words, and a retry. */
export function PanelError({
  error,
  what,
  onRetry,
}: {
  error: unknown;
  /** What was being loaded, as it reads in a sentence: "the drift results". */
  what: string;
  onRetry?: () => void;
}) {
  return (
    <Card>
      <CardContent>
        <ErrorState error={error} what={what} onRetry={onRetry} back={null} />
      </CardContent>
    </Card>
  );
}

/** One line the reader needs next to the result: a limit, a warning. */
export function PanelNotice({
  tone = "info",
  busy = false,
  children,
}: {
  tone?: "info" | "warning" | "error";
  busy?: boolean;
  children: ReactNode;
}) {
  const Icon = busy ? Loader2 : tone === "info" ? Info : AlertTriangle;
  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      className={cn(
        "flex items-start gap-2 rounded-md border px-3 py-2 text-sm",
        tone === "info" && "bg-muted/40 text-muted-foreground",
        tone === "warning" && "border-amber-500/40 bg-amber-500/10",
        tone === "error" && "border-destructive/40 bg-destructive/5 text-destructive",
      )}
    >
      <Icon className={cn("mt-0.5 size-4 shrink-0", busy && "animate-spin")} aria-hidden />
      <div className="min-w-0 break-words">{children}</div>
    </div>
  );
}

/** The reason `usePanelJob` gives for a job that was stopped, not one that failed. */
export const CANCELLED = "cancelled";

const IDLE = { jobId: null, percent: null, message: null };

export interface PanelJob {
  /** Follow this job; `null` stops following. */
  follow: (jobId: string | null) => void;
  jobId: string | null;
  /** 0–100, or `null` while the job reports no progress. */
  percent: number | null;
  message: string | null;
  /** `resume` has no answer yet: a job may be going on, so nothing may start another one. */
  looking: boolean;
}

/**
 * Follows one platform job. `onDone` gets whether it succeeded and, if not, the reason; it is
 * called once per followed job, also when the job had ended before it was followed.
 *
 * `resume` finds the job again after a reload: the newest one of this type
 * (`module.<id>.<route path>`, e.g. `module.pcomp.bootstrap-test`) that still waits or runs, for `logId` when given.
 * Until then `looking` is true: disable the button that starts the job with it.
 */
export function usePanelJob(
  onDone: (ok: boolean, error?: string) => void,
  resume?: { type: string; logId?: string },
): PanelJob {
  const [state, setState] = useState<Omit<PanelJob, "follow" | "looking">>(IDLE);
  const done = useRef(onDone);
  useEffect(() => {
    done.current = onDone;
  }, [onDone]);

  const resumeType = resume?.type;
  const resumeLog = resume?.logId;
  // Which question has been answered, so a change of log asks again.
  const question = resumeType && `${resumeType} ${resumeLog ?? ""}`;
  const [answered, setAnswered] = useState<string | undefined>();
  useEffect(() => {
    if (!resumeType) return;
    let gone = false;
    api<{ id: string; status: string; payload_json: { log_id?: string } | null }[]>(
      `/api/v1/jobs?type=${encodeURIComponent(resumeType)}&limit=50`,
    ).then(
      (jobs) => {
        const live = jobs.find(
          (j) =>
            (j.status === "queued" || j.status === "running") &&
            (!resumeLog || j.payload_json?.log_id === resumeLog),
        );
        if (gone) return;
        setAnswered(question);
        // Not over a job that is followed already.
        if (live) setState((s) => (s.jobId ? s : { ...IDLE, jobId: live.id }));
      },
      // Without the list the panel works, it only does not show the running job.
      () => {
        if (!gone) setAnswered(question);
      },
    );
    return () => {
      gone = true;
    };
  }, [resumeType, resumeLog, question]);

  const { jobId } = state;
  useEffect(() => {
    if (!jobId) return;
    // Events that were already on their way when the panel left or turned to another job.
    let over = false;
    const sub = subscribeJob(jobId, (env) => {
      if (over) return;
      const p = env.payload as {
        current?: number;
        progress_current?: number;
        total?: number | null;
        progress_total?: number | null;
        message?: string | null;
        error?: string | null;
      };
      if (env.topic === "job.progress" || env.topic === "job.snapshot") {
        const total = p.total ?? p.progress_total;
        const current = p.current ?? p.progress_current ?? 0;
        const percent = total ? Math.min(100, (current / total) * 100) : null;
        setState((s) => ({ ...s, percent, message: p.message ?? s.message }));
        return;
      }
      const ok = env.topic === "job.completed";
      if (!ok && env.topic !== "job.failed" && env.topic !== "job.cancelled") return;
      over = true;
      setState(IDLE);
      const reason = p.error ? plainReason(p.error) : env.topic === "job.cancelled" ? CANCELLED : undefined;
      done.current(ok, ok ? undefined : reason);
    });
    return () => {
      over = true;
      sub.close();
    };
  }, [jobId]);

  const [follow] = useState(() => (id: string | null) => setState({ ...IDLE, jobId: id }));
  return { ...state, follow, looking: answered !== question };
}

/** Progress of a job started from the panel. */
export function PanelProgress({ percent, message }: Pick<PanelJob, "percent" | "message">) {
  return (
    <div role="status" className="space-y-1.5">
      <div className="flex items-center justify-between gap-3 text-xs text-muted-foreground">
        <span className="min-w-0 truncate">{message || "Working…"}</span>
        {percent != null && <span className="tabular-nums">{Math.round(percent)} %</span>}
      </div>
      <Progress value={percent ?? undefined} className={cn("h-1.5", percent == null && "animate-pulse")} />
    </div>
  );
}
