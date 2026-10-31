-- One row per tenant per UTC day; maintained by the housekeeping worker.
-- Snapshot columns (storage_bytes, files, versions, users) freeze at the day's last rollup;
-- counters are recounted from audit_events, so re-running is idempotent.
CREATE TABLE IF NOT EXISTS tenant_usage_daily (
    tenant_id      text NOT NULL REFERENCES tenants (tenant_id) ON DELETE CASCADE,
    day            date NOT NULL,
    storage_bytes  bigint NOT NULL DEFAULT 0,
    files          bigint NOT NULL DEFAULT 0,
    versions       bigint NOT NULL DEFAULT 0,
    users          bigint NOT NULL DEFAULT 0,
    uploads        bigint NOT NULL DEFAULT 0,
    downloads      bigint NOT NULL DEFAULT 0,
    searches       bigint NOT NULL DEFAULT 0,
    asks           bigint NOT NULL DEFAULT 0,
    llm_tokens     bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, day)
);
CREATE INDEX IF NOT EXISTS tenant_usage_daily_day ON tenant_usage_daily (day);
-- the rollup counts audit events per day
CREATE INDEX IF NOT EXISTS audit_created_tenant ON audit_events (created_at, tenant_id);
