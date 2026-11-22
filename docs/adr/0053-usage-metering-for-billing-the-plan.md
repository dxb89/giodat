# 53. Usage metering for billing: the plan

- Date: 2026-11-12
- Status: Accepted; built 2026-11-12 (STATUS); billed storage (missed days, bytes held at a day's end, rounding) amended by ADR 62

Settled with the user in a grilling session; not built yet (STATUS). Terms: GLOSSARY "Billing".
- **Giodat meters, a billing provider prices and invoices.** Giodat is the source of truth for what was used, never
  for what it costs: allowances and overage prices live in the provider's price plans. Billing never blocks usage
  (the quota and rate limits keep protecting the system; a metering bug can't lock a customer out).
- **Meters:** seats (a user who acted in the period: any audit event with them as the actor; once per period),
  storage (the daily end-of-day snapshots averaged over every day of the month, decimal GB-months, 3 decimals; days
  before a tenant existed count as zero), AI input tokens and AI output tokens per model (recorded separately on every
  ask from release; a degraded answer meters nothing). Searches, uploads and downloads stay usage, not billed.
- **Billing period:** the calendar month, UTC. **Close:** 3 days after it ends, each tenant's meters are frozen; the
  frozen record is what's billed, forever, and never recomputed (the audit log is pruned after ~13 months, and a
  recount after that would be wrong). Corrections are **adjustments**: separate, dated, with a reason, recorded by
  operators only (the operator console, audited); for now operators apply them in the provider by hand (providers
  differ on corrections). First billed period: the first full month after release.
- **Push:** after the close, through a provider-neutral port, never in a request, idempotent per tenant, period and
  meter. Built with the closed rows as the queue, not the outbox (the user's choice at build time: no new topic,
  worker or credentials): housekeeping pushes each closed, unpushed period of a linked tenant and marks it; the close never waits for the provider; an unsent push alerts after a day. A tenant is
  pushed only once an operator set its billing customer id. First version: a fake adapter writing a file; a real
  provider is one adapter later. Operators can download a period.
- **Who sees what:** tenant admins their own tenant's running totals ("so far"), closed periods, adjustments and seat
  lists, as quantities, never prices; operators every tenant plus close and push status.
- **Records:** closed periods and adjustments kept 10 years (a setting), even after the tenant is deleted. Each
  closed period keeps its seat list (user ids) to answer disputes. A user's purge replaces their id in every list
  with "an erased user (purged on <date>)": the list keeps its length, the count matches it, nothing identifies the
  person. A tenant still disputing gets a manual adjustment; disputes over erased users should be rare.
- **Structure:** metering extends the usage area (modules beside `usage.py`, per the 2026-11-03 folder ruling); the
  billing provider is a new external system: a port, its adapters, the fake.
- **Settled while building (the reviews, the user's rulings of 2026-11-12):** a purged user gets an erased seat
  (migration 019) that stands for them from then on: the rollup counts them by it, so a day they acted on keeps their
  seat and their id never comes back from the audit log. A purge is for good as far as billing goes: reactivated,
  they still count as the erased user, and a second purge keeps the first date. A purge without an erased seat (still
  running, or finished before 019, whose seats are 018's placeholders) is never counted by id; the cost is one
  uncounted day for a purge running at the upgrade. A missed close is caught up on the next run, but never for a
  month past the retention (its record and rollups may be gone; closing it again would push it twice). The CSV
  download is audited (`billing.export`) and refused without its audit entry, like the other data-returning reads.
