# 62. Billed storage is never estimated upward

- Date: 2026-11-22
- Status: Accepted

ADR 53 bills storage as the month's average of each day's end-of-day snapshot. Two estimates in that path could bill
a tenant for bytes it didn't hold. The user would rather underbill than overbill at any chance. Common practice in
metering agrees: when a measurement is missing, bill the lower estimate and alert on the gap rather than guess.

- **A missed day.** When housekeeping (hourly) doesn't run for a whole UTC day, the next day's re-roll of yesterday
  wrote the live storage, so that morning's uploads were billed for the day before. Now a re-roll of a finished day
  records the bytes of the versions created before the day ended that are still live now. That is a lower bound of
  the day's end-of-day storage: a dead version never comes back (a restore makes a new version), so every version
  counted was live at midnight. Only bytes deleted between midnight and the re-roll are missed, in the tenant's
  favour.
- **The last hour of a normal day.** A day's snapshot comes from its last run, up to an hour before midnight, so a
  deletion in that hour was billed for that day. The same re-roll replaces the snapshot with the lower bound. That
  can be higher than the snapshot (uploads in the last hour, held at midnight) but never more than the day held, and
  each later re-roll can only lower it.
- **A day without a row.** Billing carried the previous day's snapshot into a day with no row. Over a multi-day
  outage (the re-roll covers yesterday only), that bills bytes deleted during the gap. Now such a day counts as zero,
  as the days before a tenant existed already did. The usage chart still carries snapshots forward: it's a display,
  not a bill.

Only storage changes: files, versions and users aren't billed and keep ADR 53's rule. Today's row keeps the hourly
snapshot of live bytes until its own re-roll the next day. Periods closed before this change stay as frozen (ADR 53:
never recomputed); open periods use the new rule from the next rollup.

Cost: a tenant is underbilled for a missed day's deletions, and pays nothing for a day no rollup recorded, which is
a whole day's storage over a long outage. Exact would be rebuilding storage at any instant from the version history
(when each version ended): not worth it at this load while housekeeping outages alert.
