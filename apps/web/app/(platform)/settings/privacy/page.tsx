"use client";

import { useState } from "react";
import { toast } from "sonner";

import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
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
import { rawFetch } from "@/lib/api";
import { useAnalytics } from "@/lib/stores/analytics";
import {
  useAnalyticsConfig,
  useAnalyticsSummary,
  useUpdateAnalyticsConfig,
  useWipeAnalytics,
  type AnalyticsConfig,
} from "@/lib/analytics-queries";
import { trackCustom } from "@/lib/analytics/client";
import { EV } from "@/lib/analytics/events";

export default function PrivacySettingsPage() {
  const cfgQuery = useAnalyticsConfig();
  const summaryQuery = useAnalyticsSummary();
  const updateMut = useUpdateAnalyticsConfig();
  const wipeMut = useWipeAnalytics();
  const setStoreEnabled = useAnalytics((s) => s.setEnabled);
  const setAnonId = useAnalytics((s) => s.setAnonUserId);
  const setCaptureFlags = useAnalytics((s) => s.setCaptureFlags);
  const [wipeOpen, setWipeOpen] = useState(false);

  const cfg = cfgQuery.data;

  // Under `force` the server mandates tracking: show what is recorded, but no switches.
  const forced = cfg?.onboarding_mode === "force";
  const exempt = !!cfg?.tracking_exempt;
  const locked = forced || exempt;
  const retention = cfg?.retention_days
    ? `Events older than ${cfg.retention_days} days are deleted automatically.`
    : "No retention limit is set: events are kept until they are deleted.";

  function patch(partial: Partial<AnalyticsConfig>) {
    if (!cfg) return;
    // The base kinds (clicks/perf/errors) ride the global switch; the UI-log
    // kinds (inputs/keyboard/pointer) have their own toggles below and are
    // passed through from the current config unless the patch changes them.
    const next: AnalyticsConfig = {
      ...cfg,
      ...partial,
      capture_clicks: true,
      capture_perf: true,
      capture_errors: true,
      retention_days: null,
    };
    updateMut.mutate(next, {
      onSuccess: (saved) => {
        setStoreEnabled(saved.enabled);
        setAnonId(saved.anon_user_id_seed);
        setCaptureFlags({
          captureClicks: saved.capture_clicks,
          capturePerf: saved.capture_perf,
          captureErrors: saved.capture_errors,
          captureInputs: saved.capture_inputs,
          captureKeyboard: saved.capture_keyboard,
          capturePointer: saved.capture_pointer,
        });
        if (partial.enabled === true) trackCustom(EV.ANALYTICS_OPT_IN);
        if (partial.enabled === false) trackCustom(EV.ANALYTICS_OPT_OUT);
      },
      onError: (err) => toast.error(`Could not save: ${(err as Error).message}`),
    });
  }

  async function onExport(format: "ndjson" | "ocel-json" | "ocel-sqlite") {
    // A plain `<a href={apiUrl(...)} download>` navigates the browser straight
    // to the API, which omits the bearer token (only `@/lib/api`'s fetch
    // wrappers attach it) and yields a 401. Fetch with auth, then save the blob.
    try {
      const res = await rawFetch(`/api/v1/usage/export?format=${format}`);
      if (!res.ok) throw new Error(`Export failed (${res.status})`);
      const blob = await res.blob();
      const name =
        format === "ndjson"
          ? "analytics-export.ndjson"
          : `ui-log.ocel.${format.slice(5)}`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      toast.error(`Export failed: ${(err as Error).message}`);
    }
  }

  async function onWipe() {
    try {
      const res = await wipeMut.mutateAsync();
      setAnonId(res.new_anon_user_id_seed);
      toast.success(
        `Deleted ${res.deleted_events} events and ${res.deleted_sessions} sessions.`,
      );
      setWipeOpen(false);
    } catch (err) {
      toast.error(`Wipe failed: ${(err as Error).message}`);
    }
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle className="text-base">Behaviour tracking</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <p className="text-xs text-muted-foreground">
            Records your interactions as a research-grade UI log (Abb &amp;
            Rehse reference model): pages, every click with its on-screen
            context and the first 80 characters of the clicked element&apos;s
            text, values you commit into fields, keyboard shortcuts, sampled
            mouse movement and scroll depth, and - on the server - API
            operations, job outcomes and MCP tool calls. Events are stored in
            the database of this installation together with your account id,
            and administrators can export them. You can also export your own
            events as an object-centric OCEL 2.0 event log below.
          </p>

          {exempt ? (
            <p className="text-sm font-medium">
              This account is not tracked. Nothing is recorded for it, whatever
              the policy of this installation says.
            </p>
          ) : forced ? (
            <div className="space-y-1">
              <p className="text-sm font-medium">
                This installation requires tracking.
              </p>
              <p className="text-xs text-muted-foreground">
                It cannot be turned off here, and browser do-not-track signals
                do not change that. Recorded kinds: pages, clicks, performance
                and errors
                {cfg?.capture_inputs ? ", field values" : ""}
                {cfg?.capture_keyboard ? ", keyboard shortcuts" : ""}
                {cfg?.capture_pointer ? ", mouse movement and scrolling" : ""}.
              </p>
            </div>
          ) : (
            <Label className="flex items-center justify-between gap-3">
              <span className="space-y-0.5">
                <span className="block text-sm font-medium">Enable tracking</span>
                <span className="block text-xs text-muted-foreground">
                  Toggle any time. When on, clicks, performance, and errors are
                  all captured.
                </span>
              </span>
              <Switch
                checked={!!cfg?.enabled}
                onCheckedChange={(v) => patch({ enabled: v })}
                disabled={!cfg}
                className="cursor-pointer"
              />
            </Label>
          )}

          {!exempt && cfg && (
            <p className="text-xs text-muted-foreground">{retention}</p>
          )}

          {!locked && (
            <div className="space-y-3 border-t border-border pt-3">
              <p className="text-xs text-muted-foreground">
                Detailed UI-log capture (used for task mining and the OCEL
                export). Each kind can be turned off individually.
              </p>
              <Label className="flex items-center justify-between gap-3">
                <span className="space-y-0.5">
                  <span className="block text-sm font-medium">Form input values</span>
                  <span className="block text-xs text-muted-foreground">
                    The text you commit into fields. Passwords and fields marked
                    sensitive are never captured, regardless of this switch.
                  </span>
                </span>
                <Switch
                  checked={!!cfg?.capture_inputs}
                  onCheckedChange={(v) => patch({ capture_inputs: v })}
                  disabled={!cfg || !cfg.enabled}
                  className="cursor-pointer"
                />
              </Label>
              <Label className="flex items-center justify-between gap-3">
                <span className="space-y-0.5">
                  <span className="block text-sm font-medium">Keyboard shortcuts</span>
                  <span className="block text-xs text-muted-foreground">
                    Modifier combos and special keys only (Ctrl+S, Escape, …) -
                    plain typing is never recorded key-by-key.
                  </span>
                </span>
                <Switch
                  checked={!!cfg?.capture_keyboard}
                  onCheckedChange={(v) => patch({ capture_keyboard: v })}
                  disabled={!cfg || !cfg.enabled}
                  className="cursor-pointer"
                />
              </Label>
              <Label className="flex items-center justify-between gap-3">
                <span className="space-y-0.5">
                  <span className="block text-sm font-medium">Mouse movement &amp; scrolling</span>
                  <span className="block text-xs text-muted-foreground">
                    Sampled pointer traces (a few points per second while moving)
                    and scroll depth.
                  </span>
                </span>
                <Switch
                  checked={!!cfg?.capture_pointer}
                  onCheckedChange={(v) => patch({ capture_pointer: v })}
                  disabled={!cfg || !cfg.enabled}
                  className="cursor-pointer"
                />
              </Label>
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Your data</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4 text-sm">
          {summaryQuery.data ? (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <Stat label="Events" value={summaryQuery.data.total_events} />
              <Stat label="Sessions" value={summaryQuery.data.total_sessions} />
              <Stat
                label="Sessions (30d)"
                value={summaryQuery.data.sessions_last_30d}
              />
              <Stat
                label="Oldest"
                value={
                  summaryQuery.data.oldest_event
                    ? new Date(summaryQuery.data.oldest_event).toLocaleDateString()
                    : "–"
                }
              />
            </div>
          ) : (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              {Array.from({ length: 4 }).map((_, i) => (
                <div key={i} className="space-y-1.5">
                  <Skeleton className="h-3 w-16" />
                  <Skeleton className="h-6 w-12" />
                </div>
              ))}
            </div>
          )}

          {summaryQuery.data && summaryQuery.data.by_type.length > 0 && (
            <div className="flex flex-wrap gap-2 text-xs">
              {summaryQuery.data.by_type.map((t) => (
                <span
                  key={t.event_type}
                  className="rounded-full border border-border bg-muted px-2 py-0.5"
                >
                  {t.event_type}: {t.count}
                </span>
              ))}
            </div>
          )}

          <div className="flex flex-wrap gap-2 pt-2">
            <Button
              variant="outline"
              size="sm"
              disabled={!cfg?.enabled}
              onClick={() => void onExport("ndjson")}
            >
              Export NDJSON
            </Button>
            <Button
              variant="outline"
              size="sm"
              disabled={!cfg?.enabled}
              onClick={() => void onExport("ocel-json")}
            >
              Export OCEL 2.0 JSON
            </Button>
            <Button
              variant="outline"
              size="sm"
              disabled={!cfg?.enabled}
              onClick={() => void onExport("ocel-sqlite")}
            >
              Export OCEL 2.0 SQLite
            </Button>
            <AlertDialog open={wipeOpen} onOpenChange={setWipeOpen}>
              <AlertDialogTrigger asChild>
                <Button variant="destructive" size="sm">
                  Delete all analytics data
                </Button>
              </AlertDialogTrigger>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>Delete all analytics data?</AlertDialogTitle>
                  <AlertDialogDescription>
                    Permanently removes every event and session row and rotates
                    your anonymous id. Cannot be undone.
                  </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>Cancel</AlertDialogCancel>
                  <AlertDialogAction
                    onClick={(e) => {
                      e.preventDefault();
                      void onWipe();
                    }}
                  >
                    Delete
                  </AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Tracking identifier</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          <p className="text-xs text-muted-foreground">
            Random uuid that groups the events of your account. Events also
            carry your account id, so this id does not make them anonymous.
            Deleting all analytics data above rotates this id.
          </p>
          {cfg && (
            <code className="block rounded bg-muted px-2 py-1 font-mono text-xs">
              {cfg.anon_user_id_seed.slice(0, 8)}…
            </code>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">What is never captured</CardTitle>
        </CardHeader>
        <CardContent className="text-xs text-muted-foreground">
          <ul className="list-disc space-y-1 pl-4">
            <li>
              Passwords and credential fields (redacted even when form input
              capture is on; other typed values are only captured while that
              toggle is enabled. The chosen option of a dropdown is recorded
              either way)
            </li>
            <li>Plain typing, key by key (only shortcuts and special keys)</li>
            <li>Clipboard contents (only that a copy/cut/paste happened)</li>
            <li>AI chat message content</li>
            <li>
              Contents of imported processes are not read. Text you click or
              the options of a dropdown can still contain names from them, for
              example a process or activity name
            </li>
            <li>
              URL query parameters of pages (only whether one exists; the
              referrer of a page load is stored as the browser sends it)
            </li>
            <li>Raw user-agent string</li>
            <li>
              Anything inside a UI element marked <code>data-no-track</code>{" "}
              (values also via <code>data-no-capture-value</code>)
            </li>
          </ul>
        </CardContent>
      </Card>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: number | string }) {
  return (
    <div className="rounded-md border border-border bg-card px-3 py-2">
      <div className="text-[11px] uppercase tracking-wide text-muted-foreground">
        {label}
      </div>
      <div className="text-lg font-semibold">{value}</div>
    </div>
  );
}
