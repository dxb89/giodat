import { tryApi } from "@/lib/api";
import { ApiError } from "@giodat/shared/http";
import type { BillingExport } from "@giodat/shared/types";

/** Operators download a period as CSV: the API builds it (and refuses anyone else), this only makes it a file. */
export async function GET(request: Request): Promise<Response> {
  const period = new URL(request.url).searchParams.get("period") ?? "";
  if (!/^\d{4}-\d{2}$/.test(period)) return new Response("period must be YYYY-MM", { status: 400 });
  const out = await tryApi<BillingExport>("/v1/platform/billing/export", { query: { period } });
  if (out instanceof ApiError) return new Response(out.message, { status: out.status });
  return new Response(out.csv, {
    headers: {
      "Content-Type": "text/csv; charset=utf-8",
      "Content-Disposition": `attachment; filename="billing-${period}.csv"`,
      "Cache-Control": "no-store",
    },
  });
}
