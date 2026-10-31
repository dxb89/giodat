import Link from "next/link";

import { formatPct, quotaLevel, trend } from "@searchsvc/shared/format";
import type { ApiError } from "@searchsvc/shared/http";
import type { UsagePoint } from "@searchsvc/shared/types";

export function StatCard({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="card stat">
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {hint ? <div className="stat-hint">{hint}</div> : null}
    </div>
  );
}

export function QuotaBar({ pct }: { pct: number | null }) {
  const level = quotaLevel(pct);
  return (
    <div className={`quota quota-${level}`} role="meter" aria-valuenow={pct ?? 0} aria-valuemin={0} aria-valuemax={100}>
      <div className="quota-fill" style={{ width: `${Math.min(100, pct ?? 0)}%` }} />
      <span className="quota-label">{formatPct(pct)} of quota</span>
    </div>
  );
}

export function TrendBadge({ points, field }: { points: UsagePoint[]; field: keyof UsagePoint }) {
  const t = trend(points, field);
  if (t === null) return null;
  return <span className={t >= 0 ? "trend up" : "trend down"}>{t >= 0 ? "▲" : "▼"} {Math.abs(t)}%</span>;
}

export function DaysPicker({ days, base }: { days: number; base: string }) {
  return (
    <nav className="segmented" aria-label="Time range">
      {[7, 30, 90].map((d) => (
        <Link key={d} href={`${base}?days=${d}`} className={d === days ? "active" : undefined}>
          {d}d
        </Link>
      ))}
    </nav>
  );
}

export function ErrorNotice({ error }: { error: ApiError }) {
  if (error.isForbidden) {
    return (
      <div className="notice warn">
        <strong>No access.</strong> {error.message}. Ask your identity administrator for the right role.
      </div>
    );
  }
  return (
    <div className="notice error">
      <strong>Something went wrong.</strong> {error.message} <span className="muted">({error.code})</span>
    </div>
  );
}

export function StatusPill({ status }: { status: string }) {
  return <span className={`pill pill-${status}`}>{status}</span>;
}
