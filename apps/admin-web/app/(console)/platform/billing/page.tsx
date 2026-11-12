import Link from "next/link";

import { ErrorNotice } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { formatNumber } from "@giodat/shared/format";
import { ApiError } from "@giodat/shared/http";
import type { BillingOverview } from "@giodat/shared/types";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

function lastMonth(): string {
  const d = new Date();
  d.setUTCDate(1);
  d.setUTCMonth(d.getUTCMonth() - 1);
  return d.toISOString().slice(0, 7);
}

/** Operators: every tenant's closed numbers for a period, whether it's linked and sent. */
export default async function BillingOverviewPage({ searchParams }: Props) {
  const raw = (await searchParams).period;
  const period = typeof raw === "string" && /^\d{4}-\d{2}$/.test(raw) ? raw : lastMonth();
  const view = await tryApi<BillingOverview>("/v1/platform/billing", { query: { period } });
  if (view instanceof ApiError) return <ErrorNotice error={view} />;
  return (
    <>
      <header className="page-header">
        <div>
          <h1>Billing · {view.period}</h1>
          <p className="muted">Closed three days after the month ends; sent to billing for linked tenants.</p>
        </div>
      </header>
      <section className="card">
        {view.tenants.length ? (
          <table>
            <thead><tr><th>Tenant</th><th>Seats</th><th>Storage (GB-months)</th><th>Linked</th><th>Sent</th></tr></thead>
            <tbody>
              {view.tenants.map((t) => (
                <tr key={t.tenant_id}>
                  <td><Link href={`/platform/${encodeURIComponent(t.tenant_id)}/billing?period=${view.period}`}>{t.tenant_id}</Link></td>
                  <td>{formatNumber(t.seats)}</td><td>{t.storage_gb_months}</td>
                  <td>{t.linked ? "yes" : "no"}</td><td>{t.pushed ? "yes" : t.linked ? "pending" : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <p className="muted">Not closed yet (or nothing to bill).</p>}
      </section>
    </>
  );
}
