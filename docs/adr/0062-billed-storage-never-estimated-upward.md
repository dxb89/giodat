# 62. Billed storage is never estimated upward

- Date: 2026-11-22
- Status: Accepted

ADR 53 bills storage as the month's average of each day's end-of-day snapshot. Three paths in it could bill a tenant
for bytes it didn't hold. The user would rather underbill than overbill at any chance. Common practice in metering
agrees: when a measurement is missing, bill the lower amount and alert on the gap rather than estimate.

- **A day housekeeping never ran** gets storage 0. Its row comes from the next day's re-roll of yesterday, which
  used to write the live storage (so that morning's uploads were billed for the day before). Billing also counts a
  day without any row as zero instead of carrying the previous day's value into it (over a multi-day outage that
  billed bytes deleted during the gap). The usage chart still carries snapshots forward: it's a display, not a bill.
- **A day that has a snapshot** gets it lowered, never raised, to the bytes the tenant held at the day's end: the
  versions whose bytes had arrived by then and that are still live now. That is a lower bound: a dead version never
  comes back (a restore makes a new version), and a pending version is a reservation, not bytes. It catches what the
  hourly snapshot can't: bytes deleted in the day's last hour, and reservations (counted in `used_bytes`) whose
  bytes arrived after midnight or never. The next day's rollup does it for yesterday; the close does it for every
  day of the month first, so a snapshot no re-roll lowered (housekeeping down from that evening past the next day)
  isn't frozen.
- **When bytes arrived** is a new column, `file_versions.uploaded_at` (migration 020), set by both repositories when
  a version leaves `pending` for a live status. Versions from before it fall back to `updated_at`, which is never
  earlier than the arrival: the fallback can only underbill.

- **Rounding** of the month's GB-months to 3 decimals goes down, not half up: at most 0.001 GB-months under.

Only storage changes: files, versions and users aren't billed and keep ADR 53's rule. Periods closed before this
change stay as frozen (ADR 53: never recomputed).

Cost: a day no run recorded bills no storage at all, a whole day for each tenant; versions whose bytes arrived on
the day's last minutes count from the next day; deletions made after the day are missed in the tenant's favour.
The lower bound is one correlated sum per tenant and day, fine at this load (the index on files (tenant_id, status)
serves it); a running total per version event is the upgrade. Exact would be the storage at any instant from a
version history with end times: not worth it while housekeeping outages alert.
