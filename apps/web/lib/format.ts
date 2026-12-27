/**
 * Small formatting helpers shared across pages. Keep these dependency-free –
 * heavier date/locale code can come in if/when we add Intl.DateTimeFormat
 * customisation in Settings → General → Locale.
 */

export function formatNumber(n: number | null | undefined): string {
  if (n === null || n === undefined) return "–";
  return new Intl.NumberFormat().format(n);
}

/**
 * A point in time from an event log, as epoch ms (NaN if it is none).
 *
 * Logs hold wall-clock times without a zone (what the file says; UTC if the file gives an
 * offset). They travel as UTC, so read AND show them in UTC: in the viewer's zone, 09:43 in
 * the file would be 11:43 on the page, and differ from what modules compute from it.
 */
export function parseLogTime(value: unknown): number {
  if (typeof value === "number") return value;
  const s = String(value).trim();
  const iso = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(s) && !/(Z|[+-]\d{2}:?\d{2})$/i.test(s);
  return Date.parse(iso ? `${s.replace(" ", "T")}Z` : s);
}

/** A log's time as text, in the zone of the log (see `parseLogTime`). */
export function formatLogTime(
  value: unknown,
  options: Intl.DateTimeFormatOptions = { dateStyle: "medium", timeStyle: "medium" },
): string {
  if (value === null || value === undefined || value === "") return "–";
  const ms = parseLogTime(value);
  if (Number.isNaN(ms)) return String(value);
  return new Intl.DateTimeFormat(undefined, { ...options, timeZone: "UTC" }).format(ms);
}

export function formatDateRange(min: string | null, max: string | null): string {
  if (!min || !max) return "–";
  const a = parseLogTime(min);
  const b = parseLogTime(max);
  if (Number.isNaN(a) || Number.isNaN(b)) return "–";
  const fmt = new Intl.DateTimeFormat(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });
  if (fmt.format(a) === fmt.format(b)) return fmt.format(a);
  return `${fmt.format(a)} → ${fmt.format(b)}`;
}

/**
 * Naive UTC wall-clock string (`YYYY-MM-DDTHH:MM:SS`, no offset) for an epoch.
 *
 * Event-log data is stored as naive-UTC timestamps in Parquet, so filter/edit
 * literals sent to the backend (compared against DuckDB TIMESTAMP columns)
 * must be the instant's *UTC* components without an offset suffix. The same string is what
 * `<input type="datetime-local">` expects.
 */
export function toNaiveUtcString(ms: number): string {
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}` +
    `T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`
  );
}

const RELATIVE_THRESHOLDS: [number, Intl.RelativeTimeFormatUnit][] = [
  [60, "second"],
  [60 * 60, "minute"],
  [60 * 60 * 24, "hour"],
  [60 * 60 * 24 * 30, "day"],
  [60 * 60 * 24 * 365, "month"],
  [Number.POSITIVE_INFINITY, "year"],
];

export function formatRelative(iso: string | null | undefined): string {
  if (!iso) return "–";
  const ts = new Date(iso).getTime();
  if (Number.isNaN(ts)) return "–";
  const deltaSec = Math.round((ts - Date.now()) / 1000);
  const rtf = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
  const abs = Math.abs(deltaSec);

  for (let i = 0; i < RELATIVE_THRESHOLDS.length; i++) {
    const [limit, unit] = RELATIVE_THRESHOLDS[i];
    if (abs < limit) {
      const divisor = i === 0 ? 1 : RELATIVE_THRESHOLDS[i - 1][0];
      return rtf.format(Math.round(deltaSec / divisor), unit);
    }
  }
  return iso;
}

const SECONDS_PER_MINUTE = 60;
const SECONDS_PER_HOUR = 3600;
const SECONDS_PER_DAY = 86_400;
const SECONDS_PER_MONTH = SECONDS_PER_DAY * 30;
const SECONDS_PER_YEAR = SECONDS_PER_DAY * 365;

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "–";
  if (seconds === 0) return "0 s";

  const sign = seconds < 0 ? "-" : "";
  const abs = Math.abs(seconds);

  if (abs < 1e-3) {
    return `${sign}~${Math.round(abs * 1_000_000)} µs`;
  }
  if (abs < 1) {
    return `${sign}~${Math.round(abs * 1_000)} ms`;
  }
  if (abs < SECONDS_PER_MINUTE) {
    return `${sign}~${Math.round(abs)} s`;
  }
  if (abs < SECONDS_PER_HOUR) {
    const m = Math.floor(abs / SECONDS_PER_MINUTE);
    const s = Math.round(abs % SECONDS_PER_MINUTE);
    return s ? `${sign}~${m} min ${s} s` : `${sign}~${m} min`;
  }
  if (abs < SECONDS_PER_DAY) {
    const h = Math.floor(abs / SECONDS_PER_HOUR);
    const m = Math.round((abs % SECONDS_PER_HOUR) / SECONDS_PER_MINUTE);
    return m ? `${sign}~${h} h ${m} min` : `${sign}~${h} h`;
  }
  if (abs < SECONDS_PER_MONTH) {
    const d = Math.floor(abs / SECONDS_PER_DAY);
    const h = Math.round((abs % SECONDS_PER_DAY) / SECONDS_PER_HOUR);
    return h ? `${sign}~${d} d ${h} h` : `${sign}~${d} d`;
  }
  if (abs < SECONDS_PER_YEAR) {
    const mo = Math.floor(abs / SECONDS_PER_MONTH);
    const d = Math.round((abs % SECONDS_PER_MONTH) / SECONDS_PER_DAY);
    return d ? `${sign}~${mo} mo ${d} d` : `${sign}~${mo} mo`;
  }
  const y = Math.floor(abs / SECONDS_PER_YEAR);
  const mo = Math.round((abs % SECONDS_PER_YEAR) / SECONDS_PER_MONTH);
  return mo ? `${sign}~${y} y ${mo} mo` : `${sign}~${y} y`;
}

/** Seconds as the two largest units: "1d 2h", "3h 4m", "12m", "40s". */
export function formatDurationShort(seconds: number): string {
  if (!Number.isFinite(seconds)) return "—";
  const sign = seconds < 0 ? "-" : "";
  const s = Math.round(Math.abs(seconds));
  const d = Math.floor(s / 86_400);
  const h = Math.floor((s % 86_400) / 3_600);
  const m = Math.floor((s % 3_600) / 60);
  if (d) return `${sign}${d}d${h ? ` ${h}h` : ""}`;
  if (h) return `${sign}${h}h${m ? ` ${m}m` : ""}`;
  if (m) return `${sign}${m}m`;
  return `${sign}${s}s`;
}

/** The shared `value_format` option of every generic viz. `percent` is a 0-1
 * share, `percent100` is already 0-100, `duration` is seconds. */
export type ValueFormat =
  | "number"
  | "integer"
  | "percent"
  | "percent100"
  | "duration"
  | "datetime"
  | "text";

export const VALUE_FORMATS: ValueFormat[] = [
  "number",
  "integer",
  "percent",
  "percent100",
  "duration",
  "datetime",
  "text",
];

/** One value as text in `fmt` (default: numbers grouped, everything else as-is).
 * Any other `fmt` formats as a plain number. `decimals` fixes the fraction
 * digits of number/percent formats. */
export function formatValue(v: unknown, fmt?: ValueFormat | unknown, decimals?: number): string {
  if (v === null || v === undefined || v === "") return "—";
  if (fmt === "text") return String(v);
  if (fmt === "datetime") return formatLogTime(v);
  const n = typeof v === "number" ? v : typeof v === "string" && v.trim() !== "" ? Number(v) : NaN;
  if (!Number.isFinite(n)) return String(v);
  switch (fmt) {
    case "integer":
      return formatNumber(Math.round(n));
    case "percent":
      return `${(n * 100).toFixed(decimals ?? 1)}%`;
    case "percent100":
      return `${n.toFixed(decimals ?? 1)}%`;
    case "duration":
      return formatDurationShort(n);
    default:
      return decimals == null
        ? formatNumber(n)
        : new Intl.NumberFormat(undefined, {
            minimumFractionDigits: decimals,
            maximumFractionDigits: decimals,
          }).format(n);
  }
}

/** Format implied by a key name: `_s`/`_seconds` → duration, `_pct`/`_percent`
 * → percent100. Undefined when the name says nothing. */
export function inferFormat(key: string): ValueFormat | undefined {
  const k = key.toLowerCase();
  if (/(_s|_sec|_secs|_seconds)$/.test(k)) return "duration";
  if (/(_pct|_percent)$/.test(k)) return "percent100";
  return undefined;
}

/** A job's error without the Python exception class in front ("RuntimeError: No model
 * is available." -> "No model is available."). The jobs drawer keeps the full text. */
export function plainReason(error: string): string {
  return error.replace(/^(?:[A-Za-z_]\w*\.)*[A-Z]\w*(?:Error|Exception|Failed): (?=\S)/, "");
}
