-- The contract step of ADR 64 (023 was the expand): the app role loses its own DELETE on the audit log. Since 023's
-- release the app purges only through audit_purge_before / audit_partitions_drop_before, which refuse rows younger
-- than the retention floor; a compromised API or worker could otherwise still delete any row directly.
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    REVOKE DELETE ON audit_events, audit_events_default FROM giodat_app;
  END IF;
END $$;
