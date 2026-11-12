import Link from "next/link";

import { AdjustmentForm } from "@/components/AdjustmentForm";
import { BillingPanel } from "@/components/BillingPanel";
import { ErrorNotice } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { ApiError } from "@giodat/shared/http";
import type { BillingView } from "@giodat/shared/types";

type Props = {
  params: Promise<{ tenantId: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
};

/** An operator's view of one tenant's billing: the customer link, the periods, adjustments to closed ones. */
export default async function TenantBillingPage({ params, searchParams }: Props) {
  const id = encodeURIComponent((await params).tenantId);
  const raw = (await searchParams).period;
  const period = typeof raw === "string" && /^\d{4}-\d{2}$/.test(raw) ? raw : undefined;
  const view = await tryApi<BillingView>(`/v1/platform/tenants/${id}/billing`, { query: period ? { period } : {} });
  if (view instanceof ApiError) return <ErrorNotice error={view} />;
  const p = view.period;
  const meters = ["seats", "storage", ...Object.keys(p.ai_tokens).flatMap((m) => [`ai_input:${m}`, `ai_output:${m}`])];
  return (
    <>
      <p><Link href={`/platform/${id}`}>← {view.tenant_id}</Link></p>
      <header className="page-header">
        <div>
          <h1>Billing · {view.tenant_id}</h1>
          <p className="muted">
            Billing customer: {view.billing_customer_id ? <code>{view.billing_customer_id}</code> : "not linked (metered, never sent)"}
          </p>
        </div>
      </header>
      <BillingPanel view={view} base={`/platform/${id}/billing`} operator />
      {p.closed ? <AdjustmentForm tenantId={view.tenant_id} period={p.period} meters={meters} /> : null}
    </>
  );
}
