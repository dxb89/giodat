-- The caller controls its session, and the owner's audit functions build SQL from epoch numbers with format('%s'):
-- with extra_float_digits at -8 an epoch printed as 1.764547e+09, so a month made then got the wrong bounds (and the
-- next ones failed on the overlap). Pinned on every one of them, as their search_path, lock_timeout and timezone are.
ALTER FUNCTION audit_month_partition(timestamptz) SET extra_float_digits = 3;
ALTER FUNCTION audit_partitions_ensure(integer) SET extra_float_digits = 3;
ALTER FUNCTION audit_partitions_drop_before(double precision) SET extra_float_digits = 3;
ALTER FUNCTION audit_purge_before(double precision, integer) SET extra_float_digits = 3;
