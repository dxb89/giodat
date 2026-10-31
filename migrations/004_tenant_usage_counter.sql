-- O(1) quota: reserve/release bytes on the tenant row instead of SUM(files)
-- under an advisory lock on every upload.
ALTER TABLE tenants ADD COLUMN IF NOT EXISTS used_bytes bigint NOT NULL DEFAULT 0 CHECK (used_bytes >= 0);

-- tenants that only exist in `files` (created before 003) get a row
INSERT INTO tenants (tenant_id, name, quota_bytes, created_at, updated_at)
SELECT DISTINCT f.tenant_id, f.tenant_id, 10737418240,
       extract(epoch FROM now()), extract(epoch FROM now())
FROM files f
ON CONFLICT (tenant_id) DO NOTHING;

-- backfill from live files
UPDATE tenants t SET used_bytes = COALESCE((
    SELECT SUM(f.size) FROM files f
    WHERE f.tenant_id = t.tenant_id
      AND f.status NOT IN ('rejected', 'failed', 'expired', 'deleted')), 0);
