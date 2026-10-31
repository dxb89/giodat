-- ============================================================ versions
-- `files` keeps identity; everything per upload moves to `file_versions`.
CREATE TABLE IF NOT EXISTS file_versions (
    file_id          text NOT NULL REFERENCES files (file_id) ON DELETE CASCADE,
    version          integer NOT NULL CHECK (version > 0),
    filename         text NOT NULL,
    mime             text NOT NULL,
    size             bigint NOT NULL CHECK (size > 0),
    sha256           text NOT NULL,
    status           text NOT NULL,
    idempotency_key  text,
    upload_id        text,
    reason           text,
    attempts         integer NOT NULL DEFAULT 0,
    uploaded_by      text NOT NULL,
    comment          text NOT NULL DEFAULT '',
    created_at       double precision NOT NULL,
    updated_at       double precision NOT NULL,
    expires_at       double precision NOT NULL DEFAULT 0,
    PRIMARY KEY (file_id, version)
);

ALTER TABLE files ADD COLUMN IF NOT EXISTS current_version integer;
ALTER TABLE files ADD COLUMN IF NOT EXISTS next_version integer NOT NULL DEFAULT 2;
ALTER TABLE files ADD COLUMN IF NOT EXISTS deleted_at double precision;

-- existing rows become version 1 (only if this migration hasn't run yet)
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'files' AND column_name = 'sha256') THEN
    INSERT INTO file_versions (file_id, version, filename, mime, size, sha256, status, idempotency_key,
                               upload_id, reason, attempts, uploaded_by, comment, created_at, updated_at, expires_at)
    SELECT file_id, 1, filename, mime, size, sha256, status, idempotency_key, upload_id, reason, attempts,
           owner_id, '', created_at, updated_at, expires_at
    FROM files ON CONFLICT DO NOTHING;

    UPDATE files SET current_version = CASE WHEN status = 'indexed' THEN 1 END,
                     deleted_at = CASE WHEN status = 'deleted' THEN updated_at END,
                     next_version = 2;

    ALTER TABLE files DROP COLUMN filename, DROP COLUMN mime, DROP COLUMN size, DROP COLUMN sha256,
                      DROP COLUMN version, DROP COLUMN status, DROP COLUMN idempotency_key,
                      DROP COLUMN upload_id, DROP COLUMN reason, DROP COLUMN attempts,
                      DROP COLUMN updated_at, DROP COLUMN expires_at;
  END IF;
END $$;

-- Idempotency-Key is unique per uploader (owner or editor)
CREATE UNIQUE INDEX IF NOT EXISTS file_versions_idem
    ON file_versions (uploaded_by, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS file_versions_status_updated ON file_versions (status, updated_at);
CREATE INDEX IF NOT EXISTS file_versions_sha ON file_versions (sha256);
CREATE INDEX IF NOT EXISTS file_versions_idem_created ON file_versions (created_at) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS files_tenant_live ON files (tenant_id) WHERE deleted_at IS NULL;

-- ============================================================ roles + retention
ALTER TABLE file_shares ADD COLUMN IF NOT EXISTS role text NOT NULL DEFAULT 'viewer'
    CHECK (role IN ('viewer', 'editor'));
ALTER TABLE tenants ADD COLUMN IF NOT EXISTS keep_versions integer NOT NULL DEFAULT 20 CHECK (keep_versions >= 0);

-- ============================================================ audit log
CREATE TABLE IF NOT EXISTS audit_events (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    actor_id    text NOT NULL,
    action      text NOT NULL,
    file_id     text,
    details     jsonb NOT NULL DEFAULT '{}',
    trace_id    text,
    created_at  double precision NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_tenant_id ON audit_events (tenant_id, id DESC);
CREATE INDEX IF NOT EXISTS audit_tenant_file ON audit_events (tenant_id, file_id, id DESC) WHERE file_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS audit_tenant_actor ON audit_events (tenant_id, actor_id, id DESC);
CREATE INDEX IF NOT EXISTS audit_created ON audit_events (created_at);

-- append-only: events can be expired by retention (DELETE) but never edited
CREATE OR REPLACE FUNCTION audit_events_immutable() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_events is append-only';
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_events_no_update ON audit_events;
CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_immutable();
