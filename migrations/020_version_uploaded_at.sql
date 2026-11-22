-- When a version's bytes were in storage (it left `pending` for a live status: verified, or a restore's copy made).
-- Billed storage counts a version for a day only if this is before the day's end (ADR 62): a reservation isn't bytes
-- held. Expand only, no backfill: an empty value falls back to updated_at, which is never earlier than the arrival
-- (older code still running during a rollout doesn't set it; the fallback only ever underbills).
ALTER TABLE file_versions ADD COLUMN IF NOT EXISTS uploaded_at double precision;
