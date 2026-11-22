-- A tenant's users: the admin console's user list (tenant_id = ..., user_id > cursor, ORDER BY user_id) and the
-- tenant's user counts read every user of every tenant without it. A plain build in the migration's transaction:
-- users is small (thousands of rows), so writes to it wait milliseconds. A large table would be built CONCURRENTLY,
-- which this runner can't do safely yet (STATUS: concurrent runs deadlock on it).
CREATE INDEX IF NOT EXISTS users_tenant_user ON users (tenant_id, user_id);
