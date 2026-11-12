import Link from "next/link";

import { setTenantStatus } from "@/app/actions";
import { TenantForm } from "@/components/TenantForm";
import { ActivityChart, StorageChart } from "@/components/UsageCharts";
import { DaysPicker, ErrorNotice, QuotaBar, StatCard, StatusPill } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { formatBytes, formatNumber, formatTime, parseDays } from "@giodat/shared/format";
import { ApiError } from "@giodat/shared/http";
import type { TenantDetail, UsageSeries } from "@giodat/shared/types";

type Props = {
  params: Promise<{ tenantId: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
};

export default async function TenantPage({ params, searchParams }: Props) {
  const { tenantId } = await params;
  const days = parseDays((await searchParams).days);
  const id = encodeURIComponent(tenantId);
  const [detail, usage] = await Promise.all([
    tryApi<TenantDetail>(`/v1/platform/tenants/${id}`),
    tryApi<UsageSeries>(`/v1/platform/tenants/${id}/usage`, { query: { days } }),
  ]);
  if (detail instanceof ApiError) return <ErrorNotice error={detail} />;
  if (usage instanceof ApiError) return <ErrorNotice error={usage} />;
  const { tenant, stats } = detail;
  const suspended = tenant.status === "suspended";

  return (
    <>
      <p><Link href="/platform">← All tenants</Link> · <Link href={`/platform/${id}/billing`}>Billing</Link></p>
      <header className="page-header">
        <div>
          <h1>{tenant.name || tenant.tenant_id} <StatusPill status={tenant.status} /></h1>
          <p className="muted">
            <code>{tenant.tenant_id}</code> · created {formatTime(tenant.created_at)}
          </p>
        </div>
        <DaysPicker days={days} base={`/platform/${id}`} />
      </header>

      <section className="stats">
        <StatCard label="Storage" value={formatBytes(tenant.used_bytes)} hint={`of ${formatBytes(tenant.quota_bytes)}`} />
        <StatCard label="Files" value={formatNumber(stats.files)} hint={`${formatNumber(stats.versions)} versions`} />
        <StatCard label="Active users" value={formatNumber(stats.users_active)} />
        <StatCard label={`Questions (${days}d)`} value={formatNumber(usage.totals.asks)}
          hint={`${formatNumber(usage.totals.llm_tokens)} LLM tokens`} />
      </section>

      <section className="card">
        <h2>Storage</h2>
        <QuotaBar pct={tenant.used_pct} />
        <StorageChart points={usage.points} />
      </section>
      <section className="card">
        <h2>Activity</h2>
        <ActivityChart points={usage.points} />
      </section>

      <section>
        <h2>Settings</h2>
        <TenantForm tenant={tenant} />
      </section>

      <section className="card danger-zone">
        <h2>{suspended ? "Reactivate tenant" : "Suspend tenant"}</h2>
        <p className="muted">
          {suspended
            ? "Users regain access within 30 seconds."
            : "Every user of this tenant is refused within 30 seconds. Data is kept."}
        </p>
        <form action={setTenantStatus.bind(null, tenant.tenant_id, suspended ? "active" : "suspended")}>
          <button className={suspended ? "primary" : "danger"}>{suspended ? "Reactivate" : "Suspend"}</button>
        </form>
      </section>
    </>
  );
}
