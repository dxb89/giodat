// Formatting helpers (pure; unit-tested in format.test.ts).
import type { UsagePoint } from "./types";

const UNITS = ["B", "KB", "MB", "GB", "TB", "PB"];

export function formatBytes(bytes: number, digits = 1): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 100 ? 0 : digits)} ${UNITS[unit]}`;
}

export function formatNumber(n: number): string {
  if (!Number.isFinite(n)) return "—";
  if (Math.abs(n) >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (Math.abs(n) >= 10_000) return `${(n / 1_000).toFixed(1)}k`;
  return n.toLocaleString("en-US");
}

export function formatPct(pct: number | null | undefined): string {
  if (pct === null || pct === undefined || !Number.isFinite(pct)) return "—";
  return `${pct < 10 ? pct.toFixed(1) : Math.round(pct)}%`;
}

/** Unix seconds -> "2026-10-31 14:05 UTC" (stable across server/client). */
export function formatTime(unixSeconds: number): string {
  if (!unixSeconds) return "—";
  const d = new Date(unixSeconds * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(
    d.getUTCMinutes(),
  )} UTC`;
}

export function relativeTime(unixSeconds: number, nowSeconds = Date.now() / 1000): string {
  if (!unixSeconds) return "never";
  const s = Math.max(0, nowSeconds - unixSeconds);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  if (s < 86400 * 30) return `${Math.floor(s / 86400)}d ago`;
  return formatTime(unixSeconds).slice(0, 10);
}

/** "2026-10-31" -> "Oct 31" for chart axes. */
export function shortDay(day: string): string {
  const [y, m, d] = day.split("-").map(Number);
  if (!y || !m || !d) return day;
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${months[m - 1]} ${d}`;
}

export type QuotaLevel = "ok" | "warn" | "critical";

export function quotaLevel(pct: number | null | undefined): QuotaLevel {
  if (pct === null || pct === undefined) return "ok";
  if (pct >= 95) return "critical";
  if (pct >= 80) return "warn";
  return "ok";
}

/** Change between the first and second half of a series, e.g. "+12%" (null when no baseline). */
export function trend(points: UsagePoint[], key: keyof UsagePoint): number | null {
  if (points.length < 2) return null;
  const half = Math.floor(points.length / 2);
  const sum = (ps: UsagePoint[]) => ps.reduce((acc, p) => acc + (Number(p[key]) || 0), 0);
  const before = sum(points.slice(0, half));
  const after = sum(points.slice(points.length - half));
  if (before === 0) return null;
  return Math.round(((after - before) / before) * 100);
}

export const ALLOWED_DAYS = [7, 30, 90] as const;

export function parseDays(value: string | string[] | undefined, fallback = 30): number {
  const n = Number(Array.isArray(value) ? value[0] : value);
  return (ALLOWED_DAYS as readonly number[]).includes(n) ? n : fallback;
}

/** GB (form input) -> bytes, rejecting nonsense. */
export function gbToBytes(input: string): number | null {
  const gb = Number(input);
  if (!Number.isFinite(gb) || gb <= 0 || gb > 1_000_000) return null;
  return Math.round(gb * 1024 ** 3);
}

/** A text value from a form or other untyped input. Anything else (a File posted where a
 *  field was expected, an object, a missing value) is "", never "[object File]". */
export function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

export function first(value: string | string[] | undefined): string | undefined {
  return Array.isArray(value) ? value[0] : value;
}

/** Where to go after signing in: only a path on this site ("/files?x=1"),
 *  never another origin ("//evil.test", "https://…", "/\\evil.test"). */
export function safeNextPath(value: unknown, fallback = "/files"): string {
  if (typeof value !== "string" || value.length > 512) return fallback;
  if (!value.startsWith("/") || value.startsWith("//") || value.startsWith("/\\")) return fallback;
  // eslint-disable-next-line no-control-regex -- rejecting control characters is the point
  if (/[\u0000-\u001f]/.test(value)) return fallback;
  return value;
}
