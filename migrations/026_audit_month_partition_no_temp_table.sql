-- audit_month_partition runs as the owner (SECURITY DEFINER) and moved DEFAULT's rows through
-- `CREATE TEMP TABLE IF NOT EXISTS audit_moving`: when the caller already had a pg_temp.audit_moving of its own (any role
-- may create temp tables), the function used the caller's, and a trigger planted on it ran the caller's code as the
-- owner. Reproduced 2026-11-23 as the app role: audit_partitions_ensure deleted the audit log the role may not touch
-- (ADR 64). Since 013; 014 and 025 kept the pattern. Now the rows move in a PL/pgSQL array: nothing the caller made is
-- involved. Same signature, same grants (CREATE OR REPLACE keeps them), 025's revoke kept.

CREATE OR REPLACE FUNCTION audit_month_partition(month_start timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp SET lock_timeout = '2s' SET timezone = 'UTC' AS $$
DECLARE
  lo  double precision := extract(epoch FROM month_start);
  hi  double precision := extract(epoch FROM month_start + interval '1 month');
  name text := format('audit_events_y%sm%s', to_char(month_start AT TIME ZONE 'UTC', 'YYYY'),
                      to_char(month_start AT TIME ZONE 'UTC', 'MM'));
  moved public.audit_events[];
BEGIN
  IF to_regclass('public.' || name) IS NOT NULL THEN
    RETURN 0;
  END IF;
  -- rows of that month already in DEFAULT (written while no partition existed) move into the new one
  WITH m AS (DELETE FROM public.audit_events_default WHERE created_at >= lo AND created_at < hi RETURNING *)
  SELECT array_agg(m::public.audit_events) INTO moved FROM m;
  EXECUTE format('CREATE TABLE public.%I PARTITION OF public.audit_events FOR VALUES FROM (%s) TO (%s)', name, lo, hi);
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'giodat_app') THEN
    EXECUTE format('REVOKE DELETE, UPDATE ON public.%I FROM giodat_app', name);   -- 011's default privileges
  END IF;
  IF moved IS NOT NULL THEN
    INSERT INTO public.audit_events SELECT (unnest(moved)).*;
  END IF;
  RETURN 1;
END $$;

-- and 025's batch purge with the cutoff on the outer DELETE too: Postgres skips the months past it up front
CREATE OR REPLACE FUNCTION audit_purge_before(cutoff double precision, batch integer) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  n bigint;
BEGIN
  PERFORM audit_cutoff_allowed(cutoff);
  IF batch < 1 OR batch > 100000 THEN
    RAISE EXCEPTION 'batch must be 1..100000, not %', batch;
  END IF;
  DELETE FROM public.audit_events WHERE created_at < cutoff AND (id, created_at) IN
    (SELECT id, created_at FROM public.audit_events WHERE created_at < cutoff LIMIT batch);
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;
