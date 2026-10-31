import Link from "next/link";

import { ActivityChart } from "@/components/UsageCharts";
import { DaysPicker, ErrorNotice, QuotaBar, StatCard, StatusPill } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { first, formatBytes, formatNumber, parseDays } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";
import type { Tenant, UsageSeries } from "@searchsvc/shared/types";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

export default async function PlatformPage({ searchParams }: Props) {
  const params = await searchParams;
  const days = parseDays(params.days);
  const q = first(params.q) ?? "";
  const status = first(params.status) ?? "";
  const [tenants, usage] = await Promise.all([
    tryApi<{ tenants: Tenant[]; next_cursor: string | null }>("/v1/platform/tenants", {
      query: { q, status, cursor: first(params.cursor), limit: 50 },
    }),
    tryApi<UsageSeries>("/v1/platform/usage", { query: { days } }),
  ]);
  if (tenants instanceof ApiError) return <ErrorNotice error={tenants} />;
  if (usage instanceof ApiError) return <ErrorNotice error={usage} />;
  const nextHref = tenants.next_cursor
    ? `/platform?${new URLSearchParams({ q, status, days: String(days), cursor: tenants.next_cursor }).toString()}`
    : null;

  return (
    <>
      <header className="page-header">
        <h1>Platform</h1>
        <DaysPicker days={days} base="/platform" />
      </header>
      <section className="stats">
        <StatCard label="Storage (all tenants)" value={formatBytes(usage.latest.storage_bytes)} />
        <StatCard label="Files" value={formatNumber(usage.latest.files)} />
        <StatCard label="Active users" value={formatNumber(usage.latest.users)} />
        <StatCard label={`Questions (${days}d)`} value={formatNumber(usage.totals.asks)}
          hint={`${formatNumber(usage.totals.llm_tokens)} LLM tokens`} />
      </section>
      <section className="card">
        <h2>Activity, all tenants</h2>
        <ActivityChart points={usage.points} />
      </section>

      <section>
        <header className="page-header">
          <h2>Tenants</h2>
          <form className="filters" method="get">
            <input type="hidden" name="days" value={days} />
            <input name="q" placeholder="Search tenant" defaultValue={q} maxLength={100} />
            <select name="status" defaultValue={status}>
              <option value="">All</option>
              <option value="active">Active</option>
              <option value="suspended">Suspended</option>
            </select>
            <button>Filter</button>
          </form>
        </header>
        <table className="table">
          <thead>
            <tr>
              <th>Tenant</th>
              <th>Plan</th>
              <th>Status</th>
              <th>Storage</th>
            </tr>
          </thead>
          <tbody>
            {tenants.tenants.map((t) => (
              <tr key={t.tenant_id}>
                <td>
                  <Link href={`/platform/${encodeURIComponent(t.tenant_id)}`}>{t.name || t.tenant_id}</Link>
                  <div className="muted small"><code>{t.tenant_id}</code></div>
                </td>
                <td>{t.plan}</td>
                <td><StatusPill status={t.status} /></td>
                <td className="wide">
                  {formatBytes(t.used_bytes)} / {formatBytes(t.quota_bytes)}
                  <QuotaBar pct={t.used_pct} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {nextHref ? <Link href={nextHref} className="pager">Next page →</Link> : null}
      </section>
    </>
  );
}
