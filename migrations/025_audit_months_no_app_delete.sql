-- ADR 64, completed: 024 revoked the app role's DELETE on audit_events and its DEFAULT partition, but each month's
-- own table (audit_events_yYYYYmMM) got DELETE and UPDATE from 011's default privileges when the owner made it, and
-- Postgres checks a table named directly by its own grants: `DELETE FROM audit_events_y2026m11` still worked. Now
-- every month table, those there and those audit_month_partition makes from now on, refuses both.

DO $$
DECLARE
  part record;
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    FOR part IN SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = 'audit_events'::regclass LOOP
      EXECUTE format('REVOKE DELETE, UPDATE ON %I FROM giodat_app', part.relname);
    END LOOP;
  END IF;
END $$;

-- 014's audit_month_partition, revoking the same on each month it makes
CREATE OR REPLACE FUNCTION audit_month_partition(month_start timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' SET timezone = 'UTC' AS $$
DECLARE
  lo  double precision := extract(epoch FROM month_start);
  hi  double precision := extract(epoch FROM month_start + interval '1 month');
  name text := format('audit_events_y%sm%s', to_char(month_start AT TIME ZONE 'UTC', 'YYYY'),
                      to_char(month_start AT TIME ZONE 'UTC', 'MM'));
BEGIN
  IF to_regclass(name) IS NOT NULL THEN
    RETURN 0;
  END IF;
  -- rows of that month already in DEFAULT (written while no partition existed) move into the new one
  CREATE TEMP TABLE IF NOT EXISTS audit_moving (LIKE audit_events) ON COMMIT DROP;   -- in pg_temp
  WITH moved AS (DELETE FROM audit_events_default WHERE created_at >= lo AND created_at < hi RETURNING *)
  INSERT INTO pg_temp.audit_moving SELECT * FROM moved;
  EXECUTE format('CREATE TABLE %I PARTITION OF audit_events FOR VALUES FROM (%s) TO (%s)', name, lo, hi);
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    EXECUTE format('REVOKE DELETE, UPDATE ON %I FROM giodat_app', name);   -- 011's default privileges granted them
  END IF;
  INSERT INTO audit_events SELECT * FROM pg_temp.audit_moving;
  DELETE FROM pg_temp.audit_moving;
  RETURN 1;
END $$;

-- 023's batch purge, deleting by (id, created_at): the partition key lets Postgres look only in the months the batch's
-- rows are in, instead of probing every month's index for each id
CREATE OR REPLACE FUNCTION audit_purge_before(cutoff double precision, batch integer) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  n bigint;
BEGIN
  PERFORM audit_cutoff_allowed(cutoff);
  IF batch < 1 OR batch > 100000 THEN
    RAISE EXCEPTION 'batch must be 1..100000, not %', batch;
  END IF;
  DELETE FROM audit_events WHERE (id, created_at) IN
    (SELECT id, created_at FROM audit_events WHERE created_at < cutoff LIMIT batch);
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;
