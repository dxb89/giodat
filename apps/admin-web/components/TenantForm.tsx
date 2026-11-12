"use client";

import { useActionState } from "react";

import { updateTenant, type ActionResult } from "@/app/actions";
import type { Tenant } from "@giodat/shared/types";

export function TenantForm({ tenant }: { tenant: Tenant }) {
  const [state, action, pending] = useActionState<ActionResult, FormData>(updateTenant, null);
  return (
    <form action={action} className="card form-grid">
      <input type="hidden" name="tenant_id" value={tenant.tenant_id} />
      <label>
        Name
        <input name="name" defaultValue={tenant.name} maxLength={200} />
      </label>
      <label>
        Plan
        <input name="plan" defaultValue={tenant.plan} maxLength={64} />
      </label>
      <label>
        Quota (GB)
        <input name="quota_gb" type="number" min="0.001" step="any"
          defaultValue={(tenant.quota_bytes / 1024 ** 3).toFixed(2)} />
      </label>
      <label>
        Rate-limit multiplier
        <input name="rate_multiplier" type="number" min="0.1" max="100" step="0.1"
          defaultValue={tenant.rate_multiplier} />
      </label>
      <label>
        Billing customer id
        <input name="billing_customer_id" defaultValue={tenant.billing_customer_id ?? ""} maxLength={200}
          placeholder="empty: metered, never sent to billing" />
      </label>
      <label>
        Keep old versions
        <input name="keep_versions" type="number" min="0" max="1000" step="1" defaultValue={tenant.keep_versions} />
      </label>
      <div className="form-actions">
        <button disabled={pending}>{pending ? "Saving…" : "Save changes"}</button>
        {state ? <span className={state.ok ? "ok" : "error"}>{state.message}</span> : null}
      </div>
    </form>
  );
}
