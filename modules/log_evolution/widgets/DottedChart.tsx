"use client";

import { useEffect, useMemo, useRef, useState, type PointerEvent } from "react";
import { Check, ListFilter } from "lucide-react";
import { Popover } from "radix-ui";

import { CHART_CHROME, ChartFrame, LegendDot } from "@/components/dashboards/kit";
import { cn } from "@/lib/cn";
import { formatNumber } from "@/lib/format";

import { activityColor, formatDay, formatMinute, useDotted, type LogDotted } from "../panel/queries";

const PAD = { left: 48, right: 8, top: 6, bottom: 20 };
const DOT_PX = 3;
/** How close the pointer must be to a dot to name it. */
const HIT_PX = 10;
const DAY_MS = 86_400_000;

/**
 * The classic dotted chart: one dot per event, x = time, y = case (ordered by
 * start time), colour = activity. Reveals batching, arrival patterns and drift
 * at a glance. `config.max_points` caps the rendered events (down-sampled above).
 */
export default function DottedChart({
  logId,
  config,
}: {
  logId: string;
  config?: Record<string, unknown>;
}) {
  const maxPoints = typeof config?.max_points === "number" ? config.max_points : 8000;
  const { data, isLoading, isError } = useDotted(logId, maxPoints);

  // Hidden activities (empty set = all visible, the default). Colours key off
  // the activity's index in the *full* list, so filtering never repaints the
  // surviving series.
  const [hidden, setHidden] = useState<ReadonlySet<string>>(new Set());
  const activities = data?.activities ?? [];

  return (
    <ChartFrame
      loading={isLoading}
      error={isError && !data}
      empty={!data || data.points.length === 0}
      emptyText="No events to chart for this log yet."
      legend={
        <>
          <ActivityFilter
            options={activities.map((name, i) => ({ name, color: activityColor(name, i) }))}
            hidden={hidden}
            onChange={setHidden}
          />
          {activities.map((name, i) =>
            hidden.has(name) ? null : (
              <LegendDot key={name} color={activityColor(name, i)} label={name} />
            ),
          )}
        </>
      }
      caption={
        data?.sampled
          ? `Showing ${formatNumber(data.points.length)} of ${formatNumber(data.total_events)} events (sampled).`
          : undefined
      }
    >
      {data && <DotPlot data={data} hidden={hidden} />}
    </ChartFrame>
  );
}

/** Whole-number axis steps of 1, 2 or 5 times a power of ten, about four of them. */
function caseTicks(max: number): number[] {
  const raw = Math.max(1, max / 4);
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw) ?? raw;
  return Array.from({ length: Math.floor(max / step) + 1 }, (_, i) => i * step);
}

/** One canvas instead of one SVG element per event: 8,000 dots were 24,000 DOM nodes. */
function DotPlot({ data, hidden }: { data: LogDotted; hidden: ReadonlySet<string> }) {
  const box = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const [size, setSize] = useState({ w: 0, h: 0 });
  const [hover, setHover] = useState<number | null>(null);
  const { points, activities } = data;

  useEffect(() => {
    if (!box.current) return;
    const observer = new ResizeObserver(([entry]) =>
      setSize({ w: Math.floor(entry.contentRect.width), h: Math.floor(entry.contentRect.height) }),
    );
    observer.observe(box.current);
    return () => observer.disconnect();
  }, []);

  const plot = useMemo(() => {
    let t0 = Infinity;
    let t1 = -Infinity;
    for (const p of points) {
      if (p.t < t0) t0 = p.t;
      if (p.t > t1) t1 = p.t;
    }
    const w = Math.max(0, size.w - PAD.left - PAD.right);
    const h = Math.max(0, size.h - PAD.top - PAD.bottom);
    const lastCase = Math.max(0, data.n_cases - 1);
    const x = (t: number) => PAD.left + ((t - t0) / (t1 - t0 || 1)) * w;
    const y = (rank: number) => PAD.top + (rank / (lastCase || 1)) * h;
    const parts = w < 420 ? 2 : 4;
    return {
      w,
      h,
      t0,
      t1,
      xs: Float32Array.from(points, (p) => x(p.t)),
      ys: Float32Array.from(points, (p) => y(p.y)),
      xTicks:
        t1 > t0
          ? Array.from({ length: parts + 1 }, (_, i) => t0 + ((t1 - t0) * i) / parts).map((t) => ({
              at: x(t),
              label: (t1 - t0 < parts * DAY_MS ? formatMinute : formatDay)(t),
            }))
          : [{ at: x(t0), label: formatMinute(t0) }],
      yTicks: caseTicks(lastCase).map((rank) => ({ at: y(rank), label: formatNumber(rank) })),
    };
  }, [points, data.n_cases, size]);

  useEffect(() => {
    const el = canvas.current;
    const ctx = el?.getContext("2d");
    if (!el || !ctx || plot.w <= 0 || plot.h <= 0) return;

    const draw = () => {
      const scale = window.devicePixelRatio || 1;
      el.width = size.w * scale;
      el.height = size.h * scale;
      ctx.scale(scale, scale);
      // A canvas cannot read CSS variables, so the element resolves each colour first.
      const resolve = (color: string) => {
        el.style.color = color;
        return getComputedStyle(el).color;
      };

      ctx.fillStyle = resolve(CHART_CHROME.grid);
      for (const t of plot.xTicks) ctx.fillRect(Math.round(t.at), PAD.top, 1, plot.h);
      for (const t of plot.yTicks) ctx.fillRect(PAD.left, Math.round(t.at), plot.w, 1);

      // "Other" is last in the list and often the largest: drawn first, it stays behind.
      const order = activities.map((_, i) => i);
      if (activities[order.length - 1] === "Other") order.unshift(order.pop()!);
      for (const a of order) {
        if (hidden.has(activities[a])) continue;
        ctx.fillStyle = resolve(activityColor(activities[a], a));
        for (let i = 0; i < points.length; i++) {
          if (points[i].a !== a) continue;
          ctx.fillRect(plot.xs[i] - DOT_PX / 2, plot.ys[i] - DOT_PX / 2, DOT_PX, DOT_PX);
        }
      }
    };

    draw();
    // Light and dark swap the CSS variables without rendering this component.
    const theme = new MutationObserver(draw);
    theme.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
    return () => theme.disconnect();
  }, [plot, size, points, activities, hidden]);

  useEffect(() => setHover(null), [plot, hidden]);

  const onPointer = (e: PointerEvent<HTMLDivElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const px = e.clientX - rect.left;
    const py = e.clientY - rect.top;
    let best: number | null = null;
    let distance = HIT_PX ** 2;
    for (let i = 0; i < points.length; i++) {
      const d = (plot.xs[i] - px) ** 2 + (plot.ys[i] - py) ** 2;
      if (d < distance && !hidden.has(activities[points[i].a])) {
        best = i;
        distance = d;
      }
    }
    setHover(best);
  };

  const at = hover === null ? null : points[hover];
  const left = hover === null ? 0 : plot.xs[hover];
  const top = hover === null ? 0 : plot.ys[hover];

  return (
    <div
      ref={box}
      role="img"
      aria-label={`Dotted chart: ${formatNumber(points.length)} events of ${formatNumber(data.n_cases)} cases, ${formatDay(plot.t0)} to ${formatDay(plot.t1)}`}
      className="relative h-full w-full overflow-hidden text-[10px] text-muted-foreground"
      onPointerMove={onPointer}
      onPointerDown={onPointer}
      onPointerLeave={() => setHover(null)}
    >
      {/* No transition: with one, a colour read right after it was set is still the old one. */}
      <canvas ref={canvas} className="absolute inset-0 h-full w-full transition-none" />
      {plot.yTicks.map((t) => (
        <span
          key={t.label}
          className="absolute -translate-y-1/2 tabular-nums"
          style={{ top: t.at, right: size.w - PAD.left + 6 }}
        >
          {t.label}
        </span>
      ))}
      {plot.xTicks.map((t, i) => (
        <span
          key={i}
          className={cn(
            "absolute bottom-0 whitespace-nowrap tabular-nums",
            i > 0 && (i === plot.xTicks.length - 1 ? "-translate-x-full" : "-translate-x-1/2"),
          )}
          style={{ left: t.at }}
        >
          {t.label}
        </span>
      ))}
      {at && (
        <>
          <span
            className="pointer-events-none absolute size-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-foreground"
            style={{ left, top }}
          />
          <div
            className="pointer-events-none absolute z-10 max-w-60 rounded-md border bg-popover px-2.5 py-1.5 text-xs text-popover-foreground shadow-md"
            style={{
              ...(left > size.w / 2 ? { right: size.w - left + 10 } : { left: left + 10 }),
              ...(top > size.h / 2 ? { bottom: size.h - top + 10 } : { top: top + 10 }),
            }}
          >
            <div className="truncate font-medium">{activities[at.a]}</div>
            <div>{formatMinute(at.t)}</div>
            <div className="text-muted-foreground">Case {formatNumber(at.y)}</div>
          </div>
        </>
      )}
    </div>
  );
}

// Multi-select dropdown for the legend row: a popover with a checkable
// activity list, defaulting to everything visible. Built on the raw radix
// `Popover` primitive (the shadcn popover/checkbox wrappers aren't bundler
// runtime-externals), styled to match `components/ui/popover.tsx`.
function ActivityFilter({
  options,
  hidden,
  onChange,
}: {
  options: { name: string; color: string }[];
  hidden: ReadonlySet<string>;
  onChange: (next: ReadonlySet<string>) => void;
}) {
  const toggle = (name: string) => {
    const next = new Set(hidden);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    onChange(next);
  };
  const visible = options.length - options.filter((o) => hidden.has(o.name)).length;
  const filtered = visible < options.length;

  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <button
          type="button"
          className={cn(
            "inline-flex h-5 cursor-pointer items-center gap-1 rounded border bg-card px-1.5 text-[10px] font-medium transition-colors outline-none hover:bg-accent hover:text-accent-foreground focus-visible:ring-1 focus-visible:ring-ring",
            filtered ? "text-foreground" : "text-muted-foreground",
          )}
          aria-label={
            filtered ? `Activities: ${visible} of ${options.length} shown` : "Activities: all shown"
          }
          title="Choose which activities are shown"
        >
          <ListFilter className="size-3" aria-hidden />
          {filtered ? (
            <span className="tabular-nums">
              {visible}/{options.length}
            </span>
          ) : (
            "Activities"
          )}
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="start"
          sideOffset={4}
          className="z-50 w-56 origin-(--radix-popover-content-transform-origin) rounded-md border bg-popover p-1 text-popover-foreground shadow-md outline-hidden data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95 data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=open]:zoom-in-95"
        >
          {filtered && (
            <button
              type="button"
              onClick={() => onChange(new Set())}
              className="flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs font-medium text-primary outline-none hover:bg-accent hover:text-accent-foreground focus-visible:bg-accent focus-visible:text-accent-foreground"
            >
              Show all {options.length}
            </button>
          )}
          {visible > 0 && (
            <button
              type="button"
              onClick={() => onChange(new Set(options.map((o) => o.name)))}
              className="flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs font-medium text-primary outline-none hover:bg-accent hover:text-accent-foreground focus-visible:bg-accent focus-visible:text-accent-foreground"
            >
              Hide all {options.length}
            </button>
          )}
          <div className="max-h-56 overflow-y-auto">
            {options.map((o) => {
              const on = !hidden.has(o.name);
              return (
                <button
                  key={o.name}
                  type="button"
                  role="checkbox"
                  aria-checked={on}
                  onClick={() => toggle(o.name)}
                  className={cn(
                    "flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left text-xs outline-none hover:bg-accent hover:text-accent-foreground focus-visible:bg-accent focus-visible:text-accent-foreground",
                    on ? "font-medium" : "text-muted-foreground",
                  )}
                >
                  <Check className={cn("size-3.5 shrink-0", on ? "opacity-100" : "opacity-0")} />
                  <span
                    aria-hidden
                    className="inline-block size-2.5 shrink-0 rounded-[2px]"
                    style={{ backgroundColor: o.color }}
                  />
                  <span className="truncate" title={o.name}>
                    {o.name}
                  </span>
                </button>
              );
            })}
          </div>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
