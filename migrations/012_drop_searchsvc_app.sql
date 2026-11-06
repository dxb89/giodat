-- The contract step of 011 (DESIGN_LOG 27): logins moved to giodat_app, so the old searchsvc_app loses its rights.
-- Roles are per cluster, privileges per database: DROP OWNED BY takes its grants and default privileges away in
-- this database (it owns no objects: no DDL); the role itself is dropped once no other database grants it anything.
-- 008 (applied, unchangeable) still creates it in a new database first; this removes it again there.
-- Never fails the migration: where another database still grants it rights, or the migrate user may not drop it
-- (no superuser: a DBA drops it), it leaves a notice and this database is clean anyway.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'searchsvc_app') THEN
    RETURN;
  END IF;
  BEGIN
    DROP OWNED BY searchsvc_app;
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'searchsvc_app: no privilege to drop its rights here; a DBA runs DROP OWNED BY searchsvc_app';
    RETURN;
  END;
  BEGIN
    DROP ROLE searchsvc_app;
  EXCEPTION
    WHEN dependent_objects_still_exist THEN
      RAISE NOTICE 'searchsvc_app: still granted rights in another database; dropped there when it migrates';
    WHEN insufficient_privilege THEN
      RAISE NOTICE 'searchsvc_app: no privilege to drop the role; a DBA runs DROP ROLE searchsvc_app';
  END;
END $$;
