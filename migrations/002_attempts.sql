-- Reconciler re-kick counter per status (reset on every status change).
ALTER TABLE files ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0;
-- Housekeeping: purge sent outbox rows / expire idempotency keys efficiently.
CREATE INDEX IF NOT EXISTS outbox_sent_at ON outbox (sent_at) WHERE sent_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS files_idem_created ON files (created_at) WHERE idempotency_key IS NOT NULL;
