-- searchsvc_app: what the API and workers need (read/write rows), nothing more: no DDL,
-- no TRUNCATE, not the tables' owner (so it can't drop the audit trigger either).
-- The deployment creates the login users and grants them this role (compose: init-db-roles);
-- `migrate` keeps running as the owner. Where the migrate user can't CREATE ROLE, have a DBA
-- create searchsvc_app (NOLOGIN) first: this skips it then.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'searchsvc_app') THEN
    CREATE ROLE searchsvc_app NOLOGIN;
  END IF;
EXCEPTION WHEN duplicate_object THEN NULL;  -- created concurrently (roles are per cluster)
END $$;

GRANT USAGE ON SCHEMA public TO searchsvc_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO searchsvc_app;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO searchsvc_app;
-- tables and sequences from later migrations (run by the same owner) get the same grants
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO searchsvc_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO searchsvc_app;

-- the migration history is the migrate tool's; audit events are append-only (retention deletes)
DO $$
BEGIN
  IF to_regclass('schema_migrations') IS NOT NULL THEN  -- absent on a database Postgres initdb created
    REVOKE INSERT, UPDATE, DELETE ON schema_migrations FROM searchsvc_app;
  END IF;
END $$;
REVOKE UPDATE ON audit_events FROM searchsvc_app;
