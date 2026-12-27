"use client";

import { useState } from "react";
import Link from "next/link";
import { toast } from "sonner";

import { AccountDataCard } from "@/components/settings/account-data";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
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
import { trackCustom } from "@/lib/analytics/client";
import { shouldRespectPrivacySignal } from "@/lib/analytics/dnt";
import { EV } from "@/lib/analytics/events";
import {
  useAnalyticsConfig,
  useAnalyticsSummary,
  useUpdateAnalyticsConfig,
  useWipeAnalytics,
  type AnalyticsConfigChange,
} from "@/lib/analytics-queries";
import { toastError } from "@/lib/toast";
import { useMounted } from "@/lib/use-mounted";

const DETAILS = [
  {
    key: "capture_inputs",
    label: "Changed fields",
    text: "That a field, switch or list was changed. Never what is in it.",
  },
  {
    key: "capture_keyboard",
    label: "Keyboard shortcuts",
    text: "Shortcuts such as Ctrl+S and Escape. Never what you type.",
  },
  {
    key: "capture_pointer",
    label: "Mouse movement and scrolling",
    text: "A few positions per second while the mouse moves, and how far you scroll.",
  },
] as const;

const RETENTION_CHOICES = [7, 30, 90, 180, 365];

export default function PrivacySettingsPage() {
  const cfgQuery = useAnalyticsConfig();
  const summaryQuery = useAnalyticsSummary();
  const updateMut = useUpdateAnalyticsConfig();
  const wipeMut = useWipeAnalytics();
  const [wipeOpen, setWipeOpen] = useState(false);
  const mounted = useMounted();

  const cfg = cfgQuery.data;
  const exempt = !!cfg?.tracking_exempt;
  const browserSaysNo = mounted && shouldRespectPrivacySignal();
  const retention = cfg
    ? [
        ...new Set([
          ...RETENTION_CHOICES.filter((d) => d < cfg.max_retention_days),
          cfg.retention_days,
          cfg.max_retention_days,
        ]),
      ].sort((a, b) => a - b)
    : [];

  function change(next: AnalyticsConfigChange) {
    updateMut.mutate(next, {
      onSuccess: () => {
        if (next.enabled === true) trackCustom(EV.ANALYTICS_OPT_IN);
      },
      onError: (err) => toastError(`Could not save: ${(err as Error).message}`),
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
          ? "usage-export.ndjson"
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
      toastError(`Export failed: ${(err as Error).message}`);
    }
  }

  async function onWipe() {
    try {
      const res = await wipeMut.mutateAsync();
      toast.success(
        `Deleted ${res.deleted_events} records.`,
      );
      setWipeOpen(false);
    } catch (err) {
      toastError(`Could not delete: ${(err as Error).message}`);
    }
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle className="text-base">Usage tracking</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          {exempt ? (
            <p className="text-sm font-medium">
              This account is not tracked. Nothing is recorded about how you use MATE.
            </p>
          ) : (
            <>
              <Label className="flex items-center justify-between gap-3">
                <span className="space-y-0.5">
                  <span className="block text-sm font-medium">Record how I use MATE</span>
                  <span className="block text-xs font-normal text-muted-foreground">
                    Everything works the same without it. Switching it off takes effect at once;
                    records made before stay until you delete them below or they expire.
                  </span>
                </span>
                <Switch
                  checked={!!cfg?.enabled}
                  onCheckedChange={(v) => change({ enabled: v })}
                  disabled={!cfg || updateMut.isPending}
                  className="cursor-pointer"
                />
              </Label>
              {browserSaysNo && (
                <p className="text-xs text-muted-foreground">
                  Your browser asks websites not to track you, so nothing is recorded from this
                  browser. If tracking is on, the server still records which functions you start.
                </p>
              )}

              <div className="space-y-3 border-t border-border pt-3">
                {DETAILS.map((d) => (
                  <Label key={d.key} className="flex items-center justify-between gap-3">
                    <span className="space-y-0.5">
                      <span className="block text-sm font-medium">{d.label}</span>
                      <span className="block text-xs font-normal text-muted-foreground">
                        {d.text}
                      </span>
                    </span>
                    <Switch
                      checked={!!cfg?.enabled && cfg[d.key]}
                      onCheckedChange={(v) => change({ [d.key]: v })}
                      disabled={!cfg?.enabled}
                      className="cursor-pointer"
                    />
                  </Label>
                ))}
                <div className="flex items-center justify-between gap-3">
                  <div className="space-y-0.5">
                    <p className="text-sm font-medium">Delete records after</p>
                    <p className="text-xs text-muted-foreground">
                      Older records are deleted once a day.
                    </p>
                  </div>
                  <Select
                    value={cfg ? String(cfg.retention_days) : undefined}
                    onValueChange={(v) => change({ retention_days: Number(v) })}
                    disabled={!cfg}
                  >
                    <SelectTrigger className="w-32" aria-label="Delete records after">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {retention.map((d) => (
                        <SelectItem key={d} value={String(d)}>
                          {d} days
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </div>

              <div className="space-y-2 border-t border-border pt-3 text-xs text-muted-foreground">
                <p>
                  <span className="font-medium text-foreground">Recorded:</span> pages you open,
                  clicks (which kind of element and where, not what it says), errors, loading
                  times, copy and paste as such, and the functions you start, each with your
                  account and the time.
                </p>
                <p>
                  <span className="font-medium text-foreground">Never recorded:</span> what you
                  type or select, chat messages, table contents, the clipboard, and names of
                  activities, cases, logs or files.
                </p>
                <p>
                  <span className="font-medium text-foreground">Who sees it:</span> administrators
                  of this server can read and export the records. They are not passed on.
                </p>
              </div>
            </>
          )}
          <Link
            href="/legal/privacy"
            className="inline-block text-sm underline underline-offset-4"
          >
            Privacy policy
          </Link>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Your usage records</CardTitle>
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
              onClick={() => void onExport("ndjson")}
            >
              Export NDJSON
            </Button>
            <Button
              variant="outline"
              size="sm"
              onClick={() => void onExport("ocel-json")}
            >
              Export OCEL 2.0 JSON
            </Button>
            <Button
              variant="outline"
              size="sm"
              onClick={() => void onExport("ocel-sqlite")}
            >
              Export OCEL 2.0 SQLite
            </Button>
            <AlertDialog open={wipeOpen} onOpenChange={setWipeOpen}>
              <AlertDialogTrigger asChild>
                <Button variant="destructive" size="sm">
                  Delete all usage records
                </Button>
              </AlertDialogTrigger>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>Delete all usage records?</AlertDialogTitle>
                  <AlertDialogDescription>
                    Removes everything recorded about how you used MATE. This cannot be undone.
                    Tracking itself stays as it is set above.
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

      <AccountDataCard />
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
