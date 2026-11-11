-- 013's partition functions, fixed (DESIGN_LOG 46): their month arithmetic on timestamptz followed the session's
-- TimeZone (from New York, "+1 month" from 1 March 00:00 UTC is 28 March 23:00 UTC: gaps between months, or an
-- overlap that fails the next CREATE). Now they run in UTC whatever the caller's session says. And the temp table
-- they move rows through is named in pg_temp explicitly (with public first on the search_path, a table planted in
-- public under that name would have received audit rows). Same signatures and grants: CREATE OR REPLACE keeps them.
-- The months 013 made were made in UTC sessions (the servers run in UTC), so they stay as they are.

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
  INSERT INTO audit_events SELECT * FROM pg_temp.audit_moving;
  DELETE FROM pg_temp.audit_moving;
  RETURN 1;
END $$;

-- this month and the next `ahead` months exist (housekeeping calls it every run); returns how many it made
CREATE OR REPLACE FUNCTION audit_partitions_ensure(ahead integer DEFAULT 2) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' SET timezone = 'UTC' AS $$
DECLARE
  made integer := 0;
  this_month timestamptz := date_trunc('month', now(), 'UTC');
BEGIN
  IF ahead < 0 OR ahead > 24 THEN
    RAISE EXCEPTION 'ahead must be 0..24, not %', ahead;
  END IF;
  FOR i IN 0..ahead LOOP
    made := made + audit_month_partition(this_month + make_interval(months => i));
  END LOOP;
  RETURN made;
END $$;

-- drop every month that ends at or before `cutoff` (epoch seconds); returns the rows dropped. Rows past the last
-- whole month (and DEFAULT's) are the caller's to delete row by row, as before.
CREATE OR REPLACE FUNCTION audit_partitions_drop_before(cutoff double precision) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' SET timezone = 'UTC' AS $$
DECLARE
  part record;
  n bigint;
  dropped bigint := 0;
BEGIN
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

