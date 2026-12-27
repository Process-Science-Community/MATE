"use client";

import type { ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { useSession } from "next-auth/react";

import { Progress } from "@/components/ui/progress";
import { api } from "@/lib/api";
import { formatBytes, importProblem, useStorageQuota } from "@/lib/quota-queries";

interface ServerStorage {
  fs_total: number;
  fs_used: number;
  fs_free: number;
  by_dir: Record<string, number>;
  data_dir: string;
  modules_dir: string;
}

function share(used: number, total: number): number {
  return total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 100;
}

/** "label … used / limit (n%)" with a bar, or without one if there is no limit. */
function Meter({ label, used, limit, show }: {
  label: string;
  used: number;
  limit: number | null;
  show: (n: number) => ReactNode;
}) {
  return (
    <div className="space-y-1.5">
      <div className="flex justify-between text-xs">
        <span className="text-muted-foreground">{label}</span>
        <span>
          {show(used)}
          {limit === null ? " (no limit)" : <> / {show(limit)} ({share(used, limit)}%)</>}
        </span>
      </div>
      {limit !== null && <Progress value={share(used, limit)} aria-label={label} />}
    </div>
  );
}

function Tile({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="rounded-md bg-muted/40 p-2">
      <div className="text-muted-foreground">{label}</div>
      <div className="font-mono">{value}</div>
      {note && <div className="truncate text-[10px] text-muted-foreground">{note}</div>}
    </div>
  );
}

/** What the signed-in account stores; for an admin also the server's disk. */
export function StorageGauge() {
  const isAdmin = useSession().data?.user?.isAdmin === true;
  const { data: quota, isError } = useStorageQuota();

  if (isError) {
    return <div className="text-xs text-destructive">Could not read your storage use.</div>;
  }
  if (!quota) {
    return <div className="text-xs text-muted-foreground">Adding up your files…</div>;
  }
  const problem = importProblem(quota);

  return (
    <div className="space-y-4">
      <Meter
        label="Your storage"
        used={quota.used_bytes}
        limit={quota.max_bytes}
        show={formatBytes}
      />
      <Meter
        label="Your event logs"
        used={quota.event_logs}
        limit={quota.max_event_logs}
        show={(n) => n}
      />
      <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
        <Tile label="Event logs" value={formatBytes(quota.log_bytes)} />
        <Tile label="Module results" value={formatBytes(quota.result_bytes)} />
        <Tile label="Open uploads" value={formatBytes(quota.upload_bytes)} />
        <Tile label="Your modules" value={formatBytes(quota.module_bytes)} />
      </div>
      {problem && (
        <p role="status" className="text-xs text-destructive">
          {problem}
        </p>
      )}
      {isAdmin && <ServerDisk />}
    </div>
  );
}

function ServerDisk() {
  const { data, isError } = useQuery({
    queryKey: ["system", "storage"],
    queryFn: () => api<ServerStorage>("/api/v1/system/storage"),
    staleTime: 30_000,
  });
  if (isError) {
    return <div className="text-xs text-destructive">Could not read the server&apos;s disk.</div>;
  }
  if (!data) return <div className="text-xs text-muted-foreground">Reading filesystem…</div>;
  return (
    <div className="space-y-3 border-t border-border pt-4">
      <Meter
        label="Server disk (admins only)"
        used={data.fs_used}
        limit={data.fs_total}
        show={formatBytes}
      />
      <div className="grid grid-cols-2 gap-3 text-xs">
        <Tile label="data/" value={formatBytes(data.by_dir.data ?? 0)} note={data.data_dir} />
        <Tile
          label="modules/"
          value={formatBytes(data.by_dir.modules ?? 0)}
          note={data.modules_dir}
        />
      </div>
    </div>
  );
}
