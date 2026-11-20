# 8. Admin console

- Date: 2026-11-01
- Status: Accepted

- **Monorepo app** (`apps/admin-web`) rather than a separate repo: tightly coupled to the admin API;
  one PR can change endpoint + client + UI. Split later if a separate team owns it.
- **Next.js (App Router) + Auth.js v5**: server components and server actions call the API
  server-side, so access tokens never reach browser JS (BFF pattern; no CORS).
- **Two admin audiences**: tenant admins (own tenant, public API) vs platform operators
  (cross-tenant routes mounted only on an internal API instance).
- **Usage history in Postgres** (`tenant_usage_daily`), rolled up from the audit log + snapshots,
  not Prometheus (per-tenant labels = cardinality explosion; not a system of record).
