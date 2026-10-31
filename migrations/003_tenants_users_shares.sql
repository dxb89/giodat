-- Local mirror of identity: the IdP stays the source of truth for credentials;
-- these rows hold what this service needs (plan, quota, status, display info).
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id        text PRIMARY KEY,
    name             text NOT NULL DEFAULT '',
    plan             text NOT NULL DEFAULT 'free',
    quota_bytes      bigint NOT NULL,
    rate_multiplier  double precision NOT NULL DEFAULT 1.0 CHECK (rate_multiplier > 0),
    status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    created_at       double precision NOT NULL,
    updated_at       double precision NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id       text PRIMARY KEY,               -- the JWT `sub`
    tenant_id     text NOT NULL REFERENCES tenants (tenant_id),
    email         text,
    display_name  text NOT NULL DEFAULT '',
    status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deactivated')),
    created_at    double precision NOT NULL,
    last_seen_at  double precision NOT NULL
);
-- share-by-email lookups are scoped to the tenant
CREATE UNIQUE INDEX IF NOT EXISTS users_tenant_email ON users (tenant_id, lower(email)) WHERE email IS NOT NULL;

CREATE TABLE IF NOT EXISTS file_shares (
    file_id     text NOT NULL REFERENCES files (file_id) ON DELETE CASCADE,
    user_id     text NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    granted_by  text NOT NULL,
    created_at  double precision NOT NULL,
    PRIMARY KEY (file_id, user_id)
);
CREATE INDEX IF NOT EXISTS file_shares_user ON file_shares (user_id);
CREATE INDEX IF NOT EXISTS files_owner ON files (owner_id);
