import Link from "next/link";

import { StatCard } from "@/components/ui";
import { formatNumber } from "@giodat/shared/format";
import type { BillingView } from "@giodat/shared/types";

/** A tenant's metered usage for one period, its seats, adjustments and the closed periods (DESIGN_LOG 53).
 * Quantities only: prices live with the billing provider. Text nodes only (seat ids and reasons are user data). */
export function BillingPanel({ view, base }: { view: BillingView; base: string }) {
  const p = view.period;
  const models = Object.entries(p.ai_tokens);
  const operator = p.pushed !== undefined; // the API sends the sent status to operators only
  return (
    <>
      <p className="muted">
        Billing period <strong>{p.period}</strong> (UTC month) ·{" "}
        {!p.closed ? "open: so far" : p.pushed === undefined ? "closed" : p.pushed ? "closed, sent to billing" : "closed, not sent yet"}
      </p>
      <section className="stats">
        <StatCard label="Seats" value={formatNumber(p.seats)} hint="users who acted this period" />
        <StatCard label="Storage" value={`${p.storage_gb_months} GB-months`} hint="daily average" />
        {models.map(([model, t]) => (
          <StatCard key={model} label={`AI tokens · ${model}`} value={formatNumber(t.input + t.output)}
            hint={`${formatNumber(t.input)} in · ${formatNumber(t.output)} out`} />
        ))}
      </section>

      <section className="card">
        <h2>Seats ({formatNumber(p.seat_list.length)})</h2>
        {p.seat_list.length ? (
          <ul className="seat-list">{p.seat_list.map((s, i) => <li key={`${s}-${i}`}>{s}</li>)}</ul>
        ) : <p className="muted">Nobody acted in this period yet.</p>}
      </section>

      {p.adjustments.length ? (
        <section className="card">
          <h2>Adjustments</h2>
          <table>
            <thead><tr><th>Meter</th><th>Amount</th><th>Reason</th><th>By</th></tr></thead>
            <tbody>
              {p.adjustments.map((a, i) => (
                <tr key={i}><td>{a.meter}</td><td>{a.amount}</td><td>{a.reason}</td><td>{a.actor_id ?? "an operator"}</td></tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : null}

      <section className="card">
        <h2>Closed periods</h2>
        {view.closed_periods.length ? (
          <table>
            <thead><tr><th>Period</th><th>Seats</th><th>Storage (GB-months)</th>{operator ? <th>Sent</th> : null}</tr></thead>
            <tbody>
              {view.closed_periods.map((c) => (
                <tr key={c.period}>
                  <td><Link href={`${base}?period=${encodeURIComponent(c.period)}`}>{c.period}</Link></td>
                  <td>{formatNumber(c.seats)}</td><td>{c.storage_gb_months}</td>
                  {operator ? <td>{c.pushed ? "yes" : "not yet"}</td> : null}
                </tr>
              ))}
            </tbody>
          </table>
        ) : <p className="muted">None yet: a month closes three days after it ends.</p>}
      </section>
    </>
  );
}
