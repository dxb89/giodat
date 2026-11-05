-- giodat_app: 008's searchsvc_app under the platform's name (DESIGN_LOG 27), with exactly its grants.
-- Created, not renamed: roles are per cluster while 008 runs in every database, so a rename would collide the
-- second time. Logins move to giodat_app; searchsvc_app keeps its grants until a later release drops it
-- (expand now, contract later: a running release may still log in through it).
-- Where the migrate user can't CREATE ROLE, have a DBA create giodat_app (NOLOGIN) first: this skips it then.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    CREATE ROLE giodat_app NOLOGIN;
  END IF;
EXCEPTION WHEN duplicate_object THEN NULL;  -- created concurrently (roles are per cluster)
END $$;

GRANT USAGE ON SCHEMA public TO giodat_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO giodat_app;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO giodat_app;
-- tables and sequences from later migrations (run by the same owner) get the same grants
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO giodat_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO giodat_app;

-- the migration history is the migrate tool's; audit events are append-only (retention deletes)
DO $$
BEGIN
  IF to_regclass('schema_migrations') IS NOT NULL THEN  -- absent on a database Postgres initdb created
    REVOKE INSERT, UPDATE, DELETE ON schema_migrations FROM giodat_app;
  END IF;
END $$;
REVOKE UPDATE ON audit_events FROM giodat_app;
