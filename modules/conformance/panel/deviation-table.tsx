"use client";

import { Fragment, useState } from "react";
import Link from "next/link";
import { ArrowUpRight, ChevronRight } from "lucide-react";

import { InfoHint } from "@/components/dashboards/kit";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn } from "@/lib/cn";
import { activityHref, variantHref } from "@/lib/dashboards/drill";
import { formatNumber } from "@/lib/format";

import { CONF_COLORS } from "./colors";
import type { PerActivityDeviation, PerVariant, Technique } from "./types";

/** A log can have more variants than a browser should draw rows for. */
const PAGE = 100;

export function DeviationTable({
  logId,
  perActivity,
  perVariant,
  technique,
}: {
  logId: string;
  perActivity: PerActivityDeviation[];
  perVariant: PerVariant[];
  technique: Technique;
}) {
  return (
    <Tabs defaultValue="activity" className="gap-3">
      <TabsList>
        <TabsTrigger value="activity">By activity</TabsTrigger>
        <TabsTrigger value="variant">By variant</TabsTrigger>
      </TabsList>
      <TabsContent value="activity">
        <ActivityTable logId={logId} rows={perActivity} alignments={technique === "alignments"} />
      </TabsContent>
      <TabsContent value="variant">
        <VariantTable logId={logId} rows={perVariant} />
      </TabsContent>
    </Tabs>
  );
}

function NumberHead({ label, info }: { label: string; info?: string }) {
  return (
    <TableHead className="text-xs">
      <span className="flex items-center justify-end gap-1">
        {label}
        {info && <InfoHint label={`What does “${label}” mean?`}>{info}</InfoHint>}
      </span>
    </TableHead>
  );
}

const NUMBER_CELL = "text-right tabular-nums";

/** Rows `0..shown`, and a button for the next page. */
function usePaged<T>(rows: T[]) {
  const [shown, setShown] = useState(PAGE);
  const more = shown < rows.length && (
    <div className="flex items-center justify-center gap-3 pt-3 text-xs text-muted-foreground">
      {formatNumber(shown)} of {formatNumber(rows.length)}
      <Button size="sm" variant="outline" onClick={() => setShown((n) => n + PAGE)}>
        Show {formatNumber(Math.min(PAGE, rows.length - shown))} more
      </Button>
    </div>
  );
  return [rows.slice(0, shown), more] as const;
}

function ActivityTable({
  logId,
  rows,
  alignments,
}: {
  logId: string;
  rows: PerActivityDeviation[];
  alignments: boolean;
}) {
  const max = rows[0]?.deviations ?? 0; // sorted, worst first
  const [page, more] = usePaged(rows);
  return (
    <>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="text-xs">Activity</TableHead>
            <NumberHead
              label="Deviations"
              info="How often the recorded process differed from the reference model at this activity."
            />
            {alignments && (
              <>
                <NumberHead
                  label="In log, not in model"
                  info="Happened in the log but not allowed by the model at that point."
                />
                <NumberHead
                  label="In model, skipped in log"
                  info="Required by the model but skipped in the log."
                />
              </>
            )}
            <NumberHead label="Cases" info="Cases with at least one deviation at this activity." />
            <TableHead className="w-40 text-xs">Severity</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {page.map((r) => (
            <TableRow key={r.activity}>
              <TableCell className="max-w-80 min-w-40 whitespace-normal">
                {/* A model task that never occurs has no page to link to. */}
                {r.matched || r.log_moves > 0 ? (
                  <Link
                    href={activityHref(logId, r.activity)}
                    className="font-mono text-xs break-words underline-offset-2 hover:underline"
                  >
                    {r.activity}
                  </Link>
                ) : (
                  <span className="font-mono text-xs break-words">{r.activity}</span>
                )}
                {!r.matched && (
                  <span
                    className="ml-2 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium whitespace-nowrap text-amber-800 dark:text-amber-400"
                    title={
                      r.log_moves > 0
                        ? "Recorded in the log but not in the model - every event of it is a deviation"
                        : "In the model but never recorded in the log - likely an activity-name mismatch"
                    }
                  >
                    {r.log_moves > 0 ? "not in model" : "not in log"}
                  </span>
                )}
              </TableCell>
              <TableCell className={NUMBER_CELL}>{formatNumber(r.deviations)}</TableCell>
              {alignments && (
                <>
                  <TableCell className={cn(NUMBER_CELL, "text-muted-foreground")}>
                    {formatNumber(r.log_moves)}
                  </TableCell>
                  <TableCell className={cn(NUMBER_CELL, "text-muted-foreground")}>
                    {formatNumber(r.model_moves)}
                  </TableCell>
                </>
              )}
              <TableCell className={cn(NUMBER_CELL, "text-muted-foreground")}>
                {formatNumber(r.cases_affected)}
              </TableCell>
              <TableCell>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted" aria-hidden>
                  <div
                    className="h-full rounded-full"
                    style={{
                      width: `${max > 0 ? Math.round((r.deviations / max) * 100) : 0}%`,
                      background: CONF_COLORS.chart,
                      opacity: 0.75,
                    }}
                  />
                </div>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {more}
    </>
  );
}

function VariantTable({ logId, rows }: { logId: string; rows: PerVariant[] }) {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const [page, more] = usePaged(rows);
  const toggle = (id: string) =>
    setOpen((prev) => {
      const next = new Set(prev);
      if (!next.delete(id)) next.add(id);
      return next;
    });

  return (
    <>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="text-xs">Variant</TableHead>
            <NumberHead label="Cases" />
            <NumberHead label="Avg fitness" />
            <NumberHead label="Deviations" />
          </TableRow>
        </TableHeader>
        <TableBody>
          {page.map((r, i) => {
            const isOpen = open.has(r.variant_id);
            return (
              <Fragment key={r.variant_id}>
                <TableRow className="cursor-pointer" onClick={() => toggle(r.variant_id)}>
                  <TableCell>
                    <span className="inline-flex items-center gap-1.5">
                      {/* The row takes the click; the button makes it reachable by keyboard. */}
                      <button
                        type="button"
                        aria-expanded={isOpen}
                        className="inline-flex cursor-pointer items-center gap-1.5 rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        <ChevronRight
                          className={cn("size-3.5 text-muted-foreground", isOpen && "rotate-90")}
                          aria-hidden
                        />
                        <span className="font-medium">Variant {i + 1}</span>
                        <span className="text-xs text-muted-foreground">
                          · {r.activities.length} {r.activities.length === 1 ? "step" : "steps"}
                        </span>
                      </button>
                      <Link
                        href={variantHref(logId, r.variant_id)}
                        title="Open variant view"
                        aria-label={`Open variant view for variant ${i + 1}`}
                        className="rounded-sm p-0.5 text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <ArrowUpRight className="size-3.5" aria-hidden />
                      </Link>
                    </span>
                  </TableCell>
                  <TableCell className={NUMBER_CELL}>{formatNumber(r.n_cases)}</TableCell>
                  <TableCell className={NUMBER_CELL}>{r.avg_fitness.toFixed(3)}</TableCell>
                  <TableCell className={NUMBER_CELL}>{formatNumber(r.deviations)}</TableCell>
                </TableRow>
                {isOpen && (
                  <TableRow className="bg-muted/20 hover:bg-muted/20">
                    <TableCell colSpan={4} className="whitespace-normal">
                      <div className="flex flex-wrap items-center gap-1">
                        {r.activities.map((a, idx) => (
                          <Fragment key={idx}>
                            {idx > 0 && <span className="text-muted-foreground">→</span>}
                            <Link
                              href={activityHref(logId, a)}
                              className="rounded bg-background/70 px-1.5 py-0.5 font-mono text-[11px] underline-offset-2 hover:underline"
                            >
                              {a}
                            </Link>
                          </Fragment>
                        ))}
                      </div>
                    </TableCell>
                  </TableRow>
                )}
              </Fragment>
            );
          })}
        </TableBody>
      </Table>
      {more}
    </>
  );
}
