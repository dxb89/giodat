import { BillingPanel } from "@/components/BillingPanel";
import { ErrorNotice } from "@/components/ui";
import { tryApi } from "@/lib/api";
import { ApiError } from "@giodat/shared/http";
import type { BillingView } from "@giodat/shared/types";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

/** The tenant admin's metered usage (their own tenant only: the API decides). */
export default async function BillingPage({ searchParams }: Props) {
  const raw = (await searchParams).period;
  const period = typeof raw === "string" && /^\d{4}-\d{2}$/.test(raw) ? raw : undefined;
  const view = await tryApi<BillingView>("/v1/admin/billing", { query: period ? { period } : {} });
  if (view instanceof ApiError) return <ErrorNotice error={view} />;
  return (
    <>
      <header className="page-header">
        <h1>Billing</h1>
      </header>
      <BillingPanel view={view} base="/billing" operator={false} />
      <p className="muted small">Metered usage only: your invoice, with prices, comes from billing.</p>
    </>
  );
}
