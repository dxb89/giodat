-- The audit log's minimum retention, enforced here (STATUS "Audit retention", security classes 16 and 17): 365 days
-- (the user's choice, 2026-11-23). A compromised API or worker can't erase a younger row: the purge and the month drop
-- run only through these owner-defined functions, which refuse a cutoff younger than the floor whatever the caller
-- passes. Settings refuses an AUDIT_RETENTION_S below it at start (config.AUDIT_RETENTION_MIN_S, the same number:
-- test_audit_retention_floor checks). Lowering it takes a migration.
--
-- Expand only: the running release still deletes rows itself; the app role's DELETE is revoked by the next migration,
-- once no code uses it (invariant 16).

CREATE FUNCTION audit_retention_floor_s() RETURNS double precision
LANGUAGE sql IMMUTABLE AS $$ SELECT 365 * 86400.0 $$;

CREATE FUNCTION audit_cutoff_allowed(cutoff double precision) RETURNS void
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
  IF cutoff > extract(epoch FROM now()) - audit_retention_floor_s() THEN
    RAISE EXCEPTION 'audit rows younger than % days are kept: cutoff % refused',
      audit_retention_floor_s() / 86400, to_timestamp(cutoff) USING ERRCODE = 'insufficient_privilege';
  END IF;
END $$;

-- 014's month drop, refusing a cutoff younger than the floor
CREATE OR REPLACE FUNCTION audit_partitions_drop_before(cutoff double precision) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' SET timezone = 'UTC' AS $$
DECLARE
  part record;
  n bigint;
  dropped bigint := 0;
BEGIN
  PERFORM audit_cutoff_allowed(cutoff);
  FOR part IN
    SELECT c.relname,
           (regexp_match(pg_get_expr(c.relpartbound, c.oid), 'TO \(''?([0-9.e+-]+)''?\)'))[1]::double precision AS hi
    FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
    WHERE i.inhparent = 'audit_events'::regclass AND c.relname <> 'audit_events_default'
  LOOP
    IF part.hi <= cutoff THEN
      EXECUTE format('SELECT count(*) FROM %I', part.relname) INTO n;
      EXECUTE format('DROP TABLE %I', part.relname);
      dropped := dropped + n;
    END IF;
  END LOOP;
  RETURN dropped;
END $$;

-- one batch of the rows older than `cutoff` the month drop left (the last partial month, DEFAULT's); the caller loops
-- until a batch comes back short (a large backlog never hits the statement timeout)
CREATE FUNCTION audit_purge_before(cutoff double precision, batch integer) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  n bigint;
BEGIN
  PERFORM audit_cutoff_allowed(cutoff);
  IF batch < 1 OR batch > 100000 THEN
    RAISE EXCEPTION 'batch must be 1..100000, not %', batch;
  END IF;
  DELETE FROM audit_events WHERE id IN (SELECT id FROM audit_events WHERE created_at < cutoff LIMIT batch);
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;

REVOKE ALL ON FUNCTION audit_cutoff_allowed(double precision) FROM PUBLIC;
REVOKE ALL ON FUNCTION audit_purge_before(double precision, integer) FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    GRANT EXECUTE ON FUNCTION audit_purge_before(double precision, integer) TO giodat_app;
  END IF;
END $$;
