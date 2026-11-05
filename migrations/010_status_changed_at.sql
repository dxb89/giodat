-- When a version's status last *changed* (updated_at also moves on same-status updates, e.g. the
-- reconciler's re-sends). progressed_past reads it: a re-send at a later stage isn't a file moving
-- past an earlier one. Expand-only and no backfill: an empty value falls back to updated_at, which
-- older code still running during a rollout keeps current (a copied value would go stale under it).
ALTER TABLE file_versions ADD COLUMN IF NOT EXISTS status_changed_at double precision;
CREATE INDEX IF NOT EXISTS file_versions_status_changed
    ON file_versions (status, (COALESCE(status_changed_at, updated_at)));
