import { ActivityChart, StorageChart, TokensChart } from "@/components/UsageCharts";
import { DaysPicker, ErrorNotice, QuotaBar, StatCard, TrendBadge } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { formatBytes, formatNumber, parseDays } from "@searchsvc/shared/format";
import { ApiError } from "@searchsvc/shared/http";
import type { TenantDetail, UsageSeries } from "@searchsvc/shared/types";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

export default async function UsagePage({ searchParams }: Props) {
  const days = parseDays((await searchParams).days);
  const [overview, usage] = await Promise.all([
    tryApi<TenantDetail>("/v1/admin/overview"),
    tryApi<UsageSeries>("/v1/admin/usage", { query: { days } }),
  ]);
  if (overview instanceof ApiError) return <ErrorNotice error={overview} />;
  if (usage instanceof ApiError) return <ErrorNotice error={usage} />;
  const { tenant, stats } = overview;

  return (
    <>
      <header className="page-header">
        <div>
          <h1>Usage</h1>
          <p className="muted">
            {tenant.name || tenant.tenant_id} · plan <strong>{tenant.plan}</strong>
          </p>
        </div>
        <DaysPicker days={days} base="/usage" />
      </header>

      <section className="stats">
        <StatCard label="Storage" value={formatBytes(tenant.used_bytes)} hint={`of ${formatBytes(tenant.quota_bytes)}`} />
        <StatCard label="Files" value={formatNumber(stats.files)} hint={`${formatNumber(stats.versions)} versions`} />
        <StatCard label="Active users" value={formatNumber(stats.users_active)}
          hint={stats.users_deactivated ? `${stats.users_deactivated} deactivated` : undefined} />
        <StatCard label={`Searches (${days}d)`} value={formatNumber(usage.totals.searches)} />
        <StatCard label={`Questions (${days}d)`} value={formatNumber(usage.totals.asks)}
          hint={`${formatNumber(usage.totals.llm_tokens)} LLM tokens`} />
      </section>

      <section className="card">
        <h2>Storage</h2>
        <QuotaBar pct={tenant.used_pct} />
        <StorageChart points={usage.points} />
      </section>

      <section className="card">
        <h2>
          Activity <TrendBadge points={usage.points} field="searches" />
        </h2>
        <ActivityChart points={usage.points} />
      </section>

      <section className="card">
        <h2>LLM tokens</h2>
        <TokensChart points={usage.points} />
      </section>
      <p className="muted small">Daily figures are UTC and refreshed hourly.</p>
    </>
  );
}
