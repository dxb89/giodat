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
  versions whose bytes had arrived by then and that hadn't ended by then. It catches what the hourly snapshot can't:
  bytes deleted in the day's last hour, and reservations (counted in `used_bytes`) whose bytes arrived after
  midnight or never. A deletion after the day ended doesn't lower it: the day held those bytes. The next day's
  rollup does it for yesterday; the close does it for every day of the month first, so a snapshot no re-roll
  lowered (housekeeping down from that evening past the next day) isn't frozen.
- **When bytes arrived and when a version ended** are two new columns, set by both repositories:
  `file_versions.uploaded_at` (migration 020) when a version leaves `pending` for a live status (a restore: once
  its copy is made), and `ended_at` (migration 021) when it goes from live to dead. Older rows fall back so that
  they can only underbill: a live version without `uploaded_at` uses `updated_at` (never earlier than the arrival),
  and ending it stamps that value, so existing data keeps the days it was kept; a dead version without `ended_at`
  never counts.
- **Rounding** of the month's GB-months to 3 decimals goes down, not half up: at most 0.001 GB-months under.

Only storage changes: files, versions and users aren't billed and keep ADR 53's rule. Periods closed before this
change stay as frozen (ADR 53: never recomputed).

Cost: a day no run recorded bills no storage at all, a whole day for each tenant; bytes that arrive in a day's last
minutes count from the next day, and versions that ended before migration 021 aren't counted for the days before
they ended. The times come from the hosts' clocks (kept by NTP): a delete within seconds of midnight stamped by a
fast clock counts for that day, one way left to bill over, by seconds' worth of a day; no clock removes it. The
other: a restore made before this change and still not indexed has an `updated_at` from before its copy finished, so
a copy that ran across midnight counts for that day, by as long as the copy took. Settling reads every version once
per call, whatever the number of days (each adds its size from its arrival's day and takes it off from its end's; a
day holds the running sum): about 4 s at 3M versions, so the rollup and the close run it with a longer statement
timeout of their own; a daily total kept per version event is the upgrade (a `shortcut:` in `postgres.py`).
