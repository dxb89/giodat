-- When a version ended (left a live status for a dead one: rejected, failed, expired, deleted). With uploaded_at
-- (020) it says what a tenant held at any day's end: billed storage counts a version for a day if its bytes arrived
-- before the day ended and it hadn't ended by then (ADR 62). Expand only, no backfill: a dead version without it
-- (ended before this) never counts, which only underbills.
ALTER TABLE file_versions ADD COLUMN IF NOT EXISTS ended_at double precision;
