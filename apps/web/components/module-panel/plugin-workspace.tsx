"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, CircleAlert, Download, Loader2, Play, RotateCcw, Square, Trash2, Upload } from "lucide-react";
import { toast } from "sonner";

import { EmptyState } from "@/components/empty-state";
import {
  PanelError,
  PanelLoading,
  PanelNotice,
  PanelProgress,
  PanelSection,
  PanelSplit,
  CANCELLED,
  usePanelJob,
  type PanelJob,
} from "@/components/module-panel";
import { PluginView, SourceText, type PluginViewData } from "@/components/module-panel/plugin-views";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ApiError, api, errorFromResponse, rawFetch } from "@/lib/api";
import { cn } from "@/lib/cn";
import { saveBlob } from "@/lib/download";
import { formatDuration, formatRelative } from "@/lib/format";

/**
 * The page of a module that runs third-party plugins (Ocelescope, ProM): a form on the left,
 * the runs and the chosen run's result on the right.
 *
 * The module's backend serves, per log: `GET /runs`, `POST /run` (a job whose id is the
 * run's id), `GET` and `DELETE /runs/{id}`, `GET /runs/{id}/outputs/{n}/download`.
 */

export { SearchSelect, type SearchOption } from "@/components/module-panel/search-select";
export type { PluginViewData } from "@/components/module-panel/plugin-views";

export interface PluginRun {
  /** Also the id of the platform job. */
  id: string;
  created_at: number;
  status: "running" | "done" | "failed";
  error: string | null;
  seconds?: number | null;
  /** Its user stopped it: `failed`, but nothing went wrong. */
  stopped?: boolean;
}

/** One result of a run, as the page shows it. */
export interface PluginOutput {
  label: string;
  /** What it is, if the reader should know: "Petri net". */
  badge?: string;
  views: PluginViewData[];
  /** The text of the download button; without one there is no file. */
  download?: string;
  note?: ReactNode;
  /** Under the result: what to do with it next. */
  footer?: ReactNode;
}

const url = (moduleId: string, path: string, logId: string) =>
  `/api/v1/modules/${moduleId}${path}?${new URLSearchParams({ log_id: logId })}`;

interface RunJob {
  id: string;
  status: string;
  created_at: string;
  payload_json: { log_id?: string; _extras?: { body?: unknown } };
}

export interface PluginRuns<R extends PluginRun> {
  moduleId: string;
  logId: string;
  /** Newest first, including one that was just started. */
  runs: R[];
  /** Runs of the log's other plugins, whose results can be an input. */
  others: R[];
  loading: boolean;
  error: Error | null;
  retry: () => void;
  selected: R | null;
  select: (id: string) => void;
  /** The latest run started on this page, not one that was found going on. */
  startedId: string | null;
  /** `shown` is the run's entry until the server lists it. */
  start: (body: unknown, shown: Omit<R, keyof PluginRun>) => void;
  busy: boolean;
  /** Not known yet whether a run is going on: none may be started. */
  looking: boolean;
  stop: (id: string) => void;
  stopping: boolean;
  remove: (id: string) => void;
  /** The run that has not begun: others are before it. */
  queuedId: string | null;
  job: PanelJob;
}

/** The runs of one plugin module on one log, and what can be done with them. */
export function usePluginRuns<R extends PluginRun>(
  moduleId: string,
  logId: string,
  /** A run's entry from the body of its `POST /run`; without it until it can be told. */
  shownOf: ((body: never) => Omit<R, keyof PluginRun> | null) | undefined,
): PluginRuns<R> {
  const qc = useQueryClient();
  const key = ["modules", moduleId, "runs", logId];
  const list = useQuery<{ runs: R[]; others?: R[] }>({
    queryKey: key,
    queryFn: () => api(url(moduleId, "/runs", logId)),
  });
  const refresh = () => qc.invalidateQueries({ queryKey: key });

  // The server lists a run only once its job has begun, and never if it failed before.
  const [started, setStarted] = useState<R[]>([]);
  // How a followed run ended. Counts more than a list that still calls it running.
  const [ended, setEnded] = useState<Record<string, string | null>>({});
  const [startedId, setStartedId] = useState<string | null>(null);
  const [selectedId, select] = useState<string | null>(null);

  // Runs still waiting in the queue when the page is opened: the server's list leaves them out.
  const waiting = useQuery<R[]>({
    queryKey: [...key, "waiting"],
    queryFn: async () => {
      const query = new URLSearchParams({ type: `module.${moduleId}.run`, limit: "50" });
      const jobs = await api<RunJob[]>(`/api/v1/jobs?${query}`);
      return jobs.flatMap((j) => {
        if ((j.status !== "queued" && j.status !== "running") || j.payload_json.log_id !== logId) return [];
        const shown = shownOf?.(j.payload_json._extras?.body as never);
        return shown ? [{ ...shown, id: j.id, created_at: Date.parse(j.created_at) / 1000, status: "running", error: null } as R] : [];
      });
    },
    enabled: shownOf !== undefined,
  });
  const found = waiting.data;
  useEffect(() => {
    if (found?.length) setStarted((all) => [...all, ...found.filter((w) => !all.some((r) => r.id === w.id))]);
  }, [found]);

  const listed = list.data?.runs ?? [];
  const runs = [...started.filter((s) => !listed.some((r) => r.id === s.id)), ...listed].map((r) => {
    if (!(r.id in ended)) return r;
    const error = ended[r.id];
    if (error === CANCELLED) return { ...r, status: "failed" as const, stopped: true };
    return r.status === "running" ? { ...r, status: error === null ? ("done" as const) : ("failed" as const), error } : r;
  });
  const running = runs.find((r) => r.status === "running") ?? null;

  const end = (id: string, error: string | null) => {
    setEnded((all) => ({ ...all, [id]: error }));
    // Listed from here on, or cleared with the log's data.
    void refresh().then(() => error === null && setStarted((all) => all.filter((r) => r.id !== id)));
  };
  const job = usePanelJob((ok, error) => {
    if (!running) return;
    end(running.id, ok ? null : (error ?? "The run failed without a reason."));
  });
  // Also a run that was going on when the page was opened.
  const runningId = running?.id ?? null;
  const { follow } = job;
  useEffect(() => follow(runningId), [follow, runningId]);

  const start = useMutation<{ job_id: string }, Error, { body: unknown; shown: Omit<R, keyof PluginRun> }>({
    mutationFn: ({ body }) => api(url(moduleId, "/run", logId), { method: "POST", json: body }),
    onSuccess: ({ job_id }, { shown }) => {
      // `shown` may be an earlier run: its duration is not this one's.
      const run = { ...shown, id: job_id, created_at: Date.now() / 1000, status: "running", error: null, seconds: null } as R;
      setStarted((all) => [run, ...all]);
      select(job_id);
      setStartedId(job_id);
    },
    onError: (e) => toast.error(e.message),
  });

  const stop = useMutation<unknown, Error, string>({
    mutationFn: (id) => api(`/api/v1/jobs/${id}/cancel`, { method: "POST" }),
    onError: (e, id) => {
      // Its job is long over: nothing will ever report the end of this run.
      if (e instanceof ApiError && (e.status === 404 || e.status === 409)) end(id, "The run was interrupted.");
      else toast.error(e.message);
    },
  });

  const remove = useMutation<unknown, Error, string, { before: typeof list.data; startedBefore: R[] }>({
    mutationFn: (id) => api(url(moduleId, `/runs/${id}`, logId), { method: "DELETE" }),
    onMutate: async (id) => {
      await qc.cancelQueries({ queryKey: key });
      const before = qc.getQueryData<{ runs: R[]; others?: R[] }>(key);
      if (before) qc.setQueryData(key, { ...before, runs: before.runs.filter((r) => r.id !== id) });
      setStarted((all) => all.filter((r) => r.id !== id));
      return { before, startedBefore: started };
    },
    onError: (e, _id, context) => {
      qc.setQueryData(key, context?.before);
      setStarted(context?.startedBefore ?? []);
      toast.error(e.message);
    },
    onSettled: refresh,
  });

  return {
    moduleId,
    logId,
    runs,
    others: list.data?.others ?? [],
    loading: list.isLoading,
    error: list.data ? null : list.error,
    retry: () => void list.refetch(),
    selected: runs.find((r) => r.id === selectedId) ?? runs[0] ?? null,
    select,
    startedId,
    start: (body, shown) => start.mutate({ body, shown }),
    busy: running !== null || start.isPending,
    looking: list.isLoading || waiting.isLoading,
    stop: (id) => stop.mutate(id),
    stopping: stop.isPending,
    remove: (id) => remove.mutate(id),
    queuedId: job.percent === null && !job.message && !listed.some((r) => r.id === job.jobId) ? job.jobId : null,
    job,
  };
}

export function PluginWorkspace<R extends PluginRun, D extends R>({
  runs: state,
  form,
  titleOf,
  detailOf,
  bodyOf,
  outputsOf,
  emptyText,
}: {
  runs: PluginRuns<R>;
  form: ReactNode;
  titleOf: (run: R) => string;
  /** What the title leaves out, in one line; may be empty. */
  detailOf: (run: R) => string;
  /** The body of `POST /run` that repeats a run; `null` if the server kept too little of it. */
  bodyOf: (run: D) => unknown;
  outputsOf: (run: D) => PluginOutput[];
  emptyText: string;
}) {
  const { selected } = state;
  const results = useRef<HTMLDivElement>(null);
  // Below `xl` the results are under the form, where a run that starts would go unnoticed.
  const { startedId } = state;
  useEffect(() => {
    if (startedId) scrollTo(results.current, "nearest");
  }, [startedId]);

  // "Run again" and "Stop" disappear with the result they belong to. Without a new place the
  // keyboard focus would fall back to the top of the page.
  const result = useRef<HTMLDivElement>(null);
  const focusInside = useRef(false);
  const selectedId = selected?.id;
  const selectedStatus = selected?.status;
  useEffect(() => {
    if (focusInside.current && document.activeElement === document.body) {
      result.current?.focus({ preventScroll: true });
    }
  }, [selectedId, selectedStatus]);

  return (
    <PanelSplit aside={form}>
      {state.loading ? (
        <PanelLoading />
      ) : state.error ? (
        <PanelError error={state.error} what="your runs" onRetry={state.retry} />
      ) : !selected ? (
        <EmptyState icon={Play} title="No results yet" description={emptyText} />
      ) : (
        <>
          <div ref={results} className="scroll-mt-4">
            <RunList state={state} titleOf={titleOf} detailOf={detailOf} />
          </div>
          <div
            ref={result}
            tabIndex={-1}
            role="group"
            aria-label={`Selected run: ${titleOf(selected)}`}
            onFocus={() => (focusInside.current = true)}
            onBlur={() => (focusInside.current = false)}
            className="flex min-w-0 flex-col gap-4 rounded-xl outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <RunResult
              key={selected.id}
              state={state}
              run={selected}
              titleOf={titleOf}
              detailOf={detailOf}
              bodyOf={bodyOf}
              outputsOf={outputsOf}
            />
          </div>
        </>
      )}
    </PanelSplit>
  );
}

const STATUS = {
  running: { text: "Running", icon: Loader2, className: "animate-spin text-muted-foreground" },
  done: { text: "Done", icon: CheckCircle2, className: "text-muted-foreground" },
  failed: { text: "Failed", icon: CircleAlert, className: "text-destructive" },
  stopped: { text: "Stopped", icon: Square, className: "text-muted-foreground" },
};
const statusOf = (run: PluginRun) => (run.stopped ? "stopped" : run.status);

const ago = (run: PluginRun) => formatRelative(new Date(run.created_at * 1000).toISOString());

function RunList<R extends PluginRun>({
  state,
  titleOf,
  detailOf,
}: {
  state: PluginRuns<R>;
  titleOf: (run: R) => string;
  detailOf: (run: R) => string;
}) {
  const { runs, selected } = state;
  return (
    <PanelSection title="Runs" actions={<span className="text-xs text-muted-foreground">{runs.length}</span>}>
      <ul aria-label="Runs" className="-mx-2 max-h-52 space-y-0.5 overflow-y-auto">
        {runs.map((r) => {
          const { text, icon: Icon, className } = STATUS[statusOf(r)];
          const current = r.id === selected?.id;
          return (
            <li key={r.id} className={cn("flex items-center rounded-md", current ? "bg-accent" : "hover:bg-muted/60")}>
              <button
                type="button"
                aria-current={current || undefined}
                onClick={() => state.select(r.id)}
                className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
              >
                <Icon className={cn("size-4 shrink-0", className)} aria-hidden />
                <span className="min-w-0 flex-1">
                  <span className={cn("block truncate", current && "font-medium")}>{titleOf(r)}</span>
                  {detailOf(r) && (
                    <span className="block truncate text-xs text-muted-foreground">{detailOf(r)}</span>
                  )}
                </span>
                <span className="shrink-0 text-right text-xs text-muted-foreground">
                  <span className={cn("block", statusOf(r) === "failed" && "text-destructive")}>
                    {r.id === state.queuedId ? "Waiting" : text}
                    {r.seconds != null && `, ${formatDuration(r.seconds)}`}
                  </span>
                  <span className="block">{ago(r)}</span>
                </span>
              </button>
              {/* The space stays while a run is going on, so the row does not jump when it ends. */}
              <span className="size-8 shrink-0">
                {r.status !== "running" && (
                  <ConfirmButton
                    size="icon-sm"
                    variant="ghost"
                    aria-label={`Delete run ${titleOf(r)}, ${ago(r)}`}
                    title="Delete this run?"
                    description={`${titleOf(r)} and its results are removed from this log. This cannot be undone.`}
                    confirm="Delete"
                    onConfirm={() => state.remove(r.id)}
                  >
                    <Trash2 aria-hidden />
                  </ConfirmButton>
                )}
              </span>
            </li>
          );
        })}
      </ul>
    </PanelSection>
  );
}

function RunResult<R extends PluginRun, D extends R>({
  state,
  run,
  titleOf,
  detailOf,
  bodyOf,
  outputsOf,
}: {
  state: PluginRuns<R>;
  run: R;
  titleOf: (run: R) => string;
  detailOf: (run: R) => string;
  bodyOf: (run: D) => unknown;
  outputsOf: (run: D) => PluginOutput[];
}) {
  const { moduleId, logId } = state;
  const detail = useQuery<D & { trace?: string | null }>({
    queryKey: ["modules", moduleId, "run", logId, run.id],
    queryFn: () => api(url(moduleId, `/runs/${run.id}`, logId)),
    enabled: run.status !== "running",
    // A finished run never changes, and its views can be megabytes.
    staleTime: Infinity,
  });
  const title = titleOf(run);

  if (run.status === "running") {
    const followed = state.job.jobId === run.id;
    return (
      <PanelSection
        title={title}
        description={detailOf(run)}
        actions={
          <Button size="sm" variant="outline" busy={state.stopping} onClick={() => state.stop(run.id)}>
            <Square aria-hidden />
            {state.stopping ? "Stopping…" : "Stop"}
          </Button>
        }
      >
        <div className="space-y-2">
          <PanelProgress
            percent={followed ? state.job.percent : null}
            message={run.id === state.queuedId ? "Waiting for its turn…" : followed ? state.job.message : null}
          />
          <p className="text-xs text-muted-foreground">
            <Elapsed since={run.created_at} verb={run.id === state.queuedId ? "Queued" : "Started"} />. You can leave this page; the run goes on.
          </p>
        </div>
      </PanelSection>
    );
  }

  const body = detail.data ? bodyOf(detail.data) : null;
  const seconds = run.seconds ?? detail.data?.seconds;
  const about = [detailOf(run), ago(run), seconds != null && `took ${formatDuration(seconds)}`].filter(Boolean).join(" · ");
  const again = body !== null && (
    <Button
      size="sm"
      variant="outline"
      busy={state.busy}
      disabled={state.looking}
      title="Runs it once more with the same inputs and settings"
      onClick={() => state.start(body, run)}
    >
      <RotateCcw aria-hidden />
      Run again
    </Button>
  );
  if (run.status === "failed") {
    return (
      <PanelSection
        title={`${title} ${run.stopped ? "was stopped" : "failed"}`}
        description={about}
        actions={again}
        contentClassName="space-y-3"
      >
        {run.stopped ? (
          <PanelNotice>This run was stopped before it finished, so it has no result.</PanelNotice>
        ) : (
          <PanelNotice tone="error">
            <p className="max-h-60 overflow-y-auto whitespace-pre-line break-words">
              {run.error ?? "The run failed without a reason."}
            </p>
          </PanelNotice>
        )}
        {!run.stopped && detail.data?.trace && (
          <details>
            <summary className="cursor-pointer text-xs text-muted-foreground">Technical details</summary>
            <div className="mt-2">
              <SourceText text={detail.data.trace} />
            </div>
          </details>
        )}
      </PanelSection>
    );
  }
  if (!detail.data) {
    return detail.error ? (
      <PanelError error={detail.error} what="this run" onRetry={() => void detail.refetch()} />
    ) : (
      <PanelLoading />
    );
  }
  const outputs = outputsOf(detail.data);
  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 px-1">
        <div className="min-w-0">
          <h2 className="break-words text-sm font-semibold">{title}</h2>
          <p className="text-xs text-muted-foreground">{about}</p>
        </div>
        {again}
      </div>
      {outputs.length === 0 && <PanelNotice>The plugin returned no result.</PanelNotice>}
      {outputs.map((o, i) => (
        <PanelSection
          key={i}
          title={o.label}
          actions={
            <>
              {o.badge && <Badge variant="secondary">{o.badge}</Badge>}
              {o.download && (
                <DownloadButton label={o.label} path={url(moduleId, `/runs/${run.id}/outputs/${i}/download`, logId)}>
                  {o.download}
                </DownloadButton>
              )}
            </>
          }
        >
          <div className="space-y-4">
            {o.note && <p className="text-sm text-muted-foreground">{o.note}</p>}
            {o.views.map((v, j) => (
              <PluginView key={j} view={v} />
            ))}
            {o.footer}
          </div>
        </PanelSection>
      ))}
    </>
  );
}

/** "Started 12 s ago", counting. */
function Elapsed({ since, verb }: { since: number; verb: string }) {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(id);
  }, []);
  const s = Math.max(0, Math.round(now - since));
  return (
    <span className="tabular-nums">
      {verb} {s >= 60 && `${Math.floor(s / 60)} min `}
      {s % 60} s ago
    </span>
  );
}

function DownloadButton({ label, path, children }: { label: string; path: string; children: ReactNode }) {
  const download = useMutation<void, Error>({
    mutationFn: async () => {
      const res = await rawFetch(path);
      if (!res.ok) throw await errorFromResponse(res);
      const name = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") ?? "")?.[1];
      saveBlob(await res.blob(), name ?? "output");
    },
    onError: (e) => toast.error(e.message),
  });
  return (
    <Button
      size="sm"
      variant="outline"
      aria-label={`${children}: ${label}`}
      busy={download.isPending}
      onClick={() => download.mutate()}
    >
      {download.isPending ? <Loader2 className="animate-spin" aria-hidden /> : <Download aria-hidden />}
      {children}
    </Button>
  );
}

/** The run button, and the names of what is still to be filled in. */
export function RunButton({
  busy,
  looking,
  missing,
  onRun,
}: Pick<PluginRuns<PluginRun>, "busy" | "looking"> & { missing: string[]; onRun: () => void }) {
  return (
    <div className="space-y-2">
      <Button className="w-full" busy={busy} disabled={!busy && (looking || missing.length > 0)} onClick={onRun}>
        {busy ? <Loader2 className="animate-spin" aria-hidden /> : <Play aria-hidden />}
        {busy ? "Running…" : "Run"}
      </Button>
      {missing.length > 0 && (
        <p role="status" className="text-xs text-muted-foreground">
          Still needed: {missing.join(", ")}
        </p>
      )}
    </div>
  );
}

/** A button that asks before it acts. `title` and `description` are the question's. */
export function ConfirmButton({
  title,
  description,
  confirm,
  onConfirm,
  ...button
}: Omit<React.ComponentProps<typeof Button>, "title" | "onClick"> & {
  title: string;
  description: string;
  confirm: string;
  onConfirm: () => void;
}) {
  return (
    <AlertDialog>
      <AlertDialogTrigger asChild>
        <Button {...button} />
      </AlertDialogTrigger>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{title}</AlertDialogTitle>
          <AlertDialogDescription>{description}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction variant="destructive" onClick={onConfirm}>
            {confirm}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

export function UploadButton({
  accept,
  busy,
  disabled,
  onFile,
  children,
}: {
  accept: string;
  busy: boolean;
  disabled?: boolean;
  onFile: (file: File) => void;
  children: ReactNode;
}) {
  const input = useRef<HTMLInputElement>(null);
  return (
    <>
      <input
        ref={input}
        type="file"
        accept={accept}
        className="hidden"
        onChange={(e) => {
          const file = e.target.files?.[0];
          e.target.value = ""; // so the same file can be chosen again after an error
          if (file) onFile(file);
        }}
      />
      <Button size="sm" variant="outline" disabled={disabled || busy} onClick={() => input.current?.click()}>
        {busy ? <Loader2 className="animate-spin" aria-hidden /> : <Upload aria-hidden />}
        {children}
      </Button>
    </>
  );
}

/** Scrolls smoothly, unless the reader asked for less motion. */
export function scrollTo(element: HTMLElement | null, block: ScrollLogicalPosition) {
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  element?.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block });
}
