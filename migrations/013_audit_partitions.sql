-- audit_events in monthly partitions (DESIGN_LOG 46): retention drops a whole old month instead of deleting its rows
-- one by one (a big DELETE bloats the table and its indexes). Same columns, same inserts and queries: the running
-- release keeps working (invariant 16). Months are UTC calendar months of created_at (epoch seconds).
--
-- A DEFAULT partition takes any row no month covers yet, so a missed maintenance run never fails the audit write
-- (fail closed: invariant 10). The app role may not run DDL (7b): it calls two functions the owner defines
-- (SECURITY DEFINER, fixed search_path), which create the coming months and drop months wholly past the cutoff.
-- This grants nothing new: giodat_app could already DELETE expired audit rows. Both wait at most 2 s for the table's
-- lock (lock_timeout): queued DDL would hold up every audit insert behind it; housekeeping retries next run.
--
-- The rows are copied into the new table here, in this migration's transaction: fine at this size. A large
-- production table would instead be attached as one old partition and moved month by month (DESIGN_LOG 46).

-- 1. the old table steps aside; its id sequence carries on (never reuse an audit id)
ALTER TABLE audit_events RENAME TO audit_events_unpartitioned;
ALTER SEQUENCE audit_events_id_seq OWNED BY NONE;

CREATE TABLE audit_events (
    id          bigint NOT NULL DEFAULT nextval('audit_events_id_seq'),
    tenant_id   text NOT NULL,
    actor_id    text NOT NULL,
    action      text NOT NULL,
    file_id     text,
    details     jsonb NOT NULL DEFAULT '{}',
    trace_id    text,
    created_at  double precision NOT NULL,
    PRIMARY KEY (id, created_at)          -- a partitioned table's keys include the partition key
) PARTITION BY RANGE (created_at);
ALTER SEQUENCE audit_events_id_seq OWNED BY audit_events.id;
CREATE TABLE audit_events_default PARTITION OF audit_events DEFAULT;

-- 2. one partition per month: audit_events_yYYYYmMM for [start, next month) in epoch seconds
CREATE FUNCTION audit_month_partition(month_start timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' AS $$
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
  CREATE TEMP TABLE IF NOT EXISTS audit_moving (LIKE audit_events) ON COMMIT DROP;
  WITH moved AS (DELETE FROM audit_events_default WHERE created_at >= lo AND created_at < hi RETURNING *)
  INSERT INTO audit_moving SELECT * FROM moved;
  EXECUTE format('CREATE TABLE %I PARTITION OF audit_events FOR VALUES FROM (%s) TO (%s)', name, lo, hi);
  INSERT INTO audit_events SELECT * FROM audit_moving;
  DELETE FROM audit_moving;
  RETURN 1;
END $$;

-- this month and the next `ahead` months exist (housekeeping calls it every run); returns how many it made
CREATE FUNCTION audit_partitions_ensure(ahead integer DEFAULT 2) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' AS $$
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
CREATE FUNCTION audit_partitions_drop_before(cutoff double precision) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' AS $$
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

REVOKE ALL ON FUNCTION audit_month_partition(timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION audit_partitions_ensure(integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION audit_partitions_drop_before(double precision) FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    GRANT EXECUTE ON FUNCTION audit_partitions_ensure(integer) TO giodat_app;
    GRANT EXECUTE ON FUNCTION audit_partitions_drop_before(double precision) TO giodat_app;
  END IF;
END $$;

-- 3. the months the old rows need (back to the oldest the default retention keeps, 14 months), then the rows
DO $$
DECLARE
  oldest timestamptz := greatest(
    (SELECT date_trunc('month', to_timestamp(min(created_at)), 'UTC') FROM audit_events_unpartitioned),
    date_trunc('month', now(), 'UTC') - interval '14 months');
  m timestamptz;
BEGIN
  IF oldest IS NOT NULL THEN
    m := oldest;
    WHILE m < date_trunc('month', now(), 'UTC') LOOP
      PERFORM audit_month_partition(m);
      m := m + interval '1 month';
    END LOOP;
  END IF;
  PERFORM audit_partitions_ensure(2);
END $$;
INSERT INTO audit_events SELECT * FROM audit_events_unpartitioned;
DROP TABLE audit_events_unpartitioned;

-- 4. the indexes (on the parent: every partition gets them), the append-only trigger, the app role's rights
CREATE INDEX audit_tenant_id ON audit_events (tenant_id, id DESC);
CREATE INDEX audit_tenant_file ON audit_events (tenant_id, file_id, id DESC) WHERE file_id IS NOT NULL;
CREATE INDEX audit_tenant_actor ON audit_events (tenant_id, actor_id, id DESC);
CREATE INDEX audit_created_tenant ON audit_events (created_at, tenant_id);
CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_immutable();
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    GRANT SELECT, INSERT, DELETE ON audit_events, audit_events_default TO giodat_app;
    REVOKE UPDATE ON audit_events, audit_events_default FROM giodat_app;
  END IF;
END $$;
