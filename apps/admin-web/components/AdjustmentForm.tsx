"use client";

import { useActionState } from "react";

import { addAdjustment, type ActionResult } from "@/app/actions";

/** Operators correct a closed period: a signed amount on one meter, with the reason (DESIGN_LOG 53). */
export function AdjustmentForm({ tenantId, period, meters }: { tenantId: string; period: string; meters: string[] }) {
  const [state, action, pending] = useActionState<ActionResult, FormData>(addAdjustment, null);
  return (
    <form action={action} className="card form-grid">
      <h2>Record an adjustment</h2>
      <input type="hidden" name="tenant_id" value={tenantId} />
      <input type="hidden" name="period" value={period} />
      <label>
        Meter
        <select name="meter" defaultValue="seats">
          {meters.map((m) => <option key={m} value={m}>{m}</option>)}
        </select>
      </label>
      <label>
        Amount (signed)
        <input name="amount" required inputMode="decimal" placeholder="-1" maxLength={40} />
      </label>
      <label>
        Reason
        <input name="reason" required maxLength={500} placeholder="what happened, for the tenant to read" />
      </label>
      <div className="form-actions">
        <button disabled={pending}>{pending ? "Recording…" : "Record"}</button>
        {state ? <span className={state.ok ? "ok" : "error"}>{state.message}</span> : null}
      </div>
    </form>
  );
}
