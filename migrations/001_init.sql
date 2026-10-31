-- File records: one row per uploaded file. Timestamps are epoch seconds.
CREATE TABLE IF NOT EXISTS files (
    file_id          text PRIMARY KEY,
    owner_id         text NOT NULL,
    tenant_id        text NOT NULL,
    filename         text NOT NULL,
    mime             text NOT NULL,
    size             bigint NOT NULL CHECK (size > 0),
    sha256           text NOT NULL,
    version          integer NOT NULL DEFAULT 1,
    status           text NOT NULL,
    idempotency_key  text,
    upload_id        text,
    reason           text,
    acl              text[] NOT NULL DEFAULT '{}',
    created_at       double precision NOT NULL,
    updated_at       double precision NOT NULL,
    expires_at       double precision NOT NULL DEFAULT 0
);

-- Idempotency-Key is unique per owner (the API relies on this to resolve races)
CREATE UNIQUE INDEX IF NOT EXISTS files_owner_idem
    ON files (owner_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS files_owner_sha ON files (owner_id, sha256);
CREATE INDEX IF NOT EXISTS files_status_updated ON files (status, updated_at);
CREATE INDEX IF NOT EXISTS files_tenant_status ON files (tenant_id, status);

-- Transactional outbox: rows are written in the same transaction as the status
-- change and published to Kafka by the relay.
CREATE TABLE IF NOT EXISTS outbox (
    id          bigserial PRIMARY KEY,
    topic       text NOT NULL,
    key         text NOT NULL,
    payload     jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    sent_at     timestamptz
);
CREATE INDEX IF NOT EXISTS outbox_unsent ON outbox (id) WHERE sent_at IS NULL;
